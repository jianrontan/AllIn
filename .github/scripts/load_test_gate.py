#!/usr/bin/env python3
"""Decide whether deploying HEAD needs a new load test (memory + concurrency on Micro caps).

Compares HEAD with the last load-tested commit (ALLIN_V3_RESOURCE_GATE_COMMIT), so small
changes add up against that commit. A new load test is needed when anything outside EXEMPT
changed, when a serving setting in the deploy workflow changed, or when the bot files
(release manifest) differ. An unknown path counts as needing one.

    python .github/scripts/load_test_gate.py            # exit 1 if a load test is needed
    python .github/scripts/load_test_gate.py --report   # only say so (pull requests, pushes)
"""
import argparse
import os
import re
import subprocess
import sys

WORKFLOW = '.github/workflows/backend-deploy.yml'
# Paths that cannot change the bot's memory or solve time: the API layer, the stats and
# leaderboard stores, and files that never run on the server. A trailing / is a folder.
EXEMPT = (
    'backend/api/',
    'backend/bot/src/game/global_stats_store.py',
    'backend/bot/src/game/hand_store.py',
    'backend/bot/src/game/player_store.py',
    'backend/bot/tests/', 'backend/bot/scripts/', 'backend/bot/docs/', 'backend/bot/pytest.ini',
    'backend/core-rs/parity/', 'backend/requirements-dev.txt',
    'frontend/', 'docs/', '.github/',
)
SETTING = re.compile(r'"(ALLIN_[A-Z0-9_]+)"\s*:\s*("[^"]*"|\$\w+)')


def is_exempt(path):
    if '/' not in path and path.endswith('.md'):
        return True
    return any(path.startswith(e) if e.endswith('/') else path == e for e in EXEMPT)


def settings(workflow_text):
    """The serving settings the deploy writes to Lightsail."""
    return dict(SETTING.findall(workflow_text))


def reasons(changed, old_workflow, new_workflow, tested_manifest, manifest):
    """Why a load test is needed; empty when it is not."""
    out = []
    if not manifest or tested_manifest != manifest:
        out.append('bot files: the release manifest is not the load-tested one')
    old, new = settings(old_workflow), settings(new_workflow)
    if not new:
        out.append(f'no serving settings found in {WORKFLOW}')
    out += [f'server setting: {k}' for k in sorted(old.keys() | new.keys()) if old.get(k) != new.get(k)]
    return out + [f'file: {p}' for p in changed if not is_exempt(p)]


def git(*args):
    return subprocess.run(('git', *args), check=True, capture_output=True, text=True).stdout


def check(tested, tested_manifest, manifest):
    if not re.fullmatch(r'[0-9a-f]{40}', tested):
        return ['ALLIN_V3_RESOURCE_GATE_COMMIT is not set to a full commit SHA']
    try:
        git('merge-base', '--is-ancestor', tested, 'HEAD')
    except subprocess.CalledProcessError:
        return [f'the load-tested commit {tested[:7]} is not in the history of this one']
    # --no-renames lists both sides of a move, so nothing leaves a tested path unnoticed.
    changed = git('diff', '--name-only', '--no-renames', '-z', tested, 'HEAD').split('\0')
    return reasons([p for p in changed if p], git('show', f'{tested}:{WORKFLOW}'),
                   git('show', f'HEAD:{WORKFLOW}'), tested_manifest, manifest)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--report', action='store_true', help='never fail, only say what a deploy would need')
    report = ap.parse_args().report
    tested = os.environ.get('RESOURCE_COMMIT', '')
    why = check(tested, os.environ.get('RESOURCE_MANIFEST', ''), os.environ.get('REVIEWED_MANIFEST', ''))
    if not why:
        print(f'::notice::No new load test needed: nothing that affects it changed since {tested[:7]}.')
        return 0
    print(f"::{'notice' if report else 'error'}::Deploying this needs a new load test. "
          'After it passes, set ALLIN_V3_RESOURCE_GATE_COMMIT to the tested commit.')
    print('\n'.join(f'  - {r}' for r in why))
    return 0 if report else 1


if __name__ == '__main__':
    sys.exit(main())
