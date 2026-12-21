"""Phase 1 removed Telegram and WhatsApp from the active backend.

This module stays in the CI gate's module list as a regression guard: the
removed integration endpoints must remain gone (404), not silently return.
"""
import unittest
import test_mini as fixtures


class RemovedIntegrationsTests(unittest.TestCase):
    setUp = fixtures.MiniTests.setUp
    tearDown = fixtures.MiniTests.tearDown

    def test_telegram_endpoints_are_gone(self):
        self.assertEqual(self.client.get('/api/v2/telegram/status', headers=self.owner).status_code, 404)
        self.assertEqual(self.client.post('/api/v2/telegram/webhook', json={}).status_code, 404)

    def test_whatsapp_endpoints_are_gone(self):
        self.assertEqual(self.client.get('/api/v2/whatsapp/status', headers=self.owner).status_code, 404)
        self.assertEqual(self.client.post('/api/whatsapp/incoming', json={}).status_code, 404)
        self.assertEqual(self.client.get('/api/whatsapp/pairing').status_code, 404)
        self.assertEqual(self.client.get('/api/whatsapp/session').status_code, 404)
