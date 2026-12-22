import os
import unittest
from unittest.mock import patch, Mock
from fastapi import HTTPException
import requests
import test_mini as fixtures
import next_api as api
from mini.voice import bounded_audio, speech, styled_input
from mini.calls import call_owner, configured

class VoiceCallsTests(unittest.TestCase):
    setUp=fixtures.MiniTests.setUp
    tearDown=fixtures.MiniTests.tearDown

    def env(self):
        return patch.dict(os.environ, {'TWILIO_ACCOUNT_SID':'AC'+'a'*32, 'TWILIO_AUTH_TOKEN':'test-secret',
            'TWILIO_FROM_NUMBER':'+15550000001','ORA_CALL_PHONE_NUMBER':'+15550000002'})

    def setup_calls(self):
        api.store.mutate(lambda s:s['settings'].update(quiet_start=0,quiet_end=0))

    def test_call_single_recipient_xml_escape_and_no_duplicate(self):
        self.setup_calls()
        response=Mock(ok=True);response.json.return_value={'sid':'CA123'}
        with self.env(),patch('mini.calls.requests.post',return_value=response) as send:
            self.assertTrue(configured())
            self.assertEqual(call_owner(api.store,'once','Check A < B & C'),'accepted')
            self.assertEqual(call_owner(api.store,'once','Again'),'accepted')
            with self.assertRaises(HTTPException) as error:call_owner(api.store,'twice','Again')
            self.assertEqual(error.exception.status_code,429)
            send.assert_called_once();data=send.call_args.kwargs['data']
            self.assertEqual(data['To'],'+15550000002');self.assertIn('&lt; B &amp; C',data['Twiml'])
            self.assertEqual(data['Record'],'false');self.assertEqual(data['TimeLimit'],'90')
        self.assertNotIn('+1555',str(api.store.read()))

    def test_uncertain_call_is_not_redialed_and_quiet_hours_apply(self):
        self.setup_calls()
        with self.env(),patch('mini.calls.requests.post',side_effect=requests.Timeout('secret')) as send:
            self.assertEqual(call_owner(api.store,'once','Hi'),'unknown')
            self.assertEqual(call_owner(api.store,'once','Hi'),'unknown');send.assert_called_once()
        api.store.mutate(lambda s:s.pop('owner_call'))
        with self.env(),patch('mini.companion.quiet',return_value=True),patch('mini.calls.requests.post') as send:
            with self.assertRaises(HTTPException):call_owner(api.store,'quiet','Hi')
            send.assert_not_called()
        self.assertNotIn('owner_call',api.store.read())

    def test_scheduled_calls_require_optin(self):
        self.setup_calls()
        with self.env(),patch('mini.calls.requests.post') as send:
            with self.assertRaises(HTTPException):call_owner(api.store,'daily','Hi',scheduled=True)
            send.assert_not_called()

    def test_bounded_audio_rejects_oversized_streams(self):
        response=Mock();response.iter_content.return_value=[b'x'*10,b'y'*10]
        with self.assertRaises(ValueError):bounded_audio(response,15)

    def test_styled_input_jarvis_direction_rules(self):
        self.assertEqual(styled_input('Hello sir.'),'[calm and polite] Hello sir.')
        self.assertEqual(styled_input('[whisper] Hello.'),'[whisper] Hello.')
        self.assertEqual(styled_input('Hello.',style=''),'Hello.')
        self.assertEqual(styled_input('Hello.',style='calm'),'[calm] Hello.')
        self.assertEqual(styled_input('Hello.',model='canopylabs/orpheus-arabic-saudi'),'Hello.')
        long_styled=styled_input('x'*250)
        self.assertEqual(len(long_styled),200);self.assertTrue(long_styled.startswith('[calm and polite]'))

    def test_real_wav_to_opus_conversion_with_mock_groq(self):
        import io,wave
        data=io.BytesIO()
        with wave.open(data,'wb') as wav:
            wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(24000);wav.writeframes(b'\0\0'*2400)
        response=Mock();response.iter_content.return_value=[data.getvalue()]
        response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        with patch.dict(os.environ,{'GROQ_API_KEY':'fake','GROQ_TTS_VOICE':'daniel','GROQ_TTS_STYLE':'[calm and polite]'}),patch('mini.voice.requests.post',return_value=response) as call:
            result=speech('Hello')
            self.assertTrue(result.startswith(b'OggS'))
            payload=call.call_args.kwargs['json']
            self.assertEqual(payload['response_format'],'wav')
            self.assertEqual(payload['voice'],'daniel')
            self.assertEqual(payload['input'],'[calm and polite] Hello')

    def test_speech_endpoint_requires_auth_and_returns_audio(self):
        self.assertEqual(self.client.post('/api/v2/speech',json={'text':'Hello'}).status_code,401)
        with patch('next_api.synthesize_speech',return_value=b'fake-ogg') as synth:
            response=self.client.post('/api/v2/speech',headers=self.owner,json={'text':'  Hello Ora.  '})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.content,b'fake-ogg')
        self.assertIn('audio/ogg',response.headers['content-type'])
        synth.assert_called_once_with('Hello Ora.')

    def test_speech_endpoint_propagates_unavailable_without_leaking(self):
        with patch('next_api.synthesize_speech',side_effect=HTTPException(503,'Spoken replies need GROQ_API_KEY on Render.')):
            response=self.client.post('/api/v2/speech',headers=self.owner,json={'text':'Hello'})
        self.assertEqual(response.status_code,503)
        self.assertIn('GROQ_API_KEY',response.json()['detail'])
