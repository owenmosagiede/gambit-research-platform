#!/usr/bin/env python3
"""Project private operational checks into one public, non-sensitive health bit."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

ROOT = Path('/srv/gambit/research_platform')
OUTPUT = Path('/run/gambit-health/status.json')
BACKUP = Path('/var/lib/gambit-backup/status.json')
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_state import select_backup, attempt_in_progress


def checks(root, backup, *, now, worker, mounted, disk, backup_state=None):
    result = {'volume': mounted, 'worker': worker.get('healthy') is True}
    result['capacity'] = all(disk(path).free >= 5 * 1024 ** 3 for path in (root, Path('/')))
    state=backup_state if backup_state is not None else select_backup(backup,now=now)
    result['backup'] = state['recovery_eligible'] or (
        state['last_successful_error'] is None and attempt_in_progress(state['latest_attempt'],now=now))
    return result


def main():
    if os.geteuid() != 0: raise SystemExit('Run under the root-owned health service')
    from services.research_worker import external_health
    now = time.time()
    backup_state=select_backup(BACKUP,now=now)
    try:
        result = checks(ROOT, BACKUP, now=now, worker=external_health(ROOT),
                        mounted=ROOT.parent.is_mount(), disk=shutil.disk_usage,backup_state=backup_state)
    except Exception:
        result = {'monitor': False}
    value = {'checked_at': now, 'healthy': all(result.values()), 'checks': result,
             'backup_state':backup_state,'warnings':backup_state['warnings']}
    OUTPUT.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    shutil.chown(OUTPUT.parent, user='root', group='gambit')
    fd, temporary = tempfile.mkstemp(dir=OUTPUT.parent, prefix='.health-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream); stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
        shutil.chown(temporary, user='root', group='gambit'); os.chmod(temporary, 0o640)
        os.replace(temporary, OUTPUT)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


if __name__ == '__main__': main()
