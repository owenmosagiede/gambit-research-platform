#!/usr/bin/env python3
"""Run research independently of the web server. SIGTERM finishes the current submission."""
import os
from pathlib import Path
import sys
import argparse
import json
import time
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from services.research_worker import run_service

if __name__ == '__main__':
    try:
        root = Path(__file__).resolve().parents[1]
        parser = argparse.ArgumentParser()
        parser.add_argument('--pool-control', choices=('reconcile', 'resume'))
        parser.add_argument('--epoch', type=int)
        parser.add_argument('--session-id')
        parser.add_argument('--reconciliation-sha256')
        parser.add_argument('--timeout-seconds', type=float, default=30)
        args = parser.parse_args()
        if args.pool_control:
            if args.epoch is None or not args.session_id:
                raise RuntimeError('A one-shot pool control requires the exact current epoch and session')
            if args.pool_control == 'resume' and not args.reconciliation_sha256:
                raise RuntimeError('Resume requires the current session\'s reconciliation receipt SHA')
            from research.store import install_bytes, read_json
            from research.contracts import canonical
            directory = root/'storage/catalog/operations/worker_pool_control'
            command_id = str(uuid.uuid4())
            value = {'operation': args.pool_control, 'epoch': args.epoch, 'session_id': args.session_id}
            if args.pool_control == 'resume': value['reconciliation_sha256'] = args.reconciliation_sha256
            install_bytes(directory/('COMMAND_' + command_id + '.json'), canonical(value) + b'\n')
            receipt = directory/('RECEIPT_' + command_id + '.json')
            deadline = time.monotonic() + args.timeout_seconds
            while not receipt.exists():
                if time.monotonic() >= deadline: raise RuntimeError('The command remains recorded; inspect its receipt before submitting another')
                time.sleep(.1)
            result = read_json(receipt); print(json.dumps(result, sort_keys=True))
            raise SystemExit(0 if result['state'] == 'accepted' else 1)
        if os.environ.get('GAMBIT_WORKER_POOL_ENABLED') == '1':
            from services.worker_pool import PoolResearchJobs
            raise SystemExit(run_service(root, jobs_factory=PoolResearchJobs))
        from services.worker_pool_config import require_legacy_ownership
        require_legacy_ownership(root)
        lane_count = os.environ.get("GAMBIT_RESEARCH_WORKERS", "1")
        if lane_count == "1":
            raise SystemExit(run_service(root))
        if lane_count == "2":
            from services.two_workers import ParallelResearchJobs
            raise SystemExit(run_service(root, jobs_factory=ParallelResearchJobs))
        raise RuntimeError("GAMBIT_RESEARCH_WORKERS must be 1 or 2")
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
