import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from src.config_store import load_config, save_config
from src.job_queue import JobQueue
from src.web import create_app
from test_security import FakeFarm


class AccessRequestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = str(self.root / 'config.yaml')
        self.config = {
            'web': {'secret_key': 'test-access-requests', 'auth_enabled': True},
            'student_access': {'allowlist': ['existing'], 'banlist': ['banned']},
        }
        save_config(self.path, self.config)
        env = patch.dict(os.environ, {'FARM_CONFIG': self.path})
        env.start()
        self.addCleanup(env.stop)
        self.queue = JobQueue(str(self.root / 'farm.db'), str(self.root / 'uploads'))
        self.app = create_app(FakeFarm(), self.queue, config=self.config, admin_api_key='test-admin-key')

    def client(self, username=None, role='student', display_name=None, app=None):
        client = (app or self.app).test_client()
        if username:
            with client.session_transaction() as session:
                session.update(role=role, username=username, display_name=display_name or username.title())
        return client

    def submit(self, username='alice', display_name=None):
        response = self.client(username, display_name=display_name).post('/api/student-access/requests')
        self.assertEqual(response.status_code, 200)
        return response.get_json()['request']

    def review(self, request_id, decision='approved', username='teacher'):
        return self.client(username, 'staff').post(
            f'/api/student-access/requests/{request_id}/review', json={'decision': decision})

    def test_request_uses_session_identity_and_duplicate_clicks_keep_one_request(self):
        alice = self.client('Alice', display_name='Alice Student')
        response = alice.post('/api/student-access/requests', json={
            'username': 'victim', 'display_name': 'Spoofed', 'status': 'approved',
        })
        request = response.get_json()['request']
        again = self.client('alice').post('/api/student-access/requests').get_json()['request']
        self.assertEqual(request['id'], again['id'])
        self.assertEqual(request['requested_at'], again['requested_at'])
        self.assertEqual(request['username'], 'Alice')
        self.assertEqual(request['display_name'], 'Alice Student')
        self.assertEqual(request['status'], 'pending')
        pending = self.client('teacher', 'staff').get('/api/student-access/requests').get_json()['requests']
        self.assertEqual(len(pending), 1)
        self.assertFalse(alice.get('/api/auth/status').get_json()['print_allowed'])

    def test_approval_persists_username_and_unlocks_existing_student_session(self):
        alice = self.client('alice', display_name='Alice Student')
        record = alice.post('/api/student-access/requests').get_json()['request']
        self.assertEqual(self.review(record['id']).status_code, 200)
        access = load_config(self.path)['student_access']
        self.assertEqual(access['allowlist'], ['existing', 'alice'])
        self.assertEqual(access['banlist'], ['banned'])
        self.assertNotIn('Alice Student', access['allowlist'])
        status = alice.get('/api/auth/status').get_json()
        self.assertTrue(status['print_allowed'])
        self.assertTrue(status['queue_operator'])
        self.assertFalse(status['can_request_access'])
        own = alice.get('/api/student-access/requests').get_json()
        self.assertEqual(own['request']['status'], 'approved')
        self.assertEqual(own['request']['reviewed_by'], 'teacher')
        self.assertFalse(own['can_request'])
        self.assertEqual(self.client('teacher', 'staff').get('/api/student-access/requests').get_json()['requests'], [])

    def test_students_see_only_their_own_request_and_cannot_approve(self):
        record = self.submit()
        bob = self.client('bob')
        own = bob.get('/api/student-access/requests').get_json()
        self.assertIsNone(own['request'])
        self.assertNotIn('requests', own)
        self.assertEqual(bob.post(f"/api/student-access/requests/{record['id']}/review",
                                 json={'decision': 'approved'}).status_code, 403)
        self.assertNotIn('alice', self.config['student_access']['allowlist'])

    def test_anonymous_and_api_key_cannot_submit_or_review_as_students_or_staff(self):
        client = self.client()
        self.assertEqual(client.get('/api/student-access/requests').status_code, 401)
        self.assertEqual(client.post('/api/student-access/requests').status_code, 401)
        headers = {'X-Api-Key': 'test-admin-key'}
        self.assertEqual(client.post('/api/student-access/requests', headers=headers).status_code, 403)
        record = self.submit()
        self.assertEqual(client.post(f"/api/student-access/requests/{record['id']}/review",
                                    json={'decision': 'approved'}, headers=headers).status_code, 403)

    def test_banned_and_already_approved_students_cannot_create_pending_requests(self):
        banned = self.client('banned')
        self.assertFalse(banned.get('/api/auth/status').get_json()['can_request_access'])
        self.assertEqual(banned.post('/api/student-access/requests').status_code, 403)
        approved = self.client('existing').post('/api/student-access/requests').get_json()
        self.assertTrue(approved['already_approved'])
        self.assertEqual(self.client('teacher', 'staff').get('/api/student-access/requests').get_json()['requests'], [])

    def test_ban_added_after_request_blocks_approval_by_username_or_display_name(self):
        for banned in ['ALICE', 'Alice Student']:
            with self.subTest(banned=banned):
                record = self.submit(display_name='Alice Student')
                cfg = load_config(self.path)
                cfg['student_access']['banlist'] = [banned]
                save_config(self.path, cfg)
                response = self.review(record['id'])
                self.assertEqual(response.status_code, 409)
                self.assertNotIn('alice', load_config(self.path)['student_access']['allowlist'])

    def test_declining_leaves_permissions_unchanged_and_allows_a_new_request(self):
        record = self.submit()
        self.assertEqual(self.review(record['id'], 'declined').status_code, 200)
        self.assertEqual(self.config['student_access']['allowlist'], ['existing'])
        alice = self.client('alice')
        self.assertEqual(alice.get('/api/student-access/requests').get_json()['request']['status'], 'declined')
        self.assertFalse(alice.get('/api/auth/status').get_json()['print_allowed'])
        self.assertEqual(alice.post('/api/student-access/requests').get_json()['request']['status'], 'pending')

    def test_pending_requests_survive_restart_and_job_cleanup(self):
        record = self.submit()
        self.queue.clear_expired_jobs(5)
        config = load_config(self.path)
        restarted = create_app(FakeFarm(), self.queue, config=config)
        pending = self.client('teacher', 'staff', app=restarted).get('/api/student-access/requests').get_json()['requests']
        self.assertEqual([item['id'] for item in pending], [record['id']])

    def test_concurrent_approvals_keep_both_students_in_allowlist(self):
        requests = [self.submit('alice'), self.submit('bob')]
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(lambda record: self.review(record['id']), requests))
        self.assertEqual([response.status_code for response in responses], [200, 200])
        self.assertEqual(set(load_config(self.path)['student_access']['allowlist']), {'existing', 'alice', 'bob'})

    def test_failed_config_write_leaves_request_pending_and_access_denied(self):
        record = self.submit()
        with patch('src.config_store.save_config', side_effect=OSError('disk full')):
            self.assertEqual(self.review(record['id']).status_code, 500)
        own = self.client('alice').get('/api/student-access/requests').get_json()
        self.assertEqual(own['request']['status'], 'pending')
        self.assertFalse(own['print_allowed'])
        self.assertEqual(self.config['student_access']['allowlist'], ['existing'])

    def test_invalid_or_already_reviewed_requests_do_not_change_permissions(self):
        self.assertEqual(self.review(999).status_code, 404)
        record = self.submit()
        self.assertEqual(self.review(record['id'], 'staff').status_code, 400)
        self.assertEqual(self.review(record['id'], 'declined').status_code, 200)
        self.assertEqual(self.review(record['id']).status_code, 409)
        self.assertNotIn('alice', self.config['student_access']['allowlist'])

    def test_cross_site_requests_are_rejected(self):
        alice = self.client('alice')
        response = alice.post('/api/student-access/requests', headers={'Origin': 'https://untrusted.example'})
        self.assertEqual(response.status_code, 403)
