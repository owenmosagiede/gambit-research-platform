#!/usr/bin/env python3
"""Explicit shared-input preparation; never submits or executes research."""
import argparse
import json
from pathlib import Path
import signal
import sys
import threading

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from data.shared_inputs import directory
from runtime import input_preparation
from runtime.research_jobs import implementation


def document(path):
    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError('Preparation request document exceeds its bound')
    return json.loads(path.read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    enqueue = commands.add_parser('request', help='Record deterministic input requirements only')
    enqueue.add_argument('--plan', type=Path, required=True)
    enqueue.add_argument('--phase', choices=['P1', 'P2'], default='P1')
    enqueue.add_argument('--horizons', help='Comma-separated subset of the frozen plan horizons')
    enqueue.add_argument('--request-id', help='Original research job; mandatory for P2')
    enqueue.add_argument('--admission', type=Path)
    enqueue.add_argument('--output', type=Path)
    run = commands.add_parser('run', help='Build pending shared inputs, without research execution')
    run.add_argument('--limit', type=int, default=1)
    run.add_argument('--watch-seconds', type=int, help='Explicit continuous publisher; minimum two seconds')
    run.add_argument('--audit-ready', action='store_true', help='Explicit one-pass integrity audit of previously READY artifacts')
    status = commands.add_parser('status')
    status.add_argument('--receipt', type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    directory(root)  # Reject absent, relative, symlinked or overlapping output paths.
    if args.command == 'request':
        plan = document(args.plan)
        horizons = list(map(int, args.horizons.split(','))) if args.horizons else plan.get('horizons', [1, 7, 21, 63, 252])
        admission = document(args.admission) if args.admission else None
        receipt = input_preparation.request(root, plan, implementation(), phase=args.phase,
                                            horizons=horizons, admission=admission, request_id=args.request_id)
        if args.output:
            args.output.write_text(json.dumps(receipt, indent=2) + '\n')
        print(json.dumps(receipt, sort_keys=True))
        return 0
    if args.command == 'status':
        print(json.dumps(input_preparation.status(root, document(args.receipt)), sort_keys=True))
        return 0
    if not 1 <= args.limit <= 100:
        parser.error('Preparation limit must be between one and 100 artifacts')
    if args.watch_seconds is not None and args.watch_seconds < 2:
        parser.error('Publisher refresh must be at least two seconds')
    if args.audit_ready and args.watch_seconds is not None:
        parser.error('READY audits are explicit finite jobs, separate from continuous publishing')
    stopping = threading.Event()
    def drain(signum, frame):
        stopping.set()
    previous = {s: signal.signal(s, drain) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        while not stopping.is_set():
            results = input_preparation.process_pending(root, limit=args.limit,
                stopped=stopping.is_set, audit_ready=args.audit_ready)
            for result in results:
                print(json.dumps(result, sort_keys=True), flush=True)
            if args.watch_seconds is None:
                return 1 if any(r['state'] in ('failed', 'invalid') for r in results) else 0
            if not results:
                stopping.wait(args.watch_seconds)
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
