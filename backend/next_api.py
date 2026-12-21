"""ORA Mini API: stateless Render compute, durable workspace, phone-first reminders."""
import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
load_dotenv()
from fastapi import FastAPI, Depends, Header, HTTPException, Request, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.middleware.gzip import GZipMiddleware
from mini.store import Store, now
from mini.intelligence import respond, suggestions, ai_provider
from mini.tools import Runtime, catalog, visible, BY_NAME, public_run, allowed_repos
from mini.artifacts import metadata as file_metadata, render as render_file
from mini.companion import weather_check, dispatch, alert, telegram_check, delivery_status, enabled as telegram_alerts_enabled
from mini import wa_bridge
import re

store = None
bridge_task = None
chat_lock = threading.Lock()
rate_lock = threading.Lock()
rates = defaultdict(deque)
logger = logging.getLogger(__name__)

# Private key/value keys (stored outside the workspace snapshot).
WA_SESSION_KEY = 'whatsapp.session'
WA_SESSION_MAX_BYTES = 512 * 1024


def db():
    if store is None:
        raise HTTPException(503, 'Workspace is not ready. Check database configuration.')
    return store


STORE_RETRY_INITIAL_SECONDS = 5.0
STORE_RETRY_MAX_SECONDS = 60.0


def _store_unavailable_reason(exc):
    """Classify a store connection failure without echoing the raw driver error.

    psycopg errors can embed hostnames, IP addresses and other connection
    details that should not be copied into logs or responses (the same reason
    the companion tick logs only exception types).
    """
    text = str(exc).lower()
    if text.startswith('database_url is required'):
        return 'DATABASE_URL is not configured'
    if text.startswith('use sslmode='):
        return 'DATABASE_URL must use sslmode=require or stronger'
    if 'exceeded the quota' in text or 'exceeded quota' in text or 'quota' in text:
        return 'database provider quota exceeded (raise the plan/limit in the provider console)'
    if 'too many connections' in text or 'remaining connection slots' in text:
        return 'database connection limit reached'
    if 'password authentication failed' in text or 'no password supplied' in text or 'authentication failed' in text:
        return 'database authentication failed (check DATABASE_URL credentials)'
    if 'could not translate host name' in text or 'name or service not known' in text:
        return 'database host name does not resolve (check DATABASE_URL host)'
    if 'network is unreachable' in text or 'connection refused' in text or 'timed out' in text or 'timeout' in text:
        return 'database host unreachable'
    if 'ssl' in text or 'tls' in text:
        return 'database TLS negotiation failed (use sslmode=require)'
    return 'database connection failed'


def _is_store_config_error(exc):
    """True for misconfiguration that retrying cannot fix (fail fast, stay degraded)."""
    return isinstance(exc, RuntimeError) and (
        str(exc).startswith('DATABASE_URL is required')
        or str(exc).startswith('Use sslmode='))


async def _connect_store():
    """Connect the workspace store, retrying transient/provider outages.

    Previously ``Store()`` ran inline in lifespan, so a provider outage (for
    example Neon rejecting connections after the project quota was exceeded)
    killed the process during startup and Render crash-looped the instance,
    retrying from scratch every few seconds. Now lifespan yields immediately:
    workspace endpoints return 503 via ``db()`` and ``/api/health`` fails its
    probe while this task retries with backoff, and the app recovers on its
    own once the provider accepts connections again. Configuration errors are
    not retried — they need a fixed ``DATABASE_URL`` and a restart.
    """
    global store
    if store is not None:
        return
    delay = STORE_RETRY_INITIAL_SECONDS
    while store is None:
        try:
            # Store() does blocking network I/O; keep it off the event loop.
            candidate = await asyncio.to_thread(Store)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = _store_unavailable_reason(exc)
            if _is_store_config_error(exc):
                logger.error(
                    'Workspace store is misconfigured (%s); workspace endpoints '
                    'return 503 until DATABASE_URL is fixed and the service restarts.',
                    reason)
                return
            logger.warning(
                'Workspace store unavailable (%s: %s). Retrying in %.0fs; '
                'workspace endpoints return 503 meanwhile.',
                type(exc).__name__, reason, delay)
            await asyncio.sleep(delay)
            delay = min(STORE_RETRY_MAX_SECONDS, delay * 2)
            continue
        if store is None:
            store = candidate
            logger.info('Workspace store connected.')
            if os.getenv('RENDER_EXTERNAL_URL') and os.getenv('TELEGRAM_BOT_TOKEN'):
                from mini.telegram import automatic_setup
                threading.Thread(target=automatic_setup, args=(store,), daemon=True).start()
        else:
            # A store was installed meanwhile (tests assign ``api.store``).
            candidate.close()
        return


@asynccontextmanager
async def lifespan(app):
    global store, bridge_task
    # Do not block startup on the database: if the provider is down or over
    # quota, the process stays up (health 503, workspace endpoints 503) and
    # _connect_store keeps retrying instead of crash-looping on Render.
    store_task = None if store is not None else asyncio.create_task(_connect_store())
    # One service hosts the API and the WhatsApp bridge. A no-op unless the bridge
    # is configured, so deployments without WhatsApp are unaffected.
    bridge_task = asyncio.create_task(wa_bridge.supervise())
    try:
        yield
    finally:
        if store_task is not None:
            store_task.cancel()
            try:
                await store_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        bridge_task.cancel()
        try:
            await bridge_task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        await wa_bridge.stop()
        if store is not None:
            store.close()
            store = None


app = FastAPI(title='ORA Mini', version='2.0.0', lifespan=lifespan,
              docs_url=None if os.getenv('APP_ENV') == 'production' else '/docs')
app.add_middleware(CORSMiddleware, allow_origins=[s.strip() for s in os.getenv('CORS_ORIGINS', 'http://localhost:5173').split(',') if s.strip()],
                   allow_methods=['GET', 'HEAD', 'POST', 'DELETE'], allow_headers=['Authorization', 'Content-Type'])


class CompactGZipMiddleware(GZipMiddleware):
    """Compress JSON snapshots, but never spend a free instance's CPU on files.

    The workspace snapshot repeats the same task, memory and device keys on every
    sync. Compression cuts that traffic by roughly 80%, which matters far more on
    Render Free than the few milliseconds of CPU it costs. Downloads are already
    compressed formats, so they skip it.
    """

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http' and scope['path'].endswith('/download'):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


app.add_middleware(CompactGZipMiddleware, minimum_size=500, compresslevel=6)


def limited(key, limit=15):
    with rate_lock:
        stamp = time.monotonic()
        if len(rates) > 1000:
            for old in list(rates):
                if not rates[old] or rates[old][-1] < stamp - 60:
                    del rates[old]
        bucket = rates[key]
        while bucket and bucket[0] < stamp - 60:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(429, 'Too many requests. Please wait a minute.', headers={'Retry-After': '60'})
        bucket.append(stamp)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def identity(authorization: str = Header(default='')):
    token = authorization.removeprefix('Bearer ').strip()
    if not token:
        raise HTTPException(401, 'Connect to ORA first.')
    state = db().read()
    session = next((s for s in state['sessions'] if hmac.compare_digest(s['hash'], digest(token)) and s['expires_at'] > now()), None)
    if not session:
        raise HTTPException(401, 'Connection expired or revoked. Please reconnect.')
    if session.get('device_id'):
        device = next((d for d in state['devices'] if d['id'] == session['device_id'] and not d.get('revoked')), None)
        if not device:
            raise HTTPException(401, 'Device revoked.')
    return session


def owner(auth=Depends(identity)):
    if auth.get('device_id'):
        raise HTTPException(403, 'Use the web owner session for this action.')
    return auth


class Login(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class Pair(BaseModel):
    code: str = Field(min_length=8, max_length=40)
    label: str = Field(default='My Android', min_length=1, max_length=64)


class Operation(BaseModel):
    request_id: str = Field(min_length=16, max_length=100)
    kind: str = Field(max_length=40)
    payload: dict = Field(default_factory=dict)


class Chat(BaseModel):
    project_id: str = Field(default="", max_length=100)
    document_ids: list[str] = Field(default_factory=list, max_length=3)
    request_id: str = Field(min_length=16, max_length=100)
    text: str = Field(min_length=1, max_length=8000)


def new_session(state, device_id=None):
    token = secrets.token_urlsafe(40)
    state['sessions'] = [s for s in state['sessions'] if s['expires_at'] > now()][-49:]
    state['sessions'].append({'id': uuid.uuid4().hex, 'hash': digest(token), 'device_id': device_id,
                              'expires_at': (datetime.now(timezone.utc) + timedelta(days=90 if device_id else 7)).isoformat()})
    return token


@app.api_route('/', methods=['GET', 'HEAD'])
def root():
    return {'service': 'ORA', 'health': '/api/health'}


@app.api_route('/api/health', methods=['GET', 'HEAD'])
def health():
    """Cheap probe that still fails when the workspace is unreachable.

    The workspace row is checked (one pooled round trip), never the personal
    payload. This is what Render polls after a deploy, so it must not do more
    work than that on a 0.1-CPU instance.
    """
    try:
        if not db().healthy():
            raise RuntimeError('Missing workspace')
    except Exception:
        raise HTTPException(503, 'Workspace storage is unavailable.') from None
    provider = ai_provider()
    return {'ok': True, 'release': 'ora-mini-2.4', 'storage': 'postgres' if os.getenv('DATABASE_URL') else 'local-development',
            'companion_release': '2.3', 'work_release': '1.0', 'reminders': 'android-local',
            'ai_provider': provider['name'], 'ai_configured': bool(provider['key']),
            'ai_model': provider['model'],
            'free_tier': os.getenv('ORA_FREE_TIER', '') not in ('', '0', 'false', 'False')}


@app.get('/api/v2/readiness')
def readiness(auth=Depends(identity)):
    state = db().read()
    return {'ai_configured': bool(os.getenv('DEEPSEEK_API_KEY')),
            'scheduler_configured': len(os.getenv('ORA_CRON_TOKEN', '')) >= 32,
            'scheduler_last_started_at': state.get('scheduler_at'),
            'scheduler_last_completed_at': state.get('scheduler_completed_at'),
            'scheduler_last_error': state.get('scheduler_error'),
            'reminders': 'android-local', 'delivery': delivery_status(state)}


@app.post('/api/v2/session')
def login(payload: Login, request: Request):
    limited('login:' + (request.client.host if request.client else 'unknown'), 5)
    configured = os.getenv('ORA_API_TOKEN', '')
    if not configured:
        raise HTTPException(503, 'Owner access is not configured.')
    if not hmac.compare_digest(payload.token, configured):
        raise HTTPException(401, 'Incorrect access key.')
    return db().mutate(lambda state: {'token': new_session(state)})


@app.delete('/api/v2/session')
def logout(auth=Depends(identity)):
    def apply(state):
        state['sessions'] = [s for s in state['sessions'] if s['id'] != auth['id']]
        return {'ok': True}
    return db().mutate(apply)


@app.post('/api/v2/pairing-code')
def pairing_code(auth=Depends(owner)):
    code = secrets.token_hex(5).upper()
    def apply(state):
        state['pairing'] = [{'hash': digest(code), 'expires_at': (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()}]
        return {'code': code, 'expires_in': 600}
    return db().mutate(apply)


@app.post('/api/v2/pair')
def pair(payload: Pair, request: Request):
    limited('pair:' + (request.client.host if request.client else 'unknown'), 5)
    def apply(state):
        match = next((p for p in state['pairing'] if hmac.compare_digest(p['hash'], digest(payload.code.strip().upper())) and p['expires_at'] > now()), None)
        if not match:
            raise HTTPException(400, 'Pairing code is invalid or expired.')
        if len([d for d in state['devices'] if not d.get('revoked')]) >= 10:
            raise HTTPException(400, 'Revoke an old device before pairing another.')
        state['pairing'].remove(match)
        device = {'id': uuid.uuid4().hex, 'label': payload.label, 'last_seen': now(), 'permissions': {}, 'paused': False, 'revoked': False}
        state['devices'].append(device)
        return {'token': new_session(state, device['id']), 'device_id': device['id']}
    return db().mutate(apply)


def snapshot(state, auth):
    data = {k: state[k] for k in ('revision', 'tasks', 'messages', 'memories', 'actions', 'settings')}
    data['documents'] = [file_metadata(d) for d in state['documents']]
    data['devices'] = [{k: v for k, v in d.items() if k not in ('push_token', 'weather', 'telegram_alerts_chat_id', 'telegram_alerts_enabled')} | {'telegram_alerts_enabled': telegram_alerts_enabled(d, state), 'weather': {k: v for k, v in d.get('weather', {}).items() if k not in ('latitude', 'longitude')}} for d in state['devices'] if not d.get('revoked')]
    data['alerts'] = [{k: v for k, v in a.items() if k not in ('ticket', 'key', 'telegram_chat_id', 'lease', 'whatsapp_done')} for a in state.get('alerts', []) if not auth.get('device_id') or a['device_id'] == auth['device_id']]
    data['delivery'] = delivery_status(state)
    data['scheduler_at'] = state.get('scheduler_at')
    data['scheduler_completed_at'] = state.get('scheduler_completed_at')
    data['events'] = [e for e in state['events'] if e['expires_at'] > now()
                      and (not auth.get('device_id') or e['device_id'] == auth['device_id'])][-30:]
    data['suggestions'] = suggestions(state)
    data['synced_at'] = now()
    data['device_id'] = auth.get('device_id')
    data['tool_runs'] = [public_run(r) for r in state.get('tool_runs', []) if visible(r, auth)][-30:]
    return data


def sync_etag(state, auth):
    """ETag that changes with data, device scope, and (at most) every five minutes.

    The time bucket keeps slow-moving, clock-derived content such as suggestions
    from being suppressed forever when nothing is mutated. A sync that changes
    nothing then costs a bodyless 304 instead of a full workspace download.
    """
    bucket = int(time.time() // 300)
    scope = auth.get('device_id') or 'owner'
    seed = f"{state.get('revision', 0)}:{scope}:{bucket}"
    return '"' + hashlib.sha256(seed.encode()).hexdigest()[:32] + '"'


@app.get('/api/v2/sync')
def sync(request: Request, auth=Depends(identity)):
    state = db().read()
    headers = {'ETag': sync_etag(state, auth), 'Cache-Control': 'private, no-cache'}
    if request.headers.get('if-none-match', '').strip() == headers['ETag']:
        return Response(status_code=304, headers=headers)
    return JSONResponse(snapshot(state, auth), headers=headers)


def clean_text(value, max_length):
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise HTTPException(422, 'Text is missing or too long.')
    return value.strip()


def due(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            raise ValueError()
        return dt.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(422, 'Reminder time must include a timezone.')


def task_payload(p):
    priority = p.get('priority', 2)
    if type(priority) is not int or priority not in (1,2,3):
        raise HTTPException(422, 'Priority must be 1, 2 or 3.')
    repeat = p.get('repeat', 'none')
    if repeat not in ('none', 'daily', 'weekly'):
        raise HTTPException(422, 'Choose none, daily or weekly repeat.')
    return {'title': clean_text(p.get('title'), 240), 'due_at': due(p.get('due_at')), 'priority': priority, 'repeat': repeat}


def add_task(state, p, task_id):
    if len(state['tasks']) >= 500:
        raise HTTPException(400, 'Task limit reached. Remove finished tasks first.')
    task = {**task_payload(p), 'id': task_id, 'done': False, 'version': 1, 'created_at': now()}
    state['tasks'].append(task)
    return task


def action_payload(kind, p):
    if kind == 'task':
        return task_payload(p)
    if kind == 'memory':
        return {'text': clean_text(p.get('text'), 1000)}
    if kind == 'message':
        return {'recipient': clean_text(p.get('recipient'), 200), 'body': clean_text(p.get('body'), 4000)}
    raise HTTPException(422, 'Unsupported proposal.')


def apply_operation(state, op, auth):
    p, kind = op.payload, op.kind
    if kind.startswith('companion.'):
        return companion_operation(state, kind, p, auth)
    if kind == 'task.create':
        return add_task(state, p, op.request_id)
    if kind in ('task.complete', 'task.delete', 'task.update'):
        task = next((t for t in state['tasks'] if t['id'] == p.get('id')), None)
        if not task:
            raise HTTPException(404, 'Task no longer exists.')
        if p.get('version') != task['version']:
            raise HTTPException(409, 'Task changed on another device. Sync and try again.')
        if kind == 'task.delete':
            state['tasks'].remove(task)
        elif kind == 'task.update':
            task.update(task_payload({**task, **p}), version=task['version']+1)
        elif not task['done'] and task.get('repeat', 'none') != 'none' and task.get('due_at'):
            step = timedelta(days=1 if task['repeat'] == 'daily' else 7)
            date = datetime.fromisoformat(task['due_at']) + step
            while date <= datetime.now(timezone.utc): date += step
            task.update(due_at=date.isoformat(), version=task['version']+1)
        else:
            task.update(done=not task['done'], version=task['version']+1)
        return {'ok': True}
    if kind == 'memory.save':
        if len(state['memories']) >= 200:
            raise HTTPException(400, 'Memory limit reached. Remove an old memory first.')
        item = {'id': op.request_id, 'text': clean_text(p.get('text'), 1000), 'created_at': now()}
        state['memories'].append(item)
        return item
    if kind == 'memory.update':
        item = next((m for m in state['memories'] if m['id'] == p.get('id')), None)
        if not item: raise HTTPException(404, 'Memory not found.')
        if 'text' in p: item['text'] = clean_text(p['text'], 1000)
        if 'category' in p: item['category'] = clean_text(p['category'], 40)
        if 'pinned' in p: item['pinned'] = bool(p['pinned'])
        return item
    if kind == 'memory.delete':
        state['memories'] = [m for m in state['memories'] if m['id'] != p.get('id')]
        return {'ok': True}
    if kind == 'document.delete':
        state['documents'] = [d for d in state['documents'] if d['id'] != p.get('id')]
        return {'ok': True}
    if kind in ('action.approve', 'action.reject'):
        action = next((a for a in state['actions'] if a['id'] == p.get('id')), None)
        if not action:
            raise HTTPException(404, 'Proposal not found.')
        if action['status'] != 'pending':
            return action
        if action['expires_at'] <= now():
            action['status'] = 'expired'
            return action
        if kind == 'action.reject':
            action['status'] = 'rejected'
        else:
            if action['kind'] == 'task':
                add_task(state, action['payload'], action['id'])
            elif action['kind'] == 'memory':
                if len(state['memories']) >= 200:
                    raise HTTPException(400, 'Memory limit reached.')
                state['memories'].append({'id': action['id'], **action['payload'], 'created_at': now()})
            action['status'] = 'ready_to_share' if action['kind'] == 'message' else 'completed'
        return action
    if kind == 'settings.update':
        settings = dict(state['settings'])
        if 'name' in p:
            settings['name'] = clean_text(p['name'], 60)
        if 'timezone' in p:
            try:
                ZoneInfo(p['timezone'])
            except Exception:
                raise HTTPException(422, 'Unknown timezone.')
            settings['timezone'] = p['timezone']
        for key in ('quiet_start', 'quiet_end', 'briefing_hour'):
            if key in p:
                if type(p[key]) is not int or not 0 <= p[key] <= 23:
                    raise HTTPException(422, 'Hours must be from 0 to 23.')
                settings[key] = p[key]
        state['settings'] = settings
        return settings
    if kind in ('device.permissions', 'device.pause', 'device.revoke', 'events.delete'):
        if auth.get('device_id') and p.get('id') and p['id'] != auth['device_id']:
            raise HTTPException(403, 'A phone can only change its own device settings.')
        device_id = auth.get('device_id') or p.get('id')
        device = next((d for d in state['devices'] if d['id'] == device_id and not d.get('revoked')), None)
        if not device:
            raise HTTPException(404, 'Device not found.')
        if kind == 'device.permissions':
            permitted = {'notifications', 'location', 'health', 'contacts', 'calendar'}
            key = p.get('permission')
            if key not in permitted or type(p.get('enabled')) is not bool:
                raise HTTPException(422, 'Invalid permission.')
            device['permissions'][key] = p['enabled']
            if not p['enabled']:
                if key == 'location' and device.get('weather', {}).get('source') == 'location':
                    device.pop('weather', None)
                    device.pop('forecast', None)
                state['events'] = [e for e in state['events'] if not (e['device_id'] == device_id and e['kind'] == key)]
        elif kind == 'device.pause':
            if type(p.get('paused')) is not bool:
                raise HTTPException(422, 'Paused must be a boolean.')
            device['paused'] = p['paused']
        elif kind == 'device.revoke':
            device['revoked'] = True
            state['sessions'] = [s for s in state['sessions'] if s.get('device_id') != device_id]
            state['events'] = [e for e in state['events'] if e['device_id'] != device_id]
        else:
            state['events'] = [e for e in state['events'] if e['device_id'] != device_id]
        return {'ok': True}
    raise HTTPException(422, 'Unknown operation.')


@app.post('/api/v2/operations')
def operation(op: Operation, auth=Depends(identity)):
    limited(auth['id'], 60)
    return db().mutate(lambda state: apply_operation(state, op, auth), auth['id'] + ':' + op.request_id)


@app.post('/api/v2/chat')
def chat(payload: Chat, auth=Depends(identity)):
    limited('chat:' + auth['id'], 12)
    if not chat_lock.acquire(blocking=False):
        raise HTTPException(409, 'ORA is answering another message. Try again in a moment.')
    try:
        state = db().read()
        from mini.workspaces import project_context
        if payload.project_id:
            state['active_project'] = project_context(state, payload.project_id)
        state['messages'] = [m for m in state['messages'] if m.get('project_id', '') == payload.project_id]
        if payload.document_ids:
            docs = [d for d in state['documents'] if d['id'] in payload.document_ids]
            if len(docs) != len(set(payload.document_ids)):
                raise HTTPException(404, 'Attachment not found.')
            if any(d.get('project_id', '') != payload.project_id for d in docs):
                raise HTTPException(422, 'Choose attachments from this project.')
            state['documents'] = docs
            state['explicit_attachments'] = True
        elif payload.project_id:
            state['documents'] = [d for d in state['documents'] if d.get('project_id') == payload.project_id]
        cached = next((m for m in state['messages'] if m.get('request_id') == payload.request_id and m['role'] == 'assistant'), None)
        if cached:
            return {'reply': cached['text']}
        def reserve_budget(current):
            today = now()[:10]
            usage = current.setdefault('usage', {'date': today, 'requests': 0})
            if usage['date'] != today:
                usage.update(date=today, requests=0)
            if usage['requests'] >= int(os.getenv('ORA_DAILY_AI_REQUESTS', '100')):
                raise HTTPException(429, 'Your daily AI request budget is used. Tasks, memory and reminders still work.')
            usage['requests'] += 1
        db().mutate(reserve_budget)
        try:
            reply, proposals = respond(state, payload.text, execute=lambda name, args, call_id: tool_runtime().run(name, args, auth, payload.request_id+":"+call_id))
        except Exception as exc:
            raise HTTPException(503, str(exc) if isinstance(exc, RuntimeError) else 'AI connection failed. Try again.')
        def save(current):
            actions = []
            for index, proposal in enumerate(proposals):
                try:
                    validated = action_payload(proposal['kind'], proposal['payload'])
                except HTTPException:
                    continue
                action = {'id': payload.request_id + ':' + str(index), 'kind': proposal['kind'], 'payload': validated,
                          'status': 'pending', 'created_at': now(), 'expires_at': (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()}
                current['actions'].append(action)
                actions.append(action)
            current['actions'] = current['actions'][-100:]
            current['messages'] += [{'id': uuid.uuid4().hex, 'request_id': payload.request_id, 'role': 'user', 'project_id': payload.project_id, 'document_ids': payload.document_ids, 'text': payload.text, 'created_at': now()},
                                    {'id': uuid.uuid4().hex, 'request_id': payload.request_id, 'role': 'assistant', 'project_id': payload.project_id, 'text': reply, 'created_at': now()}]
            current['messages'] = current['messages'][-300:]
            return {'reply': reply, 'actions': actions}
        return db().mutate(save, 'chat:' + payload.request_id)
    finally:
        chat_lock.release()


class PhoneEvent(BaseModel):
    request_id: str = Field(min_length=16, max_length=100)
    kind: str
    text: str = Field(min_length=1, max_length=1200)
    observed_at: str


@app.post('/api/v2/events')
def phone_event(payload: PhoneEvent, auth=Depends(identity)):
    if not auth.get('device_id'):
        raise HTTPException(403, 'Pair an Android device first.')
    observed = due(payload.observed_at)
    if observed is None:
        raise HTTPException(422, 'Event time must include a timezone.')
    stamp = datetime.fromisoformat(observed)
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    if age < -300 or age > 86400:
        raise HTTPException(422, 'Event is too old or has an invalid clock.')
    def apply(state):
        device = next(d for d in state['devices'] if d['id'] == auth['device_id'])
        if device['paused'] or not device['permissions'].get(payload.kind):
            raise HTTPException(403, 'This phone source is paused or disabled.')
        import re
        text = re.sub(r'\b\d{4,10}\b', '[code]', payload.text) if payload.kind == 'notifications' else payload.text
        state['events'] = [e for e in state['events'] if e['expires_at'] > now()][-59:]
        state['events'].append({'id': payload.request_id, 'device_id': device['id'], 'kind': payload.kind, 'text': text,
                                'observed_at': observed, 'expires_at': (stamp + timedelta(hours=24)).isoformat()})
        device['last_seen'] = now()
        return {'ok': True}
    return db().mutate(apply, auth['id'] + ':event:' + payload.request_id)


@app.post('/api/v2/transcribe')
async def transcribe(file: UploadFile = File(...), auth=Depends(identity)):
    limited('voice:' + auth['id'], 8)
    data = await file.read(8 * 1024 * 1024 + 1)
    if not data or len(data) > 8 * 1024 * 1024:
        raise HTTPException(413, 'Record a shorter voice note (maximum 8 MB).')
    import requests
    try:
        from starlette.concurrency import run_in_threadpool
        def call():
            r = requests.post('https://api.groq.com/openai/v1/audio/transcriptions',
                 headers={'Authorization': 'Bearer ' + os.getenv('GROQ_API_KEY', '')},
                 files={'file': (file.filename or 'voice.webm', data)},
                 data={'model': os.getenv('GROQ_STT_MODEL', 'whisper-large-v3-turbo')}, timeout=(10, 45))
            r.raise_for_status()
            return {'text': r.json()['text']}
        return await run_in_threadpool(call)
    except Exception:
        raise HTTPException(503, 'Voice transcription unavailable. Try typing your message.')


@app.post('/api/v2/documents')
async def upload(file: UploadFile = File(...), auth=Depends(identity)):
    data = await file.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise HTTPException(413, 'Use a document under 2 MB.')
    name = (file.filename or 'note.txt')[:120]
    try:
        if name.lower().endswith('.pdf'):
            from pypdf import PdfReader
            from starlette.concurrency import run_in_threadpool
            def extract():
                reader = PdfReader(io.BytesIO(data))
                if len(reader.pages) > 80:
                    raise ValueError('Too many pages')
                return '\n'.join((p.extract_text() or '')[:10000] for p in reader.pages)[:50000]
            text = await run_in_threadpool(extract)
        elif name.lower().endswith(('.txt', '.md')):
            text = data.decode('utf-8')[:50000]
        else:
            raise ValueError('Unsupported format')
    except Exception:
        raise HTTPException(422, 'Use a readable PDF, UTF-8 text, or Markdown file (up to 80 PDF pages).')
    if not text.strip():
        raise HTTPException(422, 'No readable text found. Scanned PDFs need OCR first.')
    def save(state):
        if len(state['documents']) >= 20:
            raise HTTPException(400, 'Remove a document before adding another (20 maximum).')
        item = {'id': uuid.uuid4().hex, 'name': name, 'text': text, 'created_at': now()}
        state['documents'].append(item)
        return {'id': item['id'], 'name': name}
    return db().mutate(save)


@app.get('/api/v2/export')
def export(auth=Depends(owner)):
    state = db().read()
    return snapshot(state, auth) | {'documents': state['documents']}


def companion_operation(state, kind, p, auth):
    device = next((d for d in state['devices'] if d['id'] == auth.get('device_id') and not d.get('revoked')), None)
    if not device: raise HTTPException(403, 'Use a paired phone for companion settings.')
    if kind in ('companion.push', 'companion.push.test'):
        if kind == 'companion.push' and not p.get('token'):
            device.pop('push_token', None)
        else:
            raise HTTPException(410, 'Remote alerts now use Telegram. Install the updated ORA app.')
    elif kind == 'companion.telegram':
        if type(p.get('enabled')) is not bool or type(p.get('private', True)) is not bool:
            raise HTTPException(422, 'Choose whether to enable Telegram alerts and private contents.')
        if p['enabled']:
            status = delivery_status(state)
            if not status['configured'] or not status['linked']:
                raise HTTPException(409, 'Connect your Telegram account in web Connections first, then enable alerts here.')
            device['telegram_alerts_chat_id'] = state['telegram']['chat_id']
        else:
            device.pop('telegram_alerts_chat_id', None)
            for a in state.get('alerts', []):
                if a['device_id'] == device['id'] and a['delivery'] in ('pending', 'retry', 'sending'):
                    a['delivery'] = 'cancelled'
        device['telegram_alerts_enabled'] = p['enabled']
        device['private_notifications'] = p.get('private', True)
        device.pop('push_token', None)
    elif kind == 'companion.weather':
        if not p.get('enabled'):
            device.pop('weather', None); device.pop('forecast', None)
        else:
            if p.get('source') not in ('city', 'location'): raise HTTPException(422, 'Choose city or location.')
            if p['source'] == 'location' and not device['permissions'].get('location'): raise HTTPException(403, 'Location sharing is disabled.')
            for key, low, high in [('latitude', -90, 90), ('longitude', -180, 180), ('rain', 1, 100), ('heat', 15, 55), ('wind', 10, 150)]:
                if type(p.get(key)) not in (int, float) or not low <= p[key] <= high: raise HTTPException(422, 'Invalid weather setting: '+key)
            device['weather'] = {k: p[k] for k in ('latitude', 'longitude', 'rain', 'heat', 'wind', 'source')}
            device['weather'].update(enabled=True, updated=time.time(), label=clean_text(p.get('label', 'Your area'), 80), briefings=bool(p.get('briefings', True)))
            device.pop('forecast', None)
    elif kind == 'companion.alert.read':
        for a in state.get('alerts', []):
            if a['device_id'] == device['id'] and (p.get('id') == a['id'] or p.get('all') is True): a['read'] = True
    elif kind == 'companion.alert.clear':
        state['alerts'] = [a for a in state.get('alerts', []) if a['device_id'] != device['id']]
    elif kind == 'companion.telegram.test':
        if not telegram_alerts_enabled(device, state) or not delivery_status(state)['configured']:
            raise HTTPException(409, 'Connect Telegram and enable alerts on this phone first.')
        alert(state, device['id'], 'test:'+uuid.uuid4().hex, 'ORA · Telegram test', 'Your ORA Telegram alert connection works.', 'alerts')
    else: raise HTTPException(422, 'Unknown companion operation.')
    return {'ok': True}


@app.post('/api/v2/weather/refresh')
def refresh_weather(auth=Depends(identity)):
    if not auth.get('device_id'): raise HTTPException(403, 'Use a paired phone.')
    limited('weather:'+auth['id'], 4)
    try: return {'forecast': weather_check(db(), auth['device_id'])}
    except Exception: raise HTTPException(503, 'Weather is temporarily unavailable. Your previous forecast is retained.')


@app.post('/api/companion/tick')
def companion_tick(authorization: str = Header(default='')):
    token = os.getenv('ORA_CRON_TOKEN', '')
    if len(token) < 32 or not hmac.compare_digest(authorization.encode(), ('Bearer '+token).encode()):
        raise HTTPException(401, 'Invalid scheduler credentials.')
    # A persistent lease prevents overlapping jobs, including across process restarts.
    # The owner token stops a timed-out tick from releasing a newer tick's lease.
    lease = uuid.uuid4().hex
    def claim(s):
        if s.get('cron_lease', 0) > time.time(): return False
        s['cron_lease'] = time.time()+600
        s['cron_lease_owner'] = lease
        s['scheduler_at'] = now()
        return True
    if not db().mutate(claim): return {'busy': True}

    result = {'ok': True, 'processed': 0, 'weather_failures': 0,
              'failed_stages': [], 'error_types': {}}
    def record_failure(stage, exc):
        if stage not in result['failed_stages']:
            result['failed_stages'].append(stage)
        # Exception strings can contain database URLs, bot tokens or private data.
        # Only the fixed stage name and exception class are logged/returned.
        result['error_types'][stage] = type(exc).__name__
        logger.warning('Companion scheduler stage %s failed (%s)', stage, type(exc).__name__)

    try:
        try:
            devices = db().read()['devices'][:10]
        except Exception as exc:
            record_failure('workspace', exc)
            devices = []
        if 'workspace' not in result['failed_stages']:
            for device in devices:
                try:
                    weather_check(db(), device['id'])
                except Exception as exc:
                    result['weather_failures'] += 1
                    record_failure('weather', exc)
            def run_routines():
                from mini.routines import tick_routines
                return tick_routines(db())
            for stage, operation in (
                ('routines', run_routines),
                ('telegram_briefing', lambda: telegram_check(db())),
                ('dispatch', lambda: dispatch(db())),
            ):
                try:
                    value = operation()
                    if stage == 'dispatch':
                        result['processed'] = value
                except Exception as exc:
                    record_failure(stage, exc)
    finally:
        def release(s):
            if s.get('cron_lease_owner') == lease:
                s['cron_lease'] = 0
                s.pop('cron_lease_owner', None)
        try:
            db().mutate(release)
        except Exception as exc:
            record_failure('lease_release', exc)

    if not result['failed_stages']:
        def complete(s):
            s['scheduler_completed_at'] = now()
            s.pop('scheduler_error', None)
        try:
            db().mutate(complete)
        except Exception as exc:
            record_failure('completion', exc)
    if result['failed_stages']:
        result['ok'] = False
        diagnostic = {'at': now(), 'stages': result['failed_stages'], 'error_types': result['error_types']}
        try:
            db().mutate(lambda s: s.update(scheduler_error=diagnostic))
        except Exception as exc:
            record_failure('diagnostics', exc)
        return JSONResponse(status_code=503, content=result)
    return result


_WA_IMPORTANT_WORDS = ('urgent', 'emergency', 'asap', 'help', 'call me', 'important',
                      'haraka', 'saidia', 'piga simu')


@app.post('/api/whatsapp/incoming')
async def whatsapp_incoming(request: Request):
    """Privacy-safe callback from whatsapp-sidecar for inbound messages.

    Only messages that read as time-sensitive become a queued alert, so routine
    WhatsApp traffic never turns into notification noise. The alert text is generic
    and the queue is durable, so delivery survives a restart.
    """
    token = os.getenv('ORA_INTERNAL_TOKEN', '')
    provided = request.headers.get('x-ora-token', '')
    if len(token) < 16 or not hmac.compare_digest(provided.encode(), token.encode()):
        raise HTTPException(401, 'Invalid bridge credentials.')
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, 'Invalid payload.')
    if not isinstance(payload, dict):
        raise HTTPException(400, 'Invalid payload.')
    text = str(payload.get('body') or '')[:500]
    if not text or not any(word in text.lower() for word in _WA_IMPORTANT_WORDS):
        return {'ok': True, 'queued': False}
    message_id = str(payload.get('id') or '')[:120] or digest(text)[:32]
    sender = str(payload.get('fromName') or payload.get('from') or 'Someone')[:80]
    source = f"the group {str(payload.get('groupName'))[:80]}" if payload.get('isGroup') else 'WhatsApp'
    limited('wa-incoming', 20)

    def queue(s):
        alert(s, 'telegram-owner', f'whatsapp:{message_id}',
              'ORA · Urgent WhatsApp message',
              f'{sender} sent a message that reads as time-sensitive on {source}. Open ORA to review it.',
              category='whatsapp')

    db().mutate(queue)
    return {'ok': True, 'queued': True}


# ── WhatsApp bridge: session continuity and pairing ──────────────────────────
# Render Free is destroyed and recreated around every sleep, so the linked-device
# credentials cannot live on the container disk. The bridge saves them here and
# restores them on boot, which is what turns "WhatsApp only works until the first
# nap" into "WhatsApp reconnects by itself". These keys are deliberately outside
# the workspace blob: no snapshot, export or read cache ever contains them.

def bridge_token_ok(request):
    """The bridge authenticates with ORA_INTERNAL_TOKEN, same as its webhooks."""
    token = os.getenv('ORA_INTERNAL_TOKEN', '')
    provided = request.headers.get('x-ora-token', '')
    return len(token) >= 16 and hmac.compare_digest(provided.encode(), token.encode())


def owner_token_ok(request, token=''):
    """Owner-facing auth for browser pages: ?token= or X-ORA-Token with ORA_API_TOKEN."""
    configured = os.getenv('ORA_API_TOKEN', '')
    provided = token or request.headers.get('x-ora-token', '')
    return bool(configured) and hmac.compare_digest(provided.encode(), configured.encode())


@app.get('/api/whatsapp/session')
def whatsapp_session_get(request: Request):
    if not bridge_token_ok(request):
        raise HTTPException(401, 'Invalid bridge credentials.')
    value = db().kv_get(WA_SESSION_KEY)
    if not value:
        raise HTTPException(404, 'No saved WhatsApp session.')
    return {'ok': True, 'b64': value}


@app.put('/api/whatsapp/session')
async def whatsapp_session_put(request: Request):
    if not bridge_token_ok(request):
        raise HTTPException(401, 'Invalid bridge credentials.')
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, 'Invalid payload.')
    b64 = payload.get('b64') if isinstance(payload, dict) else None
    if not isinstance(b64, str) or not b64 or len(b64) > WA_SESSION_MAX_BYTES:
        raise HTTPException(400, 'Invalid session backup.')
    try:
        files = json.loads(base64.b64decode(b64, validate=True))
        usable = isinstance(files, dict) and 'creds.json' in files
    except Exception:
        usable = False
    if not usable:
        raise HTTPException(400, 'Invalid session backup.')
    db().kv_put(WA_SESSION_KEY, b64)
    return {'ok': True}


@app.delete('/api/whatsapp/session')
def whatsapp_session_delete(request: Request, token: str = ''):
    """Forget the saved link. The owner uses this to unlink deliberately."""
    if not (bridge_token_ok(request) or owner_token_ok(request, token)):
        raise HTTPException(401, 'Invalid bridge credentials.')
    db().kv_delete(WA_SESSION_KEY)
    return {'ok': True}


@app.get('/api/v2/whatsapp/status')
def whatsapp_status(auth=Depends(owner)):
    """Booleans only: the linked phone number and the bridge URL stay private."""
    if not wa_bridge.sidecar_base():
        return {'enabled': False, 'linked': False, 'state': 'disabled'}
    try:
        from connectors.whatsapp import get_status
        status = get_status() or {}
    except Exception:
        return {'enabled': True, 'linked': False, 'state': 'unreachable'}
    state = str(status.get('state') or 'unknown')[:20]
    return {'enabled': True, 'linked': state == 'open', 'state': state}


@app.get('/api/whatsapp/pairing')
def whatsapp_pairing(request: Request, token: str = ''):
    """Owner-facing pairing page for the embedded bridge.

    The bridge is loopback-only when it runs inside this service, so its QR cannot
    be opened directly. Sign in once with
    /api/whatsapp/pairing?token=<ORA_API_TOKEN> to link the phone. The page holds
    no secrets: the sidecar secret never reaches the browser.
    """
    if not owner_token_ok(request, token):
        raise HTTPException(401, 'Owner access is required.')
    base = wa_bridge.sidecar_base()
    if not base:
        raise HTTPException(503, 'WhatsApp is not configured on this service.')
    import requests
    try:
        result = requests.get(f'{base}/qr.json',
                              headers={'x-api-secret': os.getenv('WA_API_SECRET', '')},
                              timeout=10).json()
    except Exception:
        raise HTTPException(503, 'WhatsApp bridge is starting. Reload in a minute.') from None
    linked = result.get('linked') is True
    # Only a well-formed PNG data URL or pairing code is echoed into the page.
    qr = result.get('qr') if isinstance(result.get('qr'), str) else ''
    if not re.fullmatch(r'data:image/png;base64,[A-Za-z0-9+/=]+', qr):
        qr = ''
    code = result.get('code') if isinstance(result.get('code'), str) else ''
    if not re.fullmatch(r'[A-Za-z0-9-]{4,12}', code):
        code = ''
    reload_href = '/api/whatsapp/pairing?token=' + str(token)
    if linked:
        body = ('<h1>WhatsApp is linked</h1>'
                '<p>ORA can now send and receive through your WhatsApp account.</p>')
    elif qr or code:
        parts = ['<h1>Pair ORA with WhatsApp</h1>',
                 '<p>WhatsApp → Settings → Linked devices → Link a device</p>']
        if qr:
            parts.append(f'<img alt="pairing QR" src="{qr}" width="320" height="320" />')
        if code:
            # Works when this page is open on the phone that cannot scan itself.
            parts.append('<p>Or choose <strong>Link with phone number</strong> and enter<br>'
                         f'<code style="font-size:1.5rem;letter-spacing:.2rem">{code}</code></p>')
        parts.append('<p style="color:#666">This page refreshes automatically. Close it once paired.</p>')
        body = ''.join(parts)
    else:
        body = ('<h1>Waiting for the bridge</h1>'
                '<p>The WhatsApp bridge is connecting. This page retries automatically.</p>')
    # Only refresh while pairing; a linked page that reloads forever is noise.
    refresh = '' if linked else '<meta http-equiv="refresh" content="20">'
    page = (f'<!doctype html><meta charset="utf-8"><title>ORA WhatsApp</title>{refresh}'
            f'<body style="font:16px system-ui;padding:2rem;text-align:center;max-width:32rem;margin:auto">'
            f'{body}<p><a href="{reload_href}" rel="noreferrer">Reload</a></p></body>')
    return Response(page, media_type='text/html; charset=utf-8',
                    headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})


def tool_operation(state, kind, payload, request_id, auth):
    return apply_operation(state, Operation(kind=kind,payload=payload,request_id=request_id), auth)


def tool_runtime():
    return Runtime(db(), tool_operation)


class ToolCall(BaseModel):
    name: str = Field(max_length=80)
    args: dict = Field(default_factory=dict)
    request_id: str = Field(min_length=16, max_length=150)


class ToolDecision(BaseModel):
    reject: bool = False


@app.get('/api/v2/tools')
def list_tools(auth=Depends(identity)):
    state=db().read()
    return {'tools': [dict(t, enabled=t['name'] not in state.get('disabled_tools',[])) for t in catalog()],
            'runs': [public_run(r, preview=True) for r in state.get('tool_runs',[]) if visible(r,auth)][-40:],
            'repositories': allowed_repos(), 'documents': [file_metadata(d) for d in state['documents']]}


@app.post('/api/v2/tools/run')
def run_tool(payload: ToolCall, auth=Depends(identity)):
    limited('tools:'+auth['id'],30)
    return tool_runtime().run(payload.name,payload.args,auth,payload.request_id)


@app.post('/api/v2/tools/actions/{run_id}')
def approve_tool(run_id: str, payload: ToolDecision, auth=Depends(identity)):
    limited('tool-approval:'+auth['id'],15)
    return tool_runtime().approve(run_id,auth,payload.reject)


@app.post('/api/v2/tools/settings')
def tool_settings(payload: dict, auth=Depends(owner)):
    name=payload.get('name')
    if name not in BY_NAME or type(payload.get('enabled')) is not bool:raise HTTPException(422,'Invalid tool setting.')
    def update(s):
        disabled=set(s.get('disabled_tools',[]))
        if payload['enabled']:disabled.discard(name)
        else:disabled.add(name)
        s['disabled_tools']=sorted(disabled)
        return {'ok':True}
    return db().mutate(update)


@app.post('/api/v2/routines/{routine_id}/disable')
def disable_routine(routine_id: str, auth=Depends(identity)):
    def update(s):
        r=next((r for r in s.get('routines',[]) if r['id']==routine_id and (not auth.get('device_id') or r.get('device_id')==auth['device_id'])),None)
        if not r:raise HTTPException(404,'Routine not found.')
        r['enabled']=False
        return {'ok':True}
    return db().mutate(update)


@app.get('/api/v2/documents/{document_id}/download')
def download_document(document_id: str, auth=Depends(identity)):
    from fastapi.responses import Response
    d=next((d for d in db().read()['documents'] if d['id']==document_id),None)
    if not d:raise HTTPException(404,'Document not found.')
    try:data,mime,name=render_file(d)
    except ValueError as exc:raise HTTPException(422,str(exc))
    return Response(data,media_type=mime,headers={'Content-Disposition':f'attachment; filename="{name}"',
                                                   'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


@app.get('/api/v2/tools/runs/{run_id}')
def tool_result(run_id: str, auth=Depends(identity)):
    run=next((r for r in db().read().get('tool_runs',[]) if r['id']==run_id and visible(r,auth)),None)
    if not run:raise HTTPException(404,'Tool result not found.')
    return run


from mini.workspaces import install as install_workspaces
install_workspaces(app, db, identity, limited)
from mini.desktop import install as install_desktop
install_desktop(app, db, identity, owner, limited)
from mini.telegram import install as install_telegram
install_telegram(app, db, owner, chat, Chat, limited)



from mini.google_workspace import install as install_google_workspace
install_google_workspace(app, db, identity, owner, limited)
