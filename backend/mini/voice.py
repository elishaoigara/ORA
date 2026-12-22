"""Bounded Groq speech synthesis for ORA voice replies."""
import os
import subprocess
import tempfile
from pathlib import Path

import requests
from fastapi import HTTPException

MAX_AUDIO = 8 * 1024 * 1024
MAX_INPUT = 200
# JARVIS-inspired ORA voice: Groq's deep, expressive male "daniel" persona,
# spoken calmly and politely (Orpheus vocal direction). Override both with
# GROQ_TTS_VOICE / GROQ_TTS_STYLE on Render; an empty style disables it.
DEFAULT_VOICE = 'daniel'
DEFAULT_STYLE = '[calm and polite]'


def styled_input(text, model=None, style=None):
    spoken = str(text or '').strip()
    model_id = (model or os.getenv('GROQ_TTS_MODEL', 'canopylabs/orpheus-v1-english')).lower()
    direction = (os.getenv('GROQ_TTS_STYLE', DEFAULT_STYLE) if style is None else style) or ''
    direction = direction.strip()
    if direction and not direction.startswith('['):
        direction = f'[{direction}]'
    if direction and 'arabic' not in model_id and not spoken.startswith('['):
        spoken = f'{direction} {spoken}'
    return spoken[:MAX_INPUT]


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
        model = os.getenv('GROQ_TTS_MODEL', 'canopylabs/orpheus-v1-english')
        with requests.post('https://api.groq.com/openai/v1/audio/speech',
            headers={'Authorization': 'Bearer ' + os.environ['GROQ_API_KEY']},
            json={'model': model,
                  'voice': os.getenv('GROQ_TTS_VOICE') or DEFAULT_VOICE,
                  'input': styled_input(text, model),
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
