#!/usr/bin/env python3
"""Fail deployment verification unless the intended complete v3 stack is healthy."""
import argparse
import json
import re
import sys


def check(health, commit):
    expected = {'status':'ok', 'commit':commit, 'blueprint':'blueprint_final_v3.db',
                'iterations':1_600_000_000, 'botVersion':'v3', 'keyFormat':'spr5a',
                'menuMode':'capped_pj','abstraction':'v3',
                'abstractionId':'676871128fe5d97fe1acd32df732e273fb9ebf34',
                'sessionNamespace':'policy1','debugOverlay':False,'riverGadget':'auto','riverBackend':'python',
                'riverAlgorithm':'cfrplus','subminimumAnchor':False}
    for field,value in expected.items():
        if health.get(field) != value:
            raise ValueError(f'v3 health contract mismatch: {field}')
    if not isinstance(health.get('policyId'),str) or not re.fullmatch('[0-9a-f]{64}',health['policyId']):
        raise ValueError('v3 policy session identity must be a SHA256')
    cache=health.get('lookupCache') or {}
    budget=cache.get('budgetBytes')
    if set(cache) != {'budgetBytes'} or type(budget) is not int or not 0 <= budget <= 16*1024**2:
        raise ValueError('invalid lookup-cache budget or private activity fields')
    caps=health.get('bucketCaches') or {}
    if set(caps) != {'bucketEntries','riverBucketEntries','riverBoards'} or any(
            type(v) is not int or not 0 < v <= 20_000 for v in caps.values()):
        raise ValueError('bucket-cache limits must be the tested serving caps (<= 20000)')
    if not isinstance(health.get('exploit'),dict) or health['exploit'].get('delta') != .05:
        raise ValueError('v3 exploit tilt must use the validated delta')
    jam=health.get('jamRead')
    if not isinstance(jam,dict) or type(jam.get('jams')) is not int or jam['jams'] <= 0:
        raise ValueError('v3 fitted jam read must be loaded with evidence')
    if health.get('postflopTables') != {'flop':True,'turn':True}:
        raise ValueError('both baked serving tables must be loaded')
    menu=health.get('riverMenu') or {}
    if menu.get('name') != 'A' or menu.get('maxAggressions') != 5:
        raise ValueError('unexpected river menu')
    return True


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--commit',required=True)
    p.add_argument('path',nargs='?',default='-');a=p.parse_args()
    if a.path=='-': health=json.load(sys.stdin)
    else:
        with open(a.path) as stream:health=json.load(stream)
    check(health,a.commit)
    print('Verified intended D1.6B v3 stack and source commit')


if __name__=='__main__':main()
