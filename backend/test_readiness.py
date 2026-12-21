"""Regression coverage for deployment probes and companion readiness."""
import asyncio
import os
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

import test_mini
import next_api as api
from mini.intelligence import suggestions


class ReadinessTests(unittest.TestCase):
    setUp = test_mini.MiniTests.setUp
    tearDown = test_mini.MiniTests.tearDown
    phone = test_mini.MiniTests.phone
    op = test_mini.MiniTests.op
    state = test_mini.MiniTests.state

    def test_get_and_head_probes(self):
        for path in ('/', '/api/health'):
            self.assertEqual(self.client.get(path).status_code, 200)
            response = self.client.head(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b'')

    def test_health_checks_storage_and_hides_connection_details(self):
        with patch.object(api.store, 'connect', side_effect=RuntimeError('private-db-password')):
            response = self.client.get('/api/health')
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('private-db-password', response.text)

    def test_readiness_requires_auth_and_distinguishes_configuration_from_delivery(self):
        self.assertEqual(self.client.get('/api/v2/readiness').status_code, 401)
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'private-ai-key', 'ORA_CRON_TOKEN': 'x' * 32}):
            response = self.client.get('/api/v2/readiness', headers=self.owner)
        self.assertTrue(response.json()['ai_configured'])
        self.assertTrue(response.json()['scheduler_configured'])
        self.assertIsNone(response.json()['scheduler_last_completed_at'])
        self.assertNotIn('private-ai-key', response.text)
        self.assertNotIn('x' * 32, response.text)

    def tick(self):
        with patch.dict(os.environ, {'ORA_CRON_TOKEN': 'x' * 32}):
            return self.client.post('/api/companion/tick', headers={'Authorization': 'Bearer ' + 'x' * 32})

    def test_scheduler_completion_is_only_written_after_dispatch(self):
        with patch.object(api, 'dispatch', return_value=0), patch('mini.routines.tick_routines'):
            response = self.tick()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ok'])
        self.assertTrue(api.store.read()['scheduler_completed_at'])
        self.assertEqual(api.store.read()['cron_lease'], 0)
        api.store.mutate(lambda state: state.pop('scheduler_completed_at'))
        with patch.object(api, 'dispatch', side_effect=RuntimeError('private-db-password')), patch('mini.routines.tick_routines'):
            response = self.tick()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['failed_stages'], ['dispatch'])
        self.assertEqual(response.json()['error_types'], {'dispatch': 'RuntimeError'})
        self.assertNotIn('private-db-password', response.text)
        self.assertIsNone(api.store.read().get('scheduler_completed_at'))
        self.assertEqual(api.store.read()['cron_lease'], 0)

    def test_routine_failure_does_not_block_telegram_delivery(self):
        with patch('mini.routines.tick_routines', side_effect=RuntimeError('private-routine-detail')), \
                patch.object(api, 'telegram_check') as briefing, patch.object(api, 'dispatch', return_value=2) as send:
            response = self.tick()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['failed_stages'], ['routines'])
        self.assertEqual(response.json()['processed'], 2)
        briefing.assert_called_once()
        send.assert_called_once()
        self.assertNotIn('private-routine-detail', response.text)
        self.assertIsNone(api.store.read().get('scheduler_completed_at'))
        self.assertEqual(api.store.read()['scheduler_error']['stages'], ['routines'])

    def test_briefing_failure_does_not_block_queued_alert_dispatch(self):
        with patch('mini.routines.tick_routines'), patch.object(api, 'telegram_check', side_effect=ValueError('private-chat-id')), \
                patch.object(api, 'dispatch', return_value=1) as send:
            response = self.tick()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['failed_stages'], ['telegram_briefing'])
        self.assertEqual(response.json()['processed'], 1)
        send.assert_called_once()
        self.assertNotIn('private-chat-id', response.text)

    def test_weather_failure_does_not_block_other_stages(self):
        self.phone()
        with patch.object(api, 'weather_check', side_effect=RuntimeError('private-weather-detail')), \
                patch('mini.routines.tick_routines') as routines, patch.object(api, 'telegram_check') as briefing, \
                patch.object(api, 'dispatch', return_value=0) as send:
            response = self.tick()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['weather_failures'], 1)
        self.assertEqual(response.json()['failed_stages'], ['weather'])
        routines.assert_called_once()
        briefing.assert_called_once()
        send.assert_called_once()
        self.assertNotIn('private-weather-detail', response.text)

    def test_successful_tick_clears_previous_scheduler_error(self):
        api.store.mutate(lambda s: s.update(scheduler_error={'at': 'old', 'stages': ['routines'], 'error_types': {'routines': 'RuntimeError'}}))
        with patch('mini.routines.tick_routines'), patch.object(api, 'dispatch', return_value=0):
            response = self.tick()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('scheduler_error', api.store.read())
        self.assertIsNone(self.client.get('/api/v2/readiness', headers=self.owner).json()['scheduler_last_error'])

    def test_lease_release_failure_is_reported_without_masking_stage_failure(self):
        original_mutate = api.store.mutate
        def mutate(fn, request_id=None):
            state = api.store.read()
            if state.get('cron_lease_owner') and fn(state) is None and state.get('cron_lease') == 0:
                raise RuntimeError('private-release-detail')
            return original_mutate(fn, request_id)
        with patch('mini.routines.tick_routines', side_effect=ValueError('private-routine-detail')), \
                patch.object(api, 'dispatch', return_value=0), patch.object(api.store, 'mutate', side_effect=mutate):
            response = self.tick()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['failed_stages'], ['routines', 'lease_release'])
        self.assertNotIn('private-release-detail', response.text)
        self.assertNotIn('private-routine-detail', response.text)

    def test_stale_tick_cannot_release_a_newer_lease(self):
        api.store.mutate(lambda s: s.update(cron_lease=9999999999, cron_lease_owner='newer-owner'))
        with patch.dict(os.environ, {'ORA_CRON_TOKEN': 'x' * 32}):
            response = self.client.post('/api/companion/tick', headers={'Authorization': 'Bearer ' + 'x' * 32})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['busy'])
        self.assertEqual(api.store.read()['cron_lease_owner'], 'newer-owner')

    def test_non_ascii_authorization_is_rejected_without_server_error(self):
        with patch.dict(os.environ, {'ORA_CRON_TOKEN': 'x' * 32}):
            response = self.client.post('/api/companion/tick', headers={'Authorization': ('Bearer ' + 'é' * 32).encode('latin-1')})
        self.assertEqual(response.status_code, 401)

    def test_phone_events_only_include_this_device(self):
        phone, device, _ = self.phone()
        other, other_device, _ = self.phone()
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        api.store.mutate(lambda state: state['events'].extend([
            {'id': 'one', 'device_id': device, 'expires_at': expires},
            {'id': 'two', 'device_id': other_device, 'expires_at': expires},
        ]))
        self.assertEqual([e['id'] for e in self.state(phone)['events']], ['one'])
        self.assertEqual([e['id'] for e in self.state(other)['events']], ['two'])
        self.assertEqual(len(self.state()['events']), 2)

    def test_empty_event_timestamp_is_validation_error(self):
        phone, _, _ = self.phone()
        response = self.client.post('/api/v2/events', headers=phone, json={
            'request_id': uuid4().hex, 'kind': 'notifications', 'text': 'hello', 'observed_at': '',
        })
        self.assertEqual(response.status_code, 422)

    def test_high_priority_wins_when_due_times_match(self):
        state = {'tasks': [
            {'title': 'Low', 'done': False, 'priority': 3, 'due_at': None},
            {'title': 'High', 'done': False, 'priority': 1, 'due_at': None},
        ]}
        self.assertEqual(suggestions(state)[0]['detail'], 'High')


class StoreStartupTests(unittest.TestCase):
    """A database provider outage must degrade to 503s, not crash-loop startup.

    Regression for the Neon quota incident: ``Store()`` raising in lifespan
    exited the process and Render restarted it every few seconds, each time
    dumping the full multi-host psycopg error. The app now stays up, logs a
    sanitized reason, and retries until the provider accepts connections.
    """

    def setUp(self):
        self._saved_store = api.store
        api.store = None

    def tearDown(self):
        api.store = self._saved_store

    def test_unavailable_reason_classifies_quota_without_leaking_error_text(self):
        exc = RuntimeError(
            'ERROR: Your account or project has exceeded the quota. '
            'Upgrade your plan. password=supersecretvalue host=ep-example.invalid')
        reason = api._store_unavailable_reason(exc)
        self.assertIn('quota', reason)
        self.assertNotIn('supersecretvalue', reason)
        self.assertNotIn('ep-example.invalid', reason)

    def test_connect_store_retries_after_quota_error_then_connects(self):
        fake_store = Mock()
        quota_error = RuntimeError(
            'Your account or project has exceeded the quota. password=supersecretvalue')
        with patch.dict(os.environ, {'RENDER_EXTERNAL_URL': '', 'TELEGRAM_BOT_TOKEN': ''}), \
                patch.object(api, 'Store', side_effect=[quota_error, fake_store]) as store_factory, \
                patch('asyncio.sleep', new=AsyncMock()), \
                self.assertLogs('next_api', level='WARNING') as logs:
            asyncio.run(api._connect_store())
        self.assertIs(api.store, fake_store)
        self.assertEqual(store_factory.call_count, 2)
        joined = '\n'.join(logs.output)
        self.assertIn('quota', joined)
        self.assertNotIn('supersecretvalue', joined)

    def test_connect_store_does_not_retry_configuration_errors(self):
        config_error = RuntimeError('DATABASE_URL is required: Render Free cannot preserve SQLite')
        with patch.dict(os.environ, {'RENDER_EXTERNAL_URL': '', 'TELEGRAM_BOT_TOKEN': ''}), \
                patch.object(api, 'Store', side_effect=config_error) as store_factory, \
                patch('asyncio.sleep', new=AsyncMock()), \
                self.assertLogs('next_api', level='ERROR'):
            asyncio.run(api._connect_store())
        self.assertIsNone(api.store)
        store_factory.assert_called_once()

    def test_lifespan_stays_up_when_store_cannot_connect(self):
        config_error = RuntimeError('DATABASE_URL is required: Render Free cannot preserve SQLite')
        store_factory = Mock(side_effect=config_error)
        with patch.object(api, 'Store', store_factory), \
                patch.object(api.wa_bridge, 'supervise', new=AsyncMock(return_value=None)):
            with TestClient(api.app) as client:
                # Startup completed (no crash-loop) even though the store is down.
                self.assertEqual(client.get('/').status_code, 200)
                self.assertEqual(client.get('/api/health').status_code, 503)
                deadline = time.monotonic() + 5
                while not store_factory.called and time.monotonic() < deadline:
                    time.sleep(0.01)
        store_factory.assert_called_once()
        self.assertIsNone(api.store)
