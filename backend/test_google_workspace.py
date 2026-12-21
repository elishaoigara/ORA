import copy
import os
import unittest
from unittest.mock import patch, Mock
from urllib.parse import urlparse, parse_qs
from cryptography.fernet import Fernet
from fastapi import FastAPI, Depends, Header, HTTPException
from fastapi.testclient import TestClient
from mini import google_workspace as google
from mini import google_tools


class MemoryStore:
    def __init__(self):
        self.state = {'sessions': [{'id': 'owner', 'expires_at': '2999-01-01', 'device_id': None}]}
    def read(self):
        return copy.deepcopy(self.state)
    def mutate(self, fn):
        state = copy.deepcopy(self.state)
        result = fn(state)
        self.state = state
        return result


class GoogleTests(unittest.TestCase):
    def setUp(self):
        self.previous_db = google._db
        self.env = patch.dict(os.environ, {
            'GOOGLE_CLIENT_ID': 'client',
            'GOOGLE_CLIENT_SECRET': 'secret',
            'GOOGLE_REDIRECT_URI': 'https://backend.test/api/v2/google/callback',
            'ORA_GOOGLE_TOKEN_KEY': Fernet.generate_key().decode(),
        }, clear=False)
        self.env.start()
        os.environ.pop('GOOGLE_REFRESH_TOKEN', None)
        os.environ.pop('ORA_GOOGLE_SCOPES', None)
        self.store = MemoryStore()
        app = FastAPI()
        def identity(authorization: str = Header(default='')):
            if authorization not in ('owner', 'phone'):
                raise HTTPException(401)
            return {'id': 'owner', 'device_id': None if authorization == 'owner' else 'phone'}
        def owner(auth=Depends(identity)):
            if auth['device_id']:
                raise HTTPException(403)
            return auth
        google.install(app, lambda: self.store, identity, owner, lambda *_: None)
        self.client = TestClient(app, base_url='https://backend.test', follow_redirects=False)
        self.auth = {'Authorization': 'owner'}

    def tearDown(self):
        self.env.stop()
        google._db = self.previous_db

    def begin(self):
        result = self.client.post('/api/v2/google/connect', headers=self.auth)
        self.assertEqual(result.status_code, 200)
        start = self.client.get(result.json()['url'])
        self.assertEqual(start.status_code, 303)
        query = parse_qs(urlparse(start.headers['location']).query)
        return result.json()['url'], query['state'][0], query['scope'][0].split()

    def connect_with_scopes(self, scopes=None):
        _, state, _ = self.begin()
        chosen = google.SCOPES if scopes is None else scopes
        token = {'refresh_token': 'private-refresh', 'access_token': 'private-access', 'scope': ' '.join(chosen)}
        with patch.object(google, 'token_post', return_value=token), patch.object(
            google.requests, 'get', return_value=Mock(ok=True, json=lambda: {'email': 'owner@example.com'})
        ):
            r = self.client.get('/api/v2/google/callback', params={'state': state, 'code': 'code'})
            self.assertEqual(r.status_code, 200)

    def test_owner_only_and_one_time_link(self):
        self.assertEqual(self.client.post('/api/v2/google/connect').status_code, 401)
        self.assertEqual(self.client.post('/api/v2/google/connect', headers={'Authorization': 'phone'}).status_code, 403)
        url, state, scopes = self.begin()
        self.assertIn('https://www.googleapis.com/auth/gmail.readonly', scopes)
        self.assertIn('https://www.googleapis.com/auth/gmail.send', scopes)
        self.assertIn('https://www.googleapis.com/auth/contacts.readonly', scopes)
        self.assertIn('https://www.googleapis.com/auth/tasks', scopes)
        self.assertEqual(self.client.get(url).status_code, 400)
        self.assertEqual(self.client.get('/api/v2/google/callback', params={'state': state, 'error': 'access_denied'}).status_code, 200)
        self.assertEqual(self.client.get('/api/v2/google/callback', params={'state': state, 'code': 'reuse'}).status_code, 400)

    def test_wrong_state_cannot_exchange_code(self):
        self.begin()
        with patch.object(google, 'token_post') as exchange:
            r = self.client.get('/api/v2/google/callback', params={'state': 'wrong', 'code': 'code'})
            self.assertEqual(r.status_code, 400)
            exchange.assert_not_called()

    def test_missing_cookie_cannot_exchange(self):
        _, state, _ = self.begin()
        self.client.cookies.clear()
        with patch.object(google, 'token_post') as exchange:
            self.assertEqual(self.client.get('/api/v2/google/callback', params={'state': state, 'code': 'code'}).status_code, 400)
            exchange.assert_not_called()

    def test_success_encryption_status_and_disconnect(self):
        self.connect_with_scopes()
        self.assertNotIn('private-refresh', str(self.store.state))
        status = self.client.get('/api/v2/google/status', headers=self.auth).json()
        self.assertTrue(status['connected'])
        self.assertFalse(status['needs_upgrade'])
        self.assertTrue(all(status['services'].values()))
        self.assertNotIn('private-', str(status))
        self.assertEqual(self.client.delete('/api/v2/google/connection', headers={'Authorization': 'phone'}).status_code, 403)
        with patch.object(google.requests, 'post', return_value=Mock(status_code=200)):
            self.assertTrue(self.client.delete('/api/v2/google/connection', headers=self.auth).json()['disconnected'])
        self.assertFalse(google.connected())

    def test_partial_legacy_scopes_keep_existing_tools_and_flag_upgrade(self):
        from mini.tools import catalog
        legacy_scopes = (
            google.SERVICE_SCOPES['email']
            + google.SERVICE_SCOPES['calendar']
            + google.SERVICE_SCOPES['drive']
            + google.SERVICE_SCOPES['docs']
            + google.SERVICE_SCOPES['sheets']
        )
        self.store.state['google_private'] = {
            'credential': google.seal({'refresh_token': 'tok', 'scopes': legacy_scopes, 'email': 'owner@example.com'}),
            'connection_id': 'conn-legacy',
        }
        status = self.client.get('/api/v2/google/status', headers=self.auth).json()
        self.assertTrue(status['connected'])
        self.assertTrue(status['needs_upgrade'])
        self.assertTrue(status['services']['drive'])
        self.assertFalse(status['services']['gmail'])
        by_name = {t['name']: t for t in catalog()}
        self.assertTrue(by_name['google.drive.search']['connected'])
        self.assertFalse(by_name['email.search']['connected'])

    def test_gmail_uses_unified_oauth_with_env_fallback(self):
        from mini.tools import Runtime, catalog
        self.connect_with_scopes()
        by_name = {t['name']: t for t in catalog()}
        self.assertTrue(by_name['email.search']['connected'])
        self.assertTrue(by_name['email.send']['connected'])

        runtime = Runtime(self.store, lambda *args: None)
        with patch.object(google, 'access_token', return_value='ws-token') as get_tok, patch('mini.tools.http') as mock_http:
            mock_http.side_effect = [
                {'messages': [{'id': 'm1'}]},
                {'id': 'm1', 'snippet': 'Hello from Gmail'},
            ]
            res = runtime.run('email.search', {'query': 'from:alice'}, {'id': 'owner'}, 'req-gmail-read')
            self.assertEqual(res['status'], 'completed')
            get_tok.assert_called_with('gmail')
            self.assertTrue(mock_http.call_args_list[0].args[0].startswith('https://gmail.googleapis.com/gmail/v1/users/me/messages'))

        # Approval gating and account-switch protection for email.send
        run = runtime.run('email.send', {'to': 'bob@example.com', 'subject': 'Hi', 'body': 'Test body'}, {'id': 'owner'}, 'req-gmail-send')
        self.assertEqual(run['status'], 'awaiting_approval')
        with patch.object(google, 'access_token', return_value='ws-token'), patch('mini.tools.http', return_value={'id': 'sent-1'}) as mock_http:
            approved = runtime.approve(run['id'], {'id': 'owner'})
            self.assertEqual(approved['status'], 'completed')
            mock_http.assert_called_once()

        # Legacy GOOGLE_REFRESH_TOKEN fallback when Workspace OAuth is disconnected
        self.store.state.pop('google_private', None)
        with patch.dict(os.environ, {'GOOGLE_REFRESH_TOKEN': 'legacy-refresh'}):
            by_name_fallback = {t['name']: t for t in catalog()}
            self.assertTrue(by_name_fallback['email.search']['connected'])
            with patch('mini.tools.requests.post', return_value=Mock(raise_for_status=lambda: None, json=lambda: {'access_token': 'legacy-access'})), \
                    patch('mini.tools.http', return_value={'messages': []}):
                res_fallback = runtime.run('email.search', {'query': 'invoice'}, {'id': 'owner'}, 'req-legacy-gmail')
                self.assertEqual(res_fallback['status'], 'completed')

    def test_expanded_drive_contacts_tasks_and_calendar_tools(self):
        from mini.tools import Runtime
        self.connect_with_scopes()
        runtime = Runtime(self.store, lambda *args: None)

        # Drive read exports Google Docs to plain text
        with patch.object(google_tools, 'call', return_value={'id': 'doc123', 'name': 'Spec', 'mimeType': 'application/vnd.google-apps.document'}), \
                patch.object(google_tools, 'call_raw_text', return_value=('Exported text', False)):
            res = runtime.run('google.drive.read', {'id': 'doc123'}, {'id': 'owner'}, 'req-drive-read')
            self.assertEqual(res['status'], 'completed')
            self.assertEqual(res['result']['content'], 'Exported text')

        # Contacts search
        with patch.object(google_tools, 'call', return_value={
            'results': [{'person': {'resourceName': 'people/c1', 'names': [{'displayName': 'Ada Lovelace'}], 'emailAddresses': [{'value': 'ada@example.com'}]}}],
        }):
            res = runtime.run('google.contacts.search', {'query': 'Ada'}, {'id': 'owner'}, 'req-contacts')
            self.assertEqual(res['status'], 'completed')
            self.assertEqual(res['result']['contacts'][0]['name'], 'Ada Lovelace')

        # Google Tasks create requires approval
        run_task = runtime.run('google.tasks.create', {'title': 'Pay cloud bill'}, {'id': 'owner'}, 'req-gtask')
        self.assertEqual(run_task['status'], 'awaiting_approval')
        with patch.object(google_tools, 'call', return_value={'id': 'gt1', 'title': 'Pay cloud bill'}) as call_mock:
            done_task = runtime.approve(run_task['id'], {'id': 'owner'})
            self.assertEqual(done_task['status'], 'completed')
            call_mock.assert_called_once()

        # Calendar update requires approval and previews current event
        with patch('mini.tools.google', return_value={'id': 'ev1', 'summary': 'Old title', 'start': {'dateTime': '2026-12-10T10:00:00+00:00'}, 'end': {'dateTime': '2026-12-10T11:00:00+00:00'}}):
            run_cal = runtime.run('calendar.update', {'id': 'ev1', 'title': 'Updated title'}, {'id': 'owner'}, 'req-cal-upd')
            self.assertEqual(run_cal['status'], 'awaiting_approval')
            self.assertEqual(run_cal['preview']['current']['summary'], 'Old title')
        with patch('mini.tools.google', return_value={'id': 'ev1', 'summary': 'Updated title'}) as g_mock:
            done_cal = runtime.approve(run_cal['id'], {'id': 'owner'})
            self.assertEqual(done_cal['status'], 'completed')
            g_mock.assert_called_once()

    def test_expired_or_revoked_session(self):
        _, state, _ = self.begin()
        self.store.state['sessions'] = []
        self.assertEqual(self.client.get('/api/v2/google/callback', params={'state': state, 'code': 'code'}).status_code, 400)

    def test_sheet_rejects_unbounded_reads(self):
        for value in ['A:Z', 'Sheet1!A1:AZ200', 'Sheet1!A1:B201']:
            with self.assertRaises(HTTPException):
                google_tools.bounded_range(value)

    def test_sheet_stale_approval_does_not_write(self):
        with patch.object(google_tools, 'read', return_value={'values': [['changed']]}), patch.object(google_tools, 'call') as call:
            with self.assertRaises(HTTPException):
                google_tools.write('google.sheets.write', {'id': 'sheet123', 'range': 'A1:A1', 'rows': [['new']], 'before': {'values': [['old']]}})
            call.assert_not_called()

    def test_google_writes_wait_for_approval_and_account_change_blocks_them(self):
        from mini.tools import Runtime
        runtime = Runtime(self.store, lambda *args: None)
        with patch.object(google, 'connected', return_value=True), patch.object(google, 'connection_id', return_value='first'), patch.object(google_tools, 'write') as write:
            run = runtime.run('google.docs.create', {'title': 'Plan', 'text': 'Body'}, {'id': 'owner'}, 'request123')
            self.assertEqual(run['status'], 'awaiting_approval')
            write.assert_not_called()
        with patch.object(google, 'connected', return_value=True), patch.object(google, 'connection_id', return_value='different'), patch.object(google_tools, 'write') as write:
            result = runtime.approve(run['id'], {'id': 'owner'})
            self.assertEqual(result['status'], 'needs_review')
            write.assert_not_called()

    def test_setup_reports_every_missing_setting_without_values(self):
        with patch.dict(os.environ, {}, clear=False):
            for key in ('GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET', 'GOOGLE_REDIRECT_URI', 'ORA_GOOGLE_TOKEN_KEY'):
                os.environ.pop(key, None)
            detail = google.setup_detail('https://backend.test/')
            self.assertFalse(detail['ready'])
            self.assertEqual(set(detail['problems']), {'GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET',
                                                       'GOOGLE_REDIRECT_URI', 'ORA_GOOGLE_TOKEN_KEY'})
            self.assertEqual(detail['expected_redirect_uri'], 'https://backend.test/api/v2/google/callback')
            self.assertTrue(all(check['state'] == 'missing' for check in detail['checks']))
            response = self.client.get('/api/v2/google/status', headers=self.auth)
            self.assertFalse(response.json()['configured'])
            self.assertEqual(len(response.json()['setup']['checks']), 4)

    def test_setup_marks_present_but_invalid_values(self):
        with patch.dict(os.environ, {'GOOGLE_CLIENT_ID': 'cid-should-not-leak',
                                     'GOOGLE_CLIENT_SECRET': 'csecret-should-not-leak',
                                     'GOOGLE_REDIRECT_URI': 'https://ora-tan-three.vercel.app/api/v2/google/callback',
                                     'ORA_GOOGLE_TOKEN_KEY': 'not-a-fernet-key'}):
            detail = google.setup_detail()
            self.assertFalse(detail['ready'])
            self.assertEqual(detail['problems'], {'ORA_GOOGLE_TOKEN_KEY': 'invalid'})
            status = self.client.get('/api/v2/google/status', headers=self.auth).text
            for secret in ('cid-should-not-leak', 'csecret-should-not-leak', 'not-a-fernet-key'):
                self.assertNotIn(secret, status)
        with patch.dict(os.environ, {'GOOGLE_REDIRECT_URI': 'http://backend.test/api/v2/google/callback',
                                     'ORA_GOOGLE_TOKEN_KEY': Fernet.generate_key().decode()}):
            self.assertEqual(google.redirect_problem(), 'invalid')

    def test_redirect_uri_and_credentials_are_trimmed(self):
        with patch.dict(os.environ, {'GOOGLE_CLIENT_ID': ' client ', 'GOOGLE_CLIENT_SECRET': ' secret\n',
                                     'GOOGLE_REDIRECT_URI': ' https://backend.test/api/v2/google/callback/ ',
                                     'ORA_GOOGLE_TOKEN_KEY': Fernet.generate_key().decode() + '\n'}):
            self.assertTrue(google.configured())
            self.assertEqual(google.redirect_uri(), 'https://backend.test/api/v2/google/callback')
            self.assertEqual(google.client_id(), 'client')
            self.assertEqual(google.client_secret(), 'secret')
            started = self.client.get(self.client.post('/api/v2/google/connect', headers=self.auth).json()['url'])
            query = parse_qs(urlparse(started.headers['location']).query)
            self.assertEqual(query['client_id'], ['client'])
            self.assertEqual(query['redirect_uri'], ['https://backend.test/api/v2/google/callback'])
        # A working configuration still reports ready once the moved key is back.
        self.assertTrue(google.configured())

    def test_check_probe_reports_google_reachability(self):
        _, state, _ = self.begin()
        token = {'refresh_token': 'private-refresh', 'access_token': 'private-access', 'scope': ' '.join(google.SCOPES)}
        with patch.object(google, 'token_post', return_value=token), patch.object(google.requests, 'get', return_value=Mock(ok=True, json=lambda: {'email': 'owner@example.com'})):
            self.client.get('/api/v2/google/callback', params={'state': state, 'code': 'code'})
        with patch.object(google, 'access_token', return_value='fresh'), \
                patch.object(google.requests, 'get', return_value=Mock(ok=True, json=lambda: {'email': 'owner@example.com'})):
            result = self.client.get('/api/v2/google/check', headers=self.auth)
            self.assertTrue(result.json()['ok'])
            self.assertEqual(result.json()['email'], 'owner@example.com')
        with patch.object(google, 'access_token', return_value='fresh'), \
                patch.object(google.requests, 'get', return_value=Mock(ok=False, status_code=401)):
            result = self.client.get('/api/v2/google/check', headers=self.auth)
            self.assertFalse(result.json()['ok'])
            self.assertIn('Reconnect', result.json()['message'])
        self.assertEqual(self.client.get('/api/v2/google/check', headers={'Authorization': 'phone'}).status_code, 403)

    def test_check_reports_disabled_cloud_apis(self):
        _, state, _ = self.begin()
        token = {'refresh_token': 'private-refresh', 'access_token': 'private-access', 'scope': ' '.join(google.SCOPES)}
        with patch.object(google, 'token_post', return_value=token), patch.object(google.requests, 'get', return_value=Mock(ok=True, json=lambda: {'email': 'owner@example.com'})):
            self.client.get('/api/v2/google/callback', params={'state': state, 'code': 'code'})

        def fake_get(url, **_):
            if 'sheets' in url:
                return Mock(status_code=403, ok=False,
                            json=lambda: {'error': {'errors': [{'reason': 'accessNotConfigured'}]}})
            return Mock(status_code=200, ok=True, json=lambda: {'email': 'owner@example.com'})

        with patch.object(google, 'access_token', return_value='fresh'), \
                patch.object(google.requests, 'get', side_effect=fake_get):
            result = self.client.get('/api/v2/google/check', headers=self.auth).json()
        self.assertFalse(result['ok'])
        self.assertIn('Sheets API', result['message'])
        self.assertEqual({item['api']: item['enabled'] for item in result['apis']},
                         {'Calendar API': True, 'Drive API': True, 'Docs API': True, 'Sheets API': False})


if __name__ == '__main__':
    unittest.main()
