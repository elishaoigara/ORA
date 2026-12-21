"""Bounded weather checks and durable in-app alerts; invoked by external cron.

Phase 1: alerts are inbox-only. Telegram/WhatsApp delivery was removed with the
messaging bridges (the phone companion is parked and will be redone properly
later), so alerts surface in the workspace snapshot whenever a client syncs.
"""
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
import requests


def quiet(settings, stamp=None):
    hour = datetime.fromtimestamp(stamp or time.time(), ZoneInfo(settings.get('timezone', 'Africa/Nairobi'))).hour
    start, end = settings.get('quiet_start', 22), settings.get('quiet_end', 7)
    return (start <= hour < end) if start < end else (hour >= start or hour < end) if start != end else False


def alert(state, device_id, key, title, body, category='weather'):
    rows = state.setdefault('alerts', [])
    rows[:] = [a for a in rows if a['created'] > time.time() - 30 * 86400][-499:]
    if any(a['key'] == key and a['device_id'] == device_id for a in rows):
        return
    rows.append(dict(id=uuid.uuid4().hex, device_id=device_id, key=key, title=title, body=body,
                     category=category, created=time.time(), expires=time.time()+86400,
                     read=False, delivery='inbox', attempts=0, retry_at=0))


def forecast(latitude, longitude):
    response = requests.get('https://api.open-meteo.com/v1/forecast', params={
        'latitude': latitude, 'longitude': longitude, 'timezone': 'auto', 'forecast_days': 1,
        'daily': 'temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max,uv_index_max',
    }, timeout=12)
    response.raise_for_status()
    d = response.json()['daily']
    return {k: d[k][0] for k in d if k != 'time'} | {'date': d['time'][0], 'fetched_at': time.time(), 'source': 'Open-Meteo'}


def weather_check(db, device_id):
    state = db.read()
    device = next((d for d in state['devices'] if d['id'] == device_id), {})
    prefs = device.get('weather', {})
    if device.get('revoked') or device.get('paused') or not prefs.get('enabled'):
        return None
    if prefs.get('source') == 'location' and (not device.get('permissions', {}).get('location') or prefs.get('updated', 0) < time.time()-86400):
        return None
    cached = device.get('forecast')
    if cached and cached.get('fetched_at', 0) > time.time()-3600:
        return cached
    result = forecast(prefs['latitude'], prefs['longitude'])
    def save(s):
        d = next((d for d in s['devices'] if d['id'] == device_id), {})
        if d.get('weather') != prefs or d.get('revoked') or d.get('paused'):
            return
        d['forecast'] = result
        parts = []
        if (result.get('precipitation_probability_max') or 0) >= prefs.get('rain', 60): parts.append('Rain is likely; carry an umbrella.')
        if (result.get('temperature_2m_max') or 0) >= prefs.get('heat', 32): parts.append('A hot day is forecast; plan shade and water.')
        if (result.get('wind_speed_10m_max') or 0) >= prefs.get('wind', 40): parts.append('Strong winds are forecast.')
        if (result.get('uv_index_max') or 0) >= 8: parts.append('Very high UV is forecast; consider sun protection.')
        summary = f"{prefs.get('label', 'Your area')}: {result['temperature_2m_min']}–{result['temperature_2m_max']}°C. Rain chance {result['precipitation_probability_max']}%."
        local = datetime.now(ZoneInfo(s['settings'].get('timezone', 'Africa/Nairobi')))
        slot = 'morning' if local.hour < 12 else 'evening'
        briefing_window = (s['settings'].get('briefing_hour', 7) <= local.hour < 12) or local.hour >= 18
        if not quiet(s['settings']) and (parts or (prefs.get('briefings', True) and briefing_window)):
            alert(s, device_id, f"weather:{result['date']}:{slot}", 'ORA · Weather outlook', summary+' '.join(parts))
    db.mutate(save)
    return result


def delivery_status(state):
    # Phase 1 reports in-app inbox delivery only; push transports return when the
    # companion app is redone.
    return {'channel': 'in-app', 'configured': True}


def dispatch(db):
    """Mark queued alerts delivered to the in-app inbox and strip legacy fields.

    Older rows carry Telegram transport state (chat ids, leases, retry counts);
    the sweep retires it so Phase 1 snapshots never expose it.
    """
    def sweep(s):
        processed = 0
        for a in s.setdefault('alerts', []):
            for field in ('telegram_chat_id', 'whatsapp_done', 'wa_mirror', 'transport', 'lease'):
                a.pop(field, None)
            if a.get('delivery') in ('pending', 'retry', 'sending', 'ticket'):
                a['delivery'] = 'expired' if a.get('expires', 0) <= time.time() else 'inbox'
                processed += 1
        return processed
    return db.mutate(sweep)


def briefing(state):
    tasks = sorted((t for t in state['tasks'] if not t.get('done')),
                   key=lambda t: (t.get('due_at') or '9999', t.get('priority', 2)))[:5]
    lines = [t['title'][:140] for t in tasks]
    return 'Your ORA check-in. ' + (' Next: ' + '; '.join(lines) if lines else 'You have no open tasks. What would you like to plan?')


def daily_check(db):
    """Queue one daily check-in alert in the in-app inbox (was the Telegram briefing)."""
    state = db.read()
    if quiet(state['settings']):
        return
    local = datetime.now(ZoneInfo(state['settings'].get('timezone', 'Africa/Nairobi')))
    if local.hour < state['settings'].get('briefing_hour', 7):
        return
    day = local.date().isoformat()
    def queue(s):
        alert(s, 'owner', 'daily-briefing:' + day, 'ORA · Daily check-in', briefing(s), 'alerts')
    db.mutate(queue)
