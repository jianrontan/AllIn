#!/usr/bin/env python3
"""Prepare, verify or install the allowlisted D1.6B serving bundle; never publish it.

prepare reads a frozen source without changing it and emits a standalone DELETE
SQLite copy plus public aggregate artifacts. verify/install require the same pinned
source identity; CI additionally pins the manifest SHA through a reviewed repo var.
"""
import argparse
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import sys

BOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BOT))
D_SHA256 = '4280756d5f2b4eb534cec2e228a9ef4a9a3345df1ff166e2805dcce1b3f261ef'
D_ABSTRACTION = '676871128fe5d97fe1acd32df732e273fb9ebf34'
META = {'total_iterations': 1_600_000_000, 'key_format': 'spr5a',
        'menu_mode': 'capped_pj', 'abstraction': 'v3'}
STAMP = {'key_format': 'spr5a', 'abstraction': 'v3', 'cap_jam': True}
DB_NAME = 'blueprint_final_v3.db'
MANIFEST = 'release_manifest.json'
ABSTRACTION_FILES = ('abstraction.json', *(f'postflop_centroids_{s}.npz' for s in ('flop','turn','river')),
                     *(f'postflop_table_{s}.npz' for s in ('flop','turn')))
FILES = (DB_NAME, *ABSTRACTION_FILES, 'model_population.json', 'jam_read.json')


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''): digest.update(chunk)
    return digest.hexdigest()


def reject_nonfinite(value):
    raise ValueError(f'nonfinite JSON number: {value}')


def read_json(path):
    with Path(path).open() as stream:
        return json.load(stream, parse_constant=reject_nonfinite)


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True)


def check_db(path, *, standalone=False):
    with closing(readonly(path)) as db:
        metadata = {k:json.loads(v) for k,v in db.execute('SELECT key,value FROM training_metadata')}
        expected = {**META, 'abstraction_id': D_ABSTRACTION}
        if any(metadata.get(k) != v for k,v in expected.items()):
            raise ValueError('serving DB is not the selected D1.6B/spr5a/capped_pj/v3 blueprint')
        if metadata.get('dbr') is not None or metadata.get('dbr_role') is not None:
            raise ValueError('DBR checkpoints are not the v3 serving candidate')
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('SQLite integrity check failed')
        if db.execute('SELECT COUNT(*) FROM info_sets').fetchone()[0] <= 0:
            raise ValueError('serving DB has no trained keys')
        if standalone and db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
            raise ValueError('release DB must be standalone DELETE mode')


def check_abstraction(folder):
    import numpy as np
    from src.abstractions.abstraction_set import abstraction_id, verify_tables
    from src.abstractions.postflop_features import load_centroids
    if abstraction_id(str(folder)) != D_ABSTRACTION:
        raise ValueError('release centroids/manifest do not match D abstraction')
    if set(verify_tables(str(folder))) != {'flop','turn'}:
        raise ValueError('release must contain complete stamped flop and turn tables')
    for street,k in [('flop',30),('turn',24),('river',20)]:
        if len(load_centroids(street,str(folder))[0]) != k:
            raise ValueError('unexpected v3 bucket count')
        if street == 'river': continue
        with np.load(folder/f'postflop_table_{street}.npz') as table:
            ids,buckets = table['ids'],table['buckets']
            if (ids.ndim != 1 or buckets.shape != ids.shape or not len(ids)
                    or np.any(ids[1:] <= ids[:-1]) or np.any(buckets >= k)
                    or np.any(buckets < 0)):
                raise ValueError('invalid or incomplete postflop lookup arrays')


def number(value):
    return type(value) in (int,float) and math.isfinite(value) and value >= 0


def check_model(path, jam=False):
    model = read_json(path)
    allowed = {'stamp','counts','bins','params'} if jam else {'stamp','counts'}
    if not isinstance(model,dict) or set(model) != allowed:
        raise ValueError('only aggregate population/jam artifacts are allowed; no profiles or raw data')
    stamp = model['stamp']
    if stamp != {**STAMP, 'abstraction_id': D_ABSTRACTION}:
        raise ValueError('aggregate model stamp does not match D')
    counts = model['counts']
    if not isinstance(counts,dict) or not counts: raise ValueError('empty model counts')
    for key, values in counts.items():
        if jam:
            if (not re.fullmatch(r'all|(?:flop|turn)(?:\|(?:srp|3bp|4bp)(?:\|r[0-4])?)?',key)
                    or not isinstance(values,list) or len(values) != 10 or not all(map(number,values))):
                raise ValueError('invalid aggregate jam counts')
        elif (not re.fullmatch(r'pf_\d+_.*',key) or not isinstance(values,dict)
              or not values or not set(values) <= set('kcfsmlo2xa') or not all(map(number,values.values()))):
            raise ValueError('invalid aggregate population counts')
    if not any(value > 0 for values in counts.values() for value in (values if jam else values.values())):
        raise ValueError('model counts have no evidence')
    if jam and ('all' not in counts or sum(counts['all']) <= 0):
        raise ValueError('aggregate jam read needs positive global evidence')
    if jam and (model['bins'] != 10 or not isinstance(model['params'],dict)
                or not all(number(v) for v in model['params'].values())):
        raise ValueError('invalid jam settings')


def prepare(base, abstraction, population, jam_read, out):
    base,abstraction,out = Path(base).resolve(strict=True),Path(abstraction).resolve(strict=True),Path(out)
    wal=Path(str(base)+'-wal')
    if wal.exists() and wal.stat().st_size: raise ValueError('source must be a quiescent snapshot')
    if sha256(base) != D_SHA256: raise ValueError('source SHA256 is not the selected frozen D snapshot')
    check_db(base)
    check_abstraction(abstraction)
    check_model(population);check_model(jam_read,jam=True)
    out.mkdir(parents=True,exist_ok=False)
    try:
        with closing(readonly(base)) as source, closing(sqlite3.connect(out/DB_NAME)) as dest:
            source.backup(dest)
            dest.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            if dest.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                raise ValueError('could not normalize release DB')
        for name in ABSTRACTION_FILES: shutil.copyfile(abstraction/name,out/name)
        shutil.copyfile(population,out/'model_population.json')
        shutil.copyfile(jam_read,out/'jam_read.json')
        if sha256(base) != D_SHA256: raise ValueError('source changed during preparation')
        metadata={'format':'allin-v3-release-v1','source_sha256':D_SHA256,
                  'blueprint':{**META,'abstraction_id':D_ABSTRACTION,'filename':DB_NAME},
                  'files':{name:sha256(out/name) for name in FILES}}
        (out/MANIFEST).write_text(json.dumps(metadata,sort_keys=True,indent=2)+'\n')
        verify(out)
        return metadata
    except BaseException:
        shutil.rmtree(out)
        raise


def verify(bundle, manifest_sha256=None):
    bundle=Path(bundle)
    if manifest_sha256 and sha256(bundle/MANIFEST) != manifest_sha256:
        raise ValueError('release manifest SHA256 differs from the reviewed pin')
    m=read_json(bundle/MANIFEST)
    expected={'format':'allin-v3-release-v1','source_sha256':D_SHA256,
              'blueprint':{**META,'abstraction_id':D_ABSTRACTION,'filename':DB_NAME}}
    if (not isinstance(m,dict) or set(m) != {*expected,'files'} or any(m.get(k) != v for k,v in expected.items())
            or not isinstance(m['files'],dict) or set(m['files']) != set(FILES)):
        raise ValueError('invalid v3 release manifest/allowlist')
    if {p.name for p in bundle.iterdir()} != {*FILES,MANIFEST}:
        raise ValueError('bundle contains unexpected files (profiles/raw data are forbidden)')
    for name,digest in m['files'].items():
        path=bundle/name
        if path.is_symlink() or not path.is_file() or sha256(path) != digest:
            raise ValueError(f'release asset hash mismatch: {name}')
    check_db(bundle/DB_NAME,standalone=True)
    check_abstraction(bundle)
    check_model(bundle/'model_population.json');check_model(bundle/'jam_read.json',jam=True)
    return m


def install(bundle, bot_root, manifest_sha256=None):
    bundle,bot_root=Path(bundle),Path(bot_root)
    verify(bundle,manifest_sha256)
    targets={DB_NAME:bot_root/'analysis/blueprints'/DB_NAME,
             **{name:bot_root/'analysis/abstractions/v3'/name for name in ABSTRACTION_FILES},
             **{name:bot_root/'analysis/opponent_models/v3'/name for name in ('model_population.json','jam_read.json')},
             MANIFEST:bot_root/'analysis/v3_release_manifest.json'}
    for name,dest in targets.items():
        if dest.is_symlink() or (dest.exists() and sha256(dest) != sha256(bundle/name)):
            raise ValueError(f'refusing to overwrite different existing asset: {dest.name}')
    for name,dest in targets.items():
        dest.parent.mkdir(parents=True,exist_ok=True)
        if not dest.exists(): shutil.copyfile(bundle/name,dest)
    return targets


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='command',required=True)
    prepare_args=sub.add_parser('prepare')
    for name in ('base','abstraction-dir','population','jam-read','out'):
        prepare_args.add_argument('--'+name,required=True)
    for cmd in ('verify','install'):
        q=sub.add_parser(cmd);q.add_argument('--bundle',required=True)
        q.add_argument('--manifest-sha256')
        if cmd=='install':q.add_argument('--bot-root',required=True)
    a=p.parse_args()
    if a.command=='prepare': prepare(a.base,a.abstraction_dir,a.population,a.jam_read,a.out)
    elif a.command=='verify':verify(a.bundle,a.manifest_sha256)
    else:install(a.bundle,a.bot_root,a.manifest_sha256)
    print(f'{a.command}: validated D1.6B v3 serving artifacts (aggregate models only)')


if __name__=='__main__':main()
