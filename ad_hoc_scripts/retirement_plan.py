"""Read-only version planner. Prints a command for human review, never runs it."""
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess


PROJECT = 'crockersrules-hrd'
SCOPE = [f'--project={PROJECT}', '--service=default']
# SHA-1 is the file identifier returned by App Engine. Compare it to the exact
# deployed source revisions, never to a guessed version name or creation date.
OLD_SIGN_IN = {
    '034e0323af488df617a647865874f158326bac47',  # 7a56d1a
    'cf6542603ad56c82ff48c953f1d7d56f9929272b',  # e0ea8e0
    'b70610a8e217660180a56277f2bf448b2da5de44',  # e16cfe0
    'f460b827629c41ada24d3d1935c87cc5784cffa7',  # f7b483c
}
BEFORE_CLAIMS = 'db58df865bb3c72b108f45903e25c928e5d0025d'


def metadata(action, fields, *args):
    if action not in ('list', 'describe'):
        raise ValueError('Only inventory reads are supported')
    return json.loads(subprocess.check_output([
        'gcloud', 'app', 'versions', action, *args, *SCOPE, f'--format=json({fields})',
    ]))


def plan():
    source = Path(__file__).resolve().parents[1] / 'main.py'
    local = hashlib.sha1(source.read_bytes(), usedforsecurity=False).hexdigest()
    inventory = metadata('list', 'version.id,version.servingStatus,traffic_split')
    hashes = {}
    live = []
    for row in inventory:
        version = row['version']
        if version['servingStatus'] != 'SERVING':
            continue
        name = version['id']
        if not re.fullmatch('[a-z][a-z0-9-]*', name) or row['traffic_split'] not in (0, 1):
            raise ValueError('Unexpected version or active traffic split. Review manually.')
        if row['traffic_split'] == 1:
            live.append(name)
        details = metadata('describe', 'id,servingStatus,deployment.files', name)
        if details['id'] != name or details['servingStatus'] != 'SERVING':
            raise ValueError('Inventory changed. Recheck it.')
        hashes[name] = details['deployment']['files']['main.py']['sha1Sum']
    if len(live) != 1 or hashes[live[0]] not in {BEFORE_CLAIMS, local}:
        raise ValueError('Expected one recognized release at 100% traffic.')
    retire = OLD_SIGN_IN.copy()
    if hashes[live[0]] == local and local != BEFORE_CLAIMS:
        retire.add(BEFORE_CLAIMS)
    return live[0], [name for name, digest in hashes.items()
                     if name != live[0] and digest in retire]


if __name__ == '__main__':
    current, candidates = plan()
    print('Current release:', current)
    print('Review all other serving versions and preserve a compatible rollback.')
    if candidates:
        print('Proposed command only. Check traffic again immediately before use.')
        print(shlex.join(['gcloud', 'app', 'versions', 'delete', *candidates, *SCOPE]))
    else:
        print('No recognized obsolete builds at zero traffic.')
