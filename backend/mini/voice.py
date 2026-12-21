"""Bounded Groq speech synthesis for ORA voice replies."""
import os
import subprocess
import tempfile
from pathlib import Path

import requests
from fastapi import HTTPException

MAX_AUDIO = 8 * 1024 * 1024


def bounded_audio(response, limit=MAX_AUDIO):
    response.raise_for_status()
    data = bytearray()
    for chunk in response.iter_content(65536):
        data.extend(chunk)
        if len(data) > limit:
            raise ValueError('Audio too large')
    if not data:
        raise ValueError('Empty audio')
    return bytes(data)


def speech(text):
    if not os.getenv('GROQ_API_KEY'):
        raise HTTPException(503, 'Spoken replies need GROQ_API_KEY on Render.')
    try:
        import imageio_ffmpeg
        with requests.post('https://api.groq.com/openai/v1/audio/speech',
            headers={'Authorization': 'Bearer ' + os.environ['GROQ_API_KEY']},
            json={'model': os.getenv('GROQ_TTS_MODEL', 'canopylabs/orpheus-v1-english'),
                  'voice': os.getenv('GROQ_TTS_VOICE', 'troy'), 'input': text[:200],
                  'response_format': 'wav'}, stream=True, timeout=(5, 45)) as response:
            wav = bounded_audio(response)
        with tempfile.TemporaryDirectory(prefix='ora-voice-') as directory:
            source, target = Path(directory)/'speech.wav', Path(directory)/'speech.ogg'
            source.write_bytes(wav)
            subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-nostdin', '-v', 'error',
                '-i', str(source), '-t', '90', '-c:a', 'libopus', '-b:a', '32k', str(target)],
                check=True, capture_output=True, timeout=20)
            return target.read_bytes()
    except (requests.RequestException, ValueError, OSError, ImportError, subprocess.SubprocessError):
        raise HTTPException(503, 'Spoken replies are unavailable. Check Groq TTS model access; text replies still work.') from None
