"""Tiny serving-bundle fixtures exercise source preservation and release rejection."""
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3

import numpy as np
import pytest

BOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('prepare_v3_release',BOT/'scripts/prepare_v3_release.py')
release=importlib.util.module_from_spec(spec);spec.loader.exec_module(release)
spec=importlib.util.spec_from_file_location('check_v3_health',BOT/'scripts/check_v3_health.py')
health=importlib.util.module_from_spec(spec);spec.loader.exec_module(health)


@pytest.fixture
def inputs(tmp_path,monkeypatch):
    from src.abstractions.abstraction_set import abstraction_id
    from src.abstractions.postflop_features import centroid_hash
    adir=tmp_path/'cards';adir.mkdir()
    (adir/'abstraction.json').write_text('{"flop_runouts":0}')
    for street,k in [('flop',30),('turn',24),('river',20)]:
        c=np.tile(np.array([[.25,.75]]),(k,1));np.savez(adir/f'postflop_centroids_{street}.npz',centroids=c,bins=2)
        if street!='river':np.savez(adir/f'postflop_table_{street}.npz',ids=np.array([1,2]),buckets=np.array([0,1]),centroid_hash=centroid_hash(c,2),n_buckets=k,bins=2,flop_runouts=0)
    aid=abstraction_id(str(adir));monkeypatch.setattr(release,'D_ABSTRACTION',aid)
    base=tmp_path/'frozen.db'
    with closing(sqlite3.connect(base)) as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('CREATE TABLE training_metadata (key TEXT PRIMARY KEY,value TEXT)')
        c.executemany('INSERT INTO training_metadata VALUES (?,?)',[(k,json.dumps(v)) for k,v in {**release.META,'abstraction_id':aid}.items()])
        c.execute('CREATE TABLE info_sets (key TEXT PRIMARY KEY,cumulative_strategy TEXT)')
        c.execute('INSERT INTO info_sets VALUES (?,?)',('pf_168_ip_','{"call":1}'));c.commit()
    monkeypatch.setattr(release,'D_SHA256',release.sha256(base))
    stamp={**release.STAMP,'abstraction_id':aid}
    pop=tmp_path/'population.json';pop.write_text(json.dumps({'stamp':stamp,'counts':{'pf_168_ip_':{'c':1}}}))
    jam=tmp_path/'jam.json';jam.write_text(json.dumps({'stamp':stamp,'bins':10,'params':{'alpha':10},'counts':{'all':[1]*10}}))
    return base,adir,pop,jam,tmp_path/'bundle'


def test_prepare_normalizes_copy_and_installs_only_allowlist(inputs,tmp_path):
    base,adir,pop,jam,out=inputs
    before=release.sha256(base)
    release.prepare(base,adir,pop,jam,out)
    assert release.sha256(base)==before
    with closing(release.readonly(base)) as c:assert c.execute('PRAGMA journal_mode').fetchone()[0]=='wal'
    with closing(release.readonly(out/release.DB_NAME)) as c:assert c.execute('PRAGMA journal_mode').fetchone()[0]=='delete'
    digest=release.sha256(out/release.MANIFEST)
    root=tmp_path/'clean-bot';paths=release.install(out,root,digest)
    assert set(paths)=={*release.FILES,release.MANIFEST}
    assert (root/'analysis/blueprints/blueprint_final_v3.db').is_file()
    assert (root/'analysis/opponent_models/v3/jam_read.json').is_file()
    # Standalone release copies need no writable directory or SQLite sidecars.
    os.chmod(out/release.DB_NAME,0o444);os.chmod(out,0o555)
    try:
        with closing(release.readonly(out/release.DB_NAME)) as c:assert c.execute('SELECT count(*) FROM info_sets').fetchone()[0]==1
    finally:os.chmod(out,0o755);os.chmod(out/release.DB_NAME,0o644)


@pytest.mark.parametrize('kind',['asset','manifest_pin','extra_private','wrong_model','wrong_source'])
def test_bundle_rejects_drift_and_private_files(inputs,kind):
    base,adir,pop,jam,out=inputs
    if kind=='wrong_model':
        d=json.loads(pop.read_text());d['playerId']='synthetic-private';pop.write_text(json.dumps(d))
        with pytest.raises(ValueError,match='aggregate'):release.prepare(base,adir,pop,jam,out)
        assert not out.exists();return
    if kind=='wrong_source':
        with closing(sqlite3.connect(base)) as c:c.execute('INSERT INTO info_sets VALUES (?,?)',('extra','{}'));c.commit()
        with pytest.raises(ValueError,match='source SHA256'):release.prepare(base,adir,pop,jam,out)
        return
    release.prepare(base,adir,pop,jam,out)
    if kind=='asset':(out/'model_population.json').write_text('{}')
    if kind=='extra_private':(out/'model_built_private.json').write_text('{}')
    with pytest.raises(ValueError):release.verify(out,'0'*64 if kind=='manifest_pin' else None)


def test_install_refuses_to_overwrite_other_assets(inputs,tmp_path):
    release.prepare(*inputs)
    root=tmp_path/'bot';p=root/'analysis/blueprints'/release.DB_NAME;p.parent.mkdir(parents=True);p.write_bytes(b'other')
    with pytest.raises(ValueError,match='overwrite'):release.install(inputs[-1],root)
    assert p.read_bytes()==b'other'


def good_health():
    return {'status':'ok','commit':'abc1234','blueprint':'blueprint_final_v3.db','iterations':1600000000,
            'sessionNamespace':'policy1','policyId':'1'*64,'lookupCache':{'budgetBytes':16777216},
            'bucketCaches':{'bucketEntries':20000,'riverBucketEntries':20000,'riverBoards':20000},'botVersion':'v3','keyFormat':'spr5a','menuMode':'capped_pj','abstraction':'v3',
            'abstractionId':'676871128fe5d97fe1acd32df732e273fb9ebf34','debugOverlay':False,
            'riverGadget':'auto','riverBackend':'python','riverAlgorithm':'cfrplus','subminimumAnchor':False,
            'exploit':{'delta':.05},'jamRead':{'jams':1},'postflopTables':{'flop':True,'turn':True},
            'riverMenu':{'name':'A','maxAggressions':5}}


def test_health_requires_stack_not_just_build_sha():
    d=good_health();assert health.check(d,'abc1234')
    for field,value in [('blueprint','blueprint_final_v2.db'),('jamRead',False),('exploit',False),
                        ('keyFormat','v2'),('debugOverlay',True),('botVersion','v2'),
                        ('policyId','invalid'),('sessionNamespace','legacy'),
                        ('lookupCache',{'budgetBytes':16777217,'accountedBytes':0,'entries':0}),
                        ('lookupCache',{'budgetBytes':1,'accountedBytes':2,'entries':1}),
                        ('bucketCaches',None),
                        ('bucketCaches',{'bucketEntries':500000,'riverBucketEntries':20000,'riverBoards':20000}),
                        ('bucketCaches',{'bucketEntries':20000,'riverBucketEntries':500000,'riverBoards':20000}),
                        ('bucketCaches',{'bucketEntries':20000,'riverBucketEntries':20000,'riverBoards':100000}),
                        ('bucketCaches',{'bucketEntries':20000,'riverBucketEntries':20000})]:
        with pytest.raises(ValueError):health.check({**d,field:value},'abc1234')


def _workflow(name):
    # The image omits .github (.dockerignore); CI runs these tests on the runner instead.
    path=BOT.parents[1]/'.github/workflows'/name
    if not path.is_file():pytest.skip(f'{name} is not in this tree (inside the image)')
    return path.read_text()


MAIN_ONLY="if: github.ref == 'refs/heads/main'"


def _triggers(text):
    """The `on:` block: what starts the workflow."""
    return text.split('\non:\n',1)[1].split('\npermissions:\n',1)[0]


def test_checks_never_deploy():
    for name in ('backend-checks.yml','frontend-checks.yml'):
        text=_workflow(name);on=_triggers(text)
        assert 'pull_request:' in on and 'push:' not in on and 'workflow_dispatch' not in on
        for word in ('configure-aws-credentials','wrangler-action','secrets.','id-token','environment:'):
            assert word not in text
    for name in ('backend-deploy.yml','frontend-deploy.yml'):
        text=_workflow(name)
        assert _triggers(text).strip()=='workflow_dispatch:'       # by hand only
        jobs=text.split('\njobs:\n',1)[1]
        assert jobs.count(MAIN_ONLY)==len(re.findall(r'^  [a-z-]+:$',jobs,re.M))


def test_workflow_requires_manual_signoff_and_exact_validated_image():
    validate=_workflow('backend-checks.yml')
    before,deploy=_workflow('backend-deploy.yml').split('\n  deploy:\n',1)
    deploy=deploy.split('\n  deploy-frontend:\n',1)[0]
    assert 'uses: ./.github/workflows/backend-checks.yml\n    with:\n      deploy: true' in before
    assert 'needs: [backend-checks, frontend-checks]' in deploy
    assert 'environment: production' in deploy
    assert 'ALLIN_V3_RESOURCE_GATE_COMMIT' in deploy and 'ALLIN_V3_RESOURCE_GATE_MANIFEST_SHA256' in deploy
    assert deploy.index('Require recorded production resource sign-off') < deploy.index('aws-actions/configure-aws-credentials')
    assert 'run: python .github/scripts/load_test_gate.py\n' in deploy       # enforcing, not --report
    assert deploy.index('load_test_gate.py') < deploy.index('aws-actions/configure-aws-credentials')
    assert 'docker load' in deploy and 'docker push' in deploy and 'docker/build-push-action' not in deploy
    assert 'ALLIN_RELEASE_MANIFEST_SHA256' in deploy
    # The tested per-worker cache limits are pinned, not left to a stale service value.
    for key in ('ALLIN_BUCKET_CACHE_ENTRIES','ALLIN_RIVER_BUCKET_ENTRIES','ALLIN_RIVER_CACHE_BOARDS'):
        assert f'"{key}":"20000"' in deploy
    assert 'ALLIN_REQUIRE_V3_TESTS=1' in validate
    assert 'ALLIN_PARITY_STRICT=1' in validate and 'skipped' in validate
    assert 'target: native-tests' in validate
    assert 'retention-days: 1' in validate


def test_frontend_promotion_is_manual_and_uses_validated_bundle():
    checks=_workflow('frontend-checks.yml')
    assert 'npm run lint' in checks and 'npm run build' in checks and 'validated-frontend' in checks
    before,deploy=_workflow('frontend-deploy.yml').split('\n  deploy:\n',1)
    assert 'uses: ./.github/workflows/frontend-checks.yml\n    with:\n      deploy: true' in before
    assert 'needs: frontend-checks\n' in deploy
    assert 'environment: production' in deploy and 'validated-frontend' in deploy


def test_full_deploy_ships_the_frontend_only_after_the_approved_backend():
    text=_workflow('backend-deploy.yml')
    before,publish=text.split('\n  deploy-frontend:\n',1)
    assert 'uses: ./.github/workflows/frontend-checks.yml\n    with:\n      deploy: true' in before
    assert 'needs: deploy\n' in publish and 'validated-frontend' in publish
    assert 'Reject a stale production dispatch' in publish and 'id-token' not in publish
    assert text.count('cloudflare/wrangler-action')==1 and 'cloudflare/wrangler-action' in publish


def _gate():
    path=BOT.parents[1]/'.github/scripts/load_test_gate.py'
    if not path.is_file():pytest.skip('.github is not in this tree (inside the image)')
    spec=importlib.util.spec_from_file_location('load_test_gate',path)
    gate=importlib.util.module_from_spec(spec);spec.loader.exec_module(gate)
    return gate


def test_load_test_gate_only_passes_changes_that_cannot_affect_it():
    gate=_gate();wf=_workflow('backend-deploy.yml')
    small=['backend/api/strategy_api.py','backend/bot/src/game/hand_store.py','backend/bot/tests/test_x.py',
           'docs/ROADMAP.md','README.md','frontend/src/App.jsx','.github/workflows/backend-deploy.yml']
    assert gate.reasons(small,wf,wf,'m','m')==[]
    for path in ('backend/bot/src/subgame/river_subgame_solver.py','backend/bot/src/game/session_store.py',
                 'backend/bot/analysis/abstractions/v3/abstraction.json','backend/core-rs/src/lib.rs',
                 'backend/requirements.txt','Dockerfile','docker-entrypoint.sh','.dockerignore','something/new.py'):
        assert gate.reasons(small+[path],wf,wf,'m','m')==[f'file: {path}']


def test_load_test_gate_catches_settings_and_bot_files():
    gate=_gate();wf=_workflow('backend-deploy.yml')
    for key in ('ALLIN_WORKERS','ALLIN_THREADS','ALLIN_RIVER_MENU','ALLIN_BUCKET_CACHE_ENTRIES','ALLIN_BLUEPRINT_DB'):
        value=gate.settings(wf)[key]
        assert gate.reasons([],wf,wf.replace(f'"{key}":{value}',f'"{key}":"changed"'),'m','m')==[f'server setting: {key}']
    assert gate.reasons([],wf,'','m','m')
    for tested,now in (('m','other'),('',''),('','m')):
        assert len(gate.reasons([],wf,wf,tested,now))==1
    assert gate.check('','m','m') and gate.check('7d06936','m','m') and gate.check('0'*40,'m','m')
