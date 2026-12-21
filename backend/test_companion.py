import time
import unittest
from unittest.mock import patch
import test_mini as fixtures
from mini.companion import alert, daily_check, dispatch, weather_check
import next_api as api


class CompanionTests(unittest.TestCase):
    setUp = fixtures.MiniTests.setUp
    tearDown = fixtures.MiniTests.tearDown
    op = fixtures.MiniTests.op
    state = fixtures.MiniTests.state
    phone = fixtures.MiniTests.phone

    def test_weather_consent_and_disable(self):
        phone, _, _ = self.phone()
        p = dict(enabled=True, latitude=-1.29, longitude=36.82, source='location', label='Area', rain=60, heat=32, wind=40)
        self.assertEqual(self.op('companion.weather', p, phone).status_code, 403)
        p['source'] = 'city'
        self.assertEqual(self.op('companion.weather', p, phone).status_code, 200)
        d = api.db().read()['devices'][0]['id']
        fake = dict(date='2026-09-06', temperature_2m_min=15, temperature_2m_max=34,
                    precipitation_probability_max=80, wind_speed_10m_max=20, uv_index_max=9,
                    fetched_at=time.time())
        with patch('mini.companion.forecast', return_value=fake) as f, patch('mini.companion.quiet', return_value=False):
            weather_check(api.db(), d)
            weather_check(api.db(), d)
            self.assertEqual(f.call_count, 1)
        self.assertEqual(len(self.state(phone)['alerts']), 1)
        self.op('companion.weather', {'enabled': False}, phone)
        self.assertNotIn('weather', api.db().read()['devices'][0])

    def test_alert_dedup_and_inbox_dispatch(self):
        phone, d, _ = self.phone()

        def add(s):
            alert(s, d, 'same', 'Title', 'Body', 'alerts')
            alert(s, d, 'same', 'Other title', 'Other body', 'alerts')

        api.db().mutate(add)
        self.assertEqual(dispatch(api.db()), 0)
        rows = api.db().read()['alerts']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['delivery'], 'inbox')
        self.assertEqual(dispatch(api.db()), 0)

    def test_dispatch_expires_old_alerts_and_strips_legacy_fields(self):
        phone, d, _ = self.phone()
        api.db().mutate(lambda s: alert(s, d, 'old', 'Title', 'Body', 'alerts'))

        def legacy(s):
            s['alerts'][0].update(delivery='pending', expires=0, transport='telegram',
                                  telegram_chat_id=987654, whatsapp_done=True,
                                  wa_mirror=True, lease='lease-secret')

        api.db().mutate(legacy)
        self.assertEqual(dispatch(api.db()), 1)
        row = api.db().read()['alerts'][0]
        self.assertEqual(row['delivery'], 'expired')
        for field in ('transport', 'telegram_chat_id', 'whatsapp_done', 'wa_mirror', 'lease'):
            self.assertNotIn(field, row)
        self.assertNotIn('987654', str(self.state(phone)))
        self.assertNotIn('lease-secret', str(self.state(phone)))

    def test_expired_alerts_are_not_delivered(self):
        phone, d, _ = self.phone()

        def queue(s):
            alert(s, d, 'expired', 'Title', 'Body', 'alerts')
            s['alerts'][-1].update(expires=0, delivery='retry')

        api.db().mutate(queue)
        dispatch(api.db())
        self.assertEqual(api.db().read()['alerts'][0]['delivery'], 'expired')

    def test_messaging_operations_are_removed(self):
        phone, _, _ = self.phone()
        self.assertEqual(self.op('companion.telegram', {'enabled': True}, phone).status_code, 422)
        self.assertEqual(self.op('companion.telegram.test', {}, phone).status_code, 422)
        self.assertEqual(self.op('companion.push', {'token': 'ExpoPushToken[abcdefghijk123]'}, phone).status_code, 422)

    def test_alert_read_and_clear_scope(self):
        phone, d, _ = self.phone()
        api.db().mutate(lambda s: alert(s, d, 'one', 'Title', 'Body', 'alerts'))
        alert_id = api.db().read()['alerts'][0]['id']
        self.assertEqual(self.op('companion.alert.read', {'id': alert_id}).status_code, 403)
        self.assertEqual(self.op('companion.alert.read', {'id': alert_id}, phone).status_code, 200)
        self.assertTrue(self.state(phone)['alerts'][0]['read'])
        self.op('companion.alert.clear', {}, phone)
        self.assertEqual(self.state(phone)['alerts'], [])

    def test_daily_check_queues_once_per_day_and_respects_quiet(self):
        api.db().mutate(lambda s: s['settings'].update(quiet_start=0, quiet_end=0, briefing_hour=0))
        daily_check(api.db())
        daily_check(api.db())
        rows = api.db().read()['alerts']
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['key'].startswith('daily-briefing:'))
        self.assertEqual(rows[0]['device_id'], 'owner')
        self.assertEqual(rows[0]['delivery'], 'inbox')
        api.db().mutate(lambda s: s.update(alerts=[]))
        with patch('mini.companion.quiet', return_value=True):
            daily_check(api.db())
        self.assertEqual(api.db().read()['alerts'], [])

    def test_recurring_and_edit_conflict(self):
        task = self.op('task.create', {'title': 'Daily', 'due_at': '2026-01-01T09:00:00+00:00', 'repeat': 'daily'}).json()
        self.op('task.complete', {'id': task['id'], 'version': 1})
        t = self.state()['tasks'][0]
        self.assertFalse(t['done'])
        self.assertEqual(t['version'], 2)
        self.assertEqual(self.op('task.update', {'id': t['id'], 'version': 1, 'title': 'Changed'}).status_code, 409)

    def test_cron_requires_separate_secret(self):
        self.assertEqual(self.client.post('/api/companion/tick', headers=self.owner).status_code, 401)
