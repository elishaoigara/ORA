"""Provider contract regression tests; no real credentials or external calls."""
import json
import os
import unittest
from unittest.mock import Mock, patch

from mini.intelligence import respond


def state():
    return dict(tasks=[], documents=[], events=[], memories=[], messages=[],
                settings={'timezone': 'Africa/Nairobi'})


class DeepSeekTests(unittest.TestCase):
    def test_chat_uses_deepseek_not_groq_credentials(self):
        response = Mock(ok=True)
        response.json.return_value = {'choices': [{'message': {'content': 'Hello'}}]}
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'deepseek-test', 'GROQ_API_KEY': 'groq-test'}, clear=True), patch('mini.tools.catalog', return_value=[]), patch('mini.intelligence.requests.post', return_value=response) as call:
            self.assertEqual(respond(state(), 'Hi'), ('Hello', []))
        self.assertEqual(call.call_args.args[0], 'https://api.deepseek.com/chat/completions')
        self.assertEqual(call.call_args.kwargs['headers']['Authorization'], 'Bearer deepseek-test')
        payload = call.call_args.kwargs['json']
        self.assertEqual(payload['model'], 'deepseek-flash')
        self.assertEqual(payload['thinking'], {'type': 'disabled'})
        self.assertIn('tools', payload)

    def test_missing_keys_do_not_enable_chat(self):
        # Documented selection order: an explicit ORA_AI_PROVIDER wins, otherwise
        # DeepSeek is used when its key exists and Groq is the fallback. With no
        # key at all, chat must refuse instead of calling a provider.
        from mini.intelligence import ai_provider
        with patch.dict(os.environ, {'GROQ_API_KEY': 'groq-test'}, clear=True):
            self.assertEqual(ai_provider()['name'], 'groq')
        with patch.dict(os.environ, {}, clear=True), patch('mini.tools.catalog', return_value=[]), patch('mini.intelligence.requests.post') as call:
            with self.assertRaisesRegex(RuntimeError, 'AI is not configured'):
                respond(state(), 'Hi')
            call.assert_not_called()

    def test_model_override_and_failure_do_not_retry(self):
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'test', 'DEEPSEEK_MODEL': 'deepseek-v4-pro'}, clear=True), patch('mini.tools.catalog', return_value=[]), patch('mini.intelligence.requests.post', return_value=Mock(ok=False)) as call:
            with self.assertRaisesRegex(RuntimeError, 'unavailable'):
                respond(state(), 'Hi')
            call.assert_called_once()
            self.assertEqual(call.call_args.kwargs['json']['model'], 'deepseek-v4-pro')


def arena_response(payload_message):
    response = Mock(ok=True, status_code=200)
    response.json.return_value = {'choices': [{'message': payload_message}]}
    return response


class ArenaTests(unittest.TestCase):
    ARENA_ENV = {'ORA_AI_PROVIDER': 'arena', 'ARENA_API_KEY': 'sk-arena-test',
                 'ARENA_MODEL': 'arena-model-1', 'ARENA_BASE_URL': 'https://api.arena.ai/v1'}

    def test_provider_uses_arena_env_and_normalizes_base_url(self):
        from mini.intelligence import ai_provider
        with patch.dict(os.environ, self.ARENA_ENV, clear=True):
            provider = ai_provider()
        self.assertEqual(provider, {'name': 'arena', 'key': 'sk-arena-test',
                                    'model': 'arena-model-1',
                                    'url': 'https://api.arena.ai/v1/chat/completions'})
        with patch.dict(os.environ, {**self.ARENA_ENV, 'ARENA_BASE_URL': 'https://gateway.example/v1/'}, clear=True):
            self.assertEqual(ai_provider()['url'], 'https://gateway.example/v1/chat/completions')
        with patch.dict(os.environ, {**self.ARENA_ENV, 'ARENA_BASE_URL': 'https://gateway.example/v1/chat/completions'}, clear=True):
            self.assertEqual(ai_provider()['url'], 'https://gateway.example/v1/chat/completions')

    def test_arena_chat_request_shape(self):
        with patch.dict(os.environ, self.ARENA_ENV, clear=True), patch('mini.tools.catalog', return_value=[]), patch('mini.intelligence.requests.post', return_value=arena_response({'content': 'Hello'})) as call:
            self.assertEqual(respond(state(), 'Hi'), ('Hello', []))
        self.assertEqual(call.call_args.args[0], 'https://api.arena.ai/v1/chat/completions')
        self.assertEqual(call.call_args.kwargs['headers']['Authorization'], 'Bearer sk-arena-test')
        payload = call.call_args.kwargs['json']
        self.assertEqual(payload['model'], 'arena-model-1')
        self.assertNotIn('thinking', payload)
        self.assertIn('tools', payload)

    def test_arena_standard_tool_call_executes(self):
        tool_message = {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'call_1', 'type': 'function', 'function': {'name': 'use_tool',
             'arguments': json.dumps({'name': 'calculator', 'arguments': json.dumps({'expression': '2+2'})})}}]}
        seen = []

        def execute(name, args, segment):
            seen.append((name, args, segment))
            return {'result': 4}

        with patch.dict(os.environ, self.ARENA_ENV, clear=True), patch('mini.tools.catalog', return_value=[]), patch('mini.intelligence.requests.post', side_effect=[arena_response(tool_message), arena_response({'content': 'The answer is 4.'})]):
            reply, proposals = respond(state(), 'What is 2+2?', execute=execute)
        self.assertEqual(reply, 'The answer is 4.')
        self.assertEqual(proposals, [])
        self.assertEqual(seen, [('calculator', {'expression': '2+2'}, '0-0')])

    def test_missing_arena_key_or_model_refuses_without_calling(self):
        with patch.dict(os.environ, {'ORA_AI_PROVIDER': 'arena'}, clear=True), patch('mini.tools.catalog', return_value=[]), patch('mini.intelligence.requests.post') as call:
            with self.assertRaisesRegex(RuntimeError, 'ARENA_API_KEY'):
                respond(state(), 'Hi')
            call.assert_not_called()
        with patch.dict(os.environ, {'ORA_AI_PROVIDER': 'arena', 'ARENA_API_KEY': 'sk-arena-test'}, clear=True), patch('mini.tools.catalog', return_value=[]), patch('mini.intelligence.requests.post') as call:
            with self.assertRaisesRegex(RuntimeError, 'ARENA_MODEL'):
                respond(state(), 'Hi')
            call.assert_not_called()


class DsmlFallbackTests(unittest.TestCase):
    DSML = ('<｜DSML｜function_calls><｜DSML｜invoke name="use_tool">'
            '<｜DSML｜parameter name="name" string="true">calculator</｜DSML｜parameter>'
            '<｜DSML｜parameter name="arguments" string="true">{"expression": "2+2"}</｜DSML｜parameter>'
            '</｜DSML｜invoke></｜DSML｜function_calls>')

    def test_dsml_call_is_executed_and_never_leaked(self):
        seen = []

        def execute(name, args, segment):
            seen.append((name, args, segment))
            return {'result': 4}

        env = {'DEEPSEEK_API_KEY': 'test'}
        with patch.dict(os.environ, env, clear=True), patch('mini.tools.catalog', return_value=[]), patch('mini.intelligence.requests.post', side_effect=[arena_response({'content': self.DSML}), arena_response({'content': 'The answer is 4.'})]):
            reply, _ = respond(state(), 'What is 2+2?', execute=execute)
        self.assertEqual(reply, 'The answer is 4.')
        self.assertNotIn('DSML', reply)
        self.assertEqual(seen, [('calculator', {'expression': '2+2'}, '0-0')])

    def test_unparseable_dsml_markup_is_not_shown_to_user(self):
        malformed = '<｜DSML｜invoke name="use_tool"><｜DSML｜parameter name="name"'
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'test'}, clear=True), patch('mini.tools.catalog', return_value=[]), patch('mini.intelligence.requests.post', return_value=arena_response({'content': malformed})):
            reply, _ = respond(state(), 'Hi')
        self.assertNotIn('DSML', reply)
