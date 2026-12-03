import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from src.config_store import load_config, save_config
from src.job_queue import JobQueue
from src.web import create_app
from test_security import FakeFarm


class JobRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.queue = JobQueue(str(root / 'farm.db'), str(root / 'uploads'))
        self.now = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
        self.source = root / 'uploads' / 'shared.gcode'
        self.source.write_text('G28\n')

    def job(self, status, age, finished_age=None):
        job_id = self.queue.add_job('shared.gcode', 'shared.gcode', str(self.source))
        with self.queue._get_conn() as conn:
            conn.execute('UPDATE jobs SET status=?, created_at=?, completed_at=? WHERE id=?', (
                status, (self.now - timedelta(days=age)).isoformat(),
                None if finished_age is None else (self.now - timedelta(days=finished_age)).isoformat(),
                job_id,
            ))
        return job_id

    def test_removes_old_unprinted_and_finished_jobs_but_preserves_active_and_recent(self):
        expired = [self.job('queued', 8)]
        expired += [self.job(status, 30, 8) for status in ('completed', 'failed', 'cancelled')]
        keep = [self.job(status, 30) for status in ('uploading', 'printing', 'paused', 'assigned')]
        keep += [self.job('queued', 6), self.job('queued', 7)]
        keep += [self.job(status, 30, 1) for status in ('completed', 'failed', 'cancelled')]
        self.assertEqual(self.queue.clear_expired_jobs(7, self.now), len(expired))
        for job_id in expired:
            self.assertIsNone(self.queue.get_job(job_id))
        for job_id in keep:
            self.assertIsNotNone(self.queue.get_job(job_id))
        self.assertTrue(self.source.exists(), 'Shared uploads and library files must be kept')
        self.assertEqual(self.queue.clear_expired_jobs(7, self.now), 0)

    def test_disabled_does_not_remove_any_jobs(self):
        job_id = self.job('queued', 100)
        self.assertEqual(self.queue.clear_expired_jobs(0, self.now), 0)
        self.assertIsNotNone(self.queue.get_job(job_id))

    def test_legacy_linked_history_does_not_block_cleanup(self):
        expired = self.job('completed', 30, 8)
        queued = self.job('queued', 30)
        recent = self.job('completed', 30, 1)
        active = self.job('printing', 30)
        with self.queue._get_conn() as conn:
            conn.execute('''CREATE TABLE job_history (
                id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL,
                FOREIGN KEY (job_id) REFERENCES jobs(id))''')
            conn.executemany('INSERT INTO job_history(job_id) VALUES (?)',
                             [(job_id,) for job_id in (expired, queued, recent, active)])
        self.assertEqual(self.queue.clear_expired_jobs(7, self.now), 2)
        with self.queue._get_conn() as conn:
            remaining = [row[0] for row in conn.execute('SELECT job_id FROM job_history ORDER BY job_id')]
            self.assertEqual(remaining, [recent, active])
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertIsNone(self.queue.get_job(expired))
        self.assertIsNone(self.queue.get_job(queued))
        self.assertIsNotNone(self.queue.get_job(recent))
        self.assertIsNotNone(self.queue.get_job(active))

    def test_legacy_finished_jobs_use_created_date(self):
        self.job('completed', 30)
        self.assertEqual(self.queue.clear_expired_jobs(7, self.now), 1)

    def test_invalid_intervals_are_rejected(self):
        for days in (-1, 3651, True, 1.5, '7', None):
            with self.subTest(days=days), self.assertRaises(ValueError):
                self.queue.clear_expired_jobs(days, self.now)

    def make_client(self):
        config_path = str(Path(self.temp.name) / 'config.yaml')
        config = {'web': {'auth_enabled': True}, 'ui': {'timezone': 'Australia/Adelaide'}}
        save_config(config_path, config)
        env = patch.dict(os.environ, {'FARM_CONFIG': config_path})
        env.start()
        self.addCleanup(env.stop)
        app = create_app(FakeFarm(), self.queue, config=config, admin_api_key='retention-test')
        client = app.test_client()
        client.environ_base['HTTP_X_API_KEY'] = 'retention-test'
        return client, config, config_path

    def test_settings_save_persist_and_apply_without_restart(self):
        client, config, config_path = self.make_client()
        self.assertEqual(client.get('/api/ui/config').get_json()['job_auto_clear_days'], 0)
        self.job('queued', 30)
        response = client.post('/api/ui/config', json={'job_auto_clear_days': 7})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(load_config(config_path)['ui']['job_auto_clear_days'], 7)
        self.assertEqual(client.get('/api/ui/config').get_json()['job_auto_clear_days'], 7)
        self.assertEqual(config['ui']['timezone'], 'Australia/Adelaide')
        self.assertEqual(self.queue.clear_expired_jobs(config['ui']['job_auto_clear_days'], self.now), 1)
        self.assertIn(b'id="jobAutoClearDays"', client.get('/').data)
        self.assertEqual(client.post('/api/ui/config', json={'job_auto_clear_days': 0}).status_code, 200)
        self.assertEqual(config['ui']['job_auto_clear_days'], 0)

    def test_invalid_settings_are_not_saved(self):
        client, config, config_path = self.make_client()
        for days in (-1, 3651, True, 1.5, '7', None):
            with self.subTest(days=days):
                response = client.post('/api/ui/config', json={'job_auto_clear_days': days})
                self.assertEqual(response.status_code, 400)
                self.assertNotIn('job_auto_clear_days', load_config(config_path)['ui'])
                self.assertNotIn('job_auto_clear_days', config['ui'])

    def test_only_staff_can_change_retention(self):
        client, config, _ = self.make_client()
        client.environ_base.pop('HTTP_X_API_KEY')
        with client.session_transaction() as session:
            session.update(role='student', username='student')
        self.assertEqual(client.post('/api/ui/config', json={'job_auto_clear_days': 7}).status_code, 403)
        self.assertNotIn('job_auto_clear_days', config['ui'])
