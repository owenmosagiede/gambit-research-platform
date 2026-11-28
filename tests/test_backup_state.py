"""Recovery capture evidence stays separate from an unchanged failed attempt."""
from datetime import datetime,timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

spec=importlib.util.spec_from_file_location('backup_state_test',Path(__file__).resolve().parents[1]/'deploy/backup_state.py')
state=importlib.util.module_from_spec(spec);spec.loader.exec_module(state)


def stamp(seconds):
    return datetime.fromtimestamp(seconds,timezone.utc).isoformat()


class BackupStateTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.latest=self.root/'status.json'
        self.pointer=self.root/'last-successful.json';self.now=200000
        self.failed={'status':'failed','started_at':stamp(self.now-1000),'finished_at':stamp(self.now-500),
                     'phase':'quiescent_reconciliation','phase_started_at':stamp(self.now-900),
                     'error_type':'TimeoutError','error':'reconciliation exceeded its original bound'}
        self.latest.write_text(json.dumps(self.failed))

    def pointer_record(self,age=6*3600,**kwargs):
        value={'status':'succeeded','snapshot_id':'5bd'+'a'*61,'captured_at':stamp(self.now-age),
               'verified_at':stamp(self.now-10),'finished_at':stamp(self.now-10),**kwargs}
        self.pointer.write_text(json.dumps(value));return value

    def test_fresh_verified_capture_eligible_while_latest_failure_remains_visible_and_unwritten(self):
        good=self.pointer_record()
        before={p.name:p.read_bytes() for p in self.root.iterdir()}
        result=state.select_backup(self.latest,now=self.now)
        self.assertTrue(result['recovery_eligible'])
        self.assertEqual(result['last_successful'],good)
        self.assertEqual(result['latest_attempt'],self.failed)
        self.assertIn('LATEST_BACKUP_FAILED',[w['code'] for w in result['warnings']])
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.root.iterdir()})

    def test_capture_expiry_uses_original_capture_not_recent_verification(self):
        self.pointer_record(age=36*3600+1,verified_at=stamp(self.now),finished_at=stamp(self.now))
        result=state.select_backup(self.latest,now=self.now)
        self.assertFalse(result['recovery_eligible'])
        self.assertEqual(result['capture_age_seconds'],36*3600+1)
        self.assertIn('LAST_SUCCESSFUL_EXPIRED',[w['code'] for w in result['warnings']])
        self.pointer_record(age=36*3600)
        self.assertTrue(state.select_backup(self.latest,now=self.now)['recovery_eligible'])

    def test_future_capture_is_rejected(self):
        self.pointer_record(age=-1)
        result=state.select_backup(self.latest,now=self.now)
        self.assertFalse(result['recovery_eligible'])
        self.assertEqual(result['last_successful_error'],'LAST_SUCCESSFUL_FUTURE')

    def test_pointer_requires_exact_snapshot_id_while_legacy_alias_remains_compatible(self):
        for snapshot_id in ('short-alias','A'*64,'g'*64,'a'*63):
            self.pointer_record(snapshot_id=snapshot_id)
            self.assertFalse(state.select_backup(self.latest,now=self.now)['recovery_eligible'])
        self.pointer.unlink()
        self.latest.write_text(json.dumps({'status':'succeeded','snapshot_id':'legacy-alias','finished_at':stamp(self.now)}))
        self.assertTrue(state.select_backup(self.latest,now=self.now)['recovery_eligible'])

    def test_present_malformed_pointer_never_falls_back_to_latest_success(self):
        self.latest.write_text(json.dumps({'status':'succeeded','snapshot_id':'legacy','finished_at':stamp(self.now)}))
        for raw in (b'invalid',b'{}',b'{"status":"succeeded","status":"succeeded"}',
                    b'{"status":"succeeded","snapshot_id":"x","verified_at":"2026-01-01T00:00:00Z"}'):
            self.pointer.write_bytes(raw)
            result=state.select_backup(self.latest,now=self.now)
            self.assertFalse(result['recovery_eligible'],raw)
            self.assertEqual(result['last_successful_error'],'LAST_SUCCESSFUL_INVALID')

    def test_unsafe_pointer_permissions_symlink_and_bound_fail_closed(self):
        self.pointer_record();self.pointer.chmod(0o660)
        self.assertFalse(state.select_backup(self.latest,now=self.now)['recovery_eligible'])
        self.pointer.chmod(0o640);self.pointer.unlink();self.pointer.symlink_to(self.latest)
        self.assertFalse(state.select_backup(self.latest,now=self.now)['recovery_eligible'])
        self.pointer.unlink();self.pointer.write_bytes(b' '*(state.MAX_METADATA_BYTES+1))
        self.assertFalse(state.select_backup(self.latest,now=self.now)['recovery_eligible'])

    def test_missing_pointer_only_allows_successful_legacy_latest_with_original_age(self):
        self.assertFalse(state.select_backup(self.latest,now=self.now)['recovery_eligible'])
        self.latest.write_text(json.dumps({'status':'succeeded','snapshot_id':'legacy','finished_at':stamp(self.now-100)}))
        self.assertTrue(state.select_backup(self.latest,now=self.now)['recovery_eligible'])
        self.latest.write_text(json.dumps({'status':'succeeded','snapshot_id':'legacy',
            'captured_at':stamp(self.now-36*3600-1),'finished_at':stamp(self.now)}))
        self.assertFalse(state.select_backup(self.latest,now=self.now)['recovery_eligible'])

    def test_in_progress_grace_does_not_grant_recovery_eligibility(self):
        latest={'status':'uploading','started_at':stamp(self.now-1)}
        self.latest.write_text(json.dumps(latest))
        result=state.select_backup(self.latest,now=self.now)
        self.assertFalse(result['recovery_eligible'])
        self.assertTrue(state.attempt_in_progress(result['latest_attempt'],now=self.now))
