"""Bounded Google Workspace operations. Mutations run only through tool approval."""
import math
import re
from urllib.parse import quote
import requests
from fastapi import HTTPException
from mini import google_workspace

BASES = {
    'drive': 'https://www.googleapis.com/drive/v3',
    'docs': 'https://docs.googleapis.com/v1',
    'sheets': 'https://sheets.googleapis.com/v4',
    'people': 'https://people.googleapis.com/v1',
    'tasks': 'https://tasks.googleapis.com/tasks/v1',
}

SERVICE_SCOPE_GROUP = {
    'drive': 'drive',
    'docs': 'docs',
    'sheets': 'sheets',
    'people': 'contacts',
    'tasks': 'tasks',
}

TEXT_MIME_PREFIXES = ('text/', 'application/json', 'application/xml', 'application/csv')
EXPORTABLE_GOOGLE_MIMES = {
    'application/vnd.google-apps.document': ('text/plain', 50000),
    'application/vnd.google-apps.spreadsheet': ('text/csv', 50000),
    'application/vnd.google-apps.presentation': ('text/plain', 50000),
}


def call(service, path, method='GET', body=None, params=None):
    from mini.tools import http
    group = SERVICE_SCOPE_GROUP.get(service)
    return http(BASES[service] + path, method, body,
                {'Authorization': 'Bearer ' + google_workspace.access_token(group)}, params)


def call_raw_text(service, path, params=None, max_bytes=200_000, max_chars=40_000):
    group = SERVICE_SCOPE_GROUP.get(service)
    headers = {'Authorization': 'Bearer ' + google_workspace.access_token(group)}
    try:
        with requests.get(BASES[service] + path, headers=headers, params=params,
                          timeout=(5, 15), allow_redirects=False, stream=True) as r:
            if not 200 <= r.status_code < 300:
                raise HTTPException(502, f'Provider rejected the request (HTTP {r.status_code}). Check connection permissions or input.')
            chunks = []
            size = 0
            truncated = False
            for chunk in r.iter_content(65536):
                remaining = max_bytes - size
                if len(chunk) > remaining:
                    chunks.append(chunk[:remaining])
                    truncated = True
                    break
                chunks.append(chunk)
                size += len(chunk)
            content = b''.join(chunks).decode('utf-8', errors='replace')
            if len(content) > max_chars:
                content = content[:max_chars]
                truncated = True
            return content, truncated
    except HTTPException:
        raise
    except requests.RequestException:
        raise HTTPException(502, 'Provider connection failed.') from None


def file_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{4,200}', value):
        raise HTTPException(422, 'Use the Google ID from its URL or search result.')
    return value


def rows(value):
    from mini.tools import json_value
    value = json_value(value)
    if (not isinstance(value, list) or not 1 <= len(value) <= 200
            or any(not isinstance(row, list) or not 1 <= len(row) <= 30 for row in value)
            or any(type(cell) not in (str, int, float, bool) and cell is not None for row in value for cell in row)):
        raise HTTPException(422, 'Use 1–200 rows of up to 30 simple cell values each.')
    if any(type(cell) is float and not math.isfinite(cell) for row in value for cell in row):
        raise HTTPException(422, 'Cell numbers must be finite.')
    return value


def bounded_range(value):
    # Explicit rectangular ranges keep reads and overwrite previews bounded.
    if not isinstance(value, str) or len(value) > 200:
        raise HTTPException(422, 'Use a bounded A1 range such as Sheet1!A1:F50.')
    match = re.fullmatch(r"(?:[^!]+!)?([A-Za-z]{1,3})([1-9][0-9]{0,6}):([A-Za-z]{1,3})([1-9][0-9]{0,6})", value)
    if not match:
        raise HTTPException(422, 'Use a bounded A1 range such as Sheet1!A1:F50.')
    def col(s):
        n = 0
        for c in s.upper():
            n = n * 26 + ord(c) - 64
        return n
    c1, r1, c2, r2 = match.groups()
    height, width = int(r2) - int(r1) + 1, col(c2) - col(c1) + 1
    if not 1 <= height <= 200 or not 1 <= width <= 30:
        raise HTTPException(422, 'Choose up to 200 rows and 30 columns.')
    return value, height, width


def read(name, a):
    from mini.tools import text
    if name == 'google.drive.search':
        query = text(a.get('query'), 200).replace('\\', '\\\\').replace("'", "\\'")
        return call('drive', '/files', params={
            'q': "trashed = false and name contains '" + query + "'",
            'pageSize': 30,
            'fields': 'nextPageToken,files(id,name,mimeType,webViewLink,modifiedTime,size)',
        })
    if name == 'google.drive.read':
        fid = file_id(a.get('id'))
        meta = call('drive', '/files/' + fid, params={
            'fields': 'id,name,mimeType,webViewLink,modifiedTime,size',
        })
        mime = meta.get('mimeType', '')
        if mime in EXPORTABLE_GOOGLE_MIMES:
            export_mime, max_chars = EXPORTABLE_GOOGLE_MIMES[mime]
            body_text, truncated = call_raw_text(
                'drive', '/files/' + fid + '/export',
                params={'mimeType': export_mime}, max_chars=max_chars,
            )
            return {**meta, 'content': body_text, 'truncated': truncated}
        if any(mime.startswith(prefix) for prefix in TEXT_MIME_PREFIXES):
            size = int(meta.get('size') or 0)
            if size > 500_000:
                raise HTTPException(413, 'Drive text file exceeds 500 KB limit.')
            body_text, truncated = call_raw_text(
                'drive', '/files/' + fid,
                params={'alt': 'media'}, max_chars=40_000,
            )
            return {**meta, 'content': body_text, 'truncated': truncated}
        return {**meta, 'note': 'Metadata only; binary Drive files are not decoded into text. Use google.docs.read or google.sheets.read for native Google files.'}
    if name == 'google.docs.read':
        return call('docs', '/documents/' + file_id(a.get('id')), params={'includeTabsContent': 'true'})
    if name == 'google.sheets.read':
        target, _, _ = bounded_range(a.get('range'))
        return call('sheets', '/spreadsheets/' + file_id(a.get('id')) + '/values/' + quote(target, safe=''))
    if name == 'google.contacts.search':
        query = text(a.get('query'), 200)
        res = call('people', '/people:searchContacts', params={
            'query': query,
            'readMask': 'names,emailAddresses,phoneNumbers,organizations',
            'pageSize': 20,
        })
        contacts = []
        for item in res.get('results', [])[:20]:
            person = item.get('person', {})
            names = [n.get('displayName') for n in person.get('names', []) if n.get('displayName')]
            emails = [e.get('value') for e in person.get('emailAddresses', []) if e.get('value')]
            phones = [p.get('value') for p in person.get('phoneNumbers', []) if p.get('value')]
            orgs = [o.get('name') for o in person.get('organizations', []) if o.get('name')]
            contacts.append({
                'resourceName': person.get('resourceName', ''),
                'name': names[0] if names else '',
                'emails': emails[:5],
                'phones': phones[:5],
                'organizations': orgs[:3],
            })
        return {'contacts': contacts}
    if name == 'google.tasks.list':
        list_id = file_id(a['list_id']) if a.get('list_id') else '@default'
        res = call('tasks', f'/lists/{quote(list_id, safe="@")}/tasks', params={
            'maxResults': 50,
            'showCompleted': 'true' if str(a.get('include_completed', '')).lower() in ('true', '1', 'yes') else 'false',
        })
        items = [{
            'id': t.get('id'),
            'title': t.get('title', ''),
            'notes': t.get('notes', ''),
            'due': t.get('due'),
            'status': t.get('status'),
            'updated': t.get('updated'),
        } for t in res.get('items', [])[:50]]
        return {'list_id': list_id, 'tasks': items}
    raise HTTPException(422, 'Unknown Google read tool.')


def prepare(name, a):
    from mini.tools import text, date
    clean = {}
    if name in ('google.docs.create', 'google.sheets.create', 'google.tasks.create'):
        clean['title'] = text(a.get('title'), 200)
    if name in ('google.docs.create', 'google.docs.append'):
        clean['text'] = text(a.get('text'), 20000)
    if name in ('google.sheets.create', 'google.sheets.write'):
        clean['rows'] = rows(a.get('rows'))
    if name == 'google.docs.append':
        clean['id'] = file_id(a.get('id'))
        original = call('docs', '/documents/' + clean['id'])
        clean['revision'] = original['revisionId']
        clean['title'] = original.get('title', '')
    if name == 'google.sheets.write':
        clean['id'] = file_id(a.get('id'))
        clean['range'], height, width = bounded_range(a.get('range'))
        if len(clean['rows']) != height or any(len(row) != width for row in clean['rows']):
            raise HTTPException(422, 'Provide exactly one value for every cell in the target range.')
        # Capture the exact current cells, and refuse approval if they changed.
        clean['before'] = read('google.sheets.read', clean)
    if name == 'google.tasks.create':
        clean['list_id'] = file_id(a['list_id']) if a.get('list_id') else '@default'
        if a.get('notes'):
            clean['notes'] = text(a.get('notes'), 4000)
        if a.get('due'):
            clean['due'] = date(a.get('due')).isoformat()
    if name == 'google.tasks.complete':
        clean['list_id'] = file_id(a['list_id']) if a.get('list_id') else '@default'
        clean['id'] = file_id(a.get('id'))
        existing = call('tasks', f"/lists/{quote(clean['list_id'], safe='@')}/tasks/{clean['id']}")
        clean['title'] = existing.get('title', '')
    return clean, {
        'changes': clean,
        'note': 'Changes Google account data after approval. Sheet values are literal text (RAW). Creation can leave an empty file if a later content request fails; inspect Google before retrying.',
    }


def write(name, a):
    if name == 'google.docs.create':
        doc = call('docs', '/documents', 'POST', {'title': a['title']})
        doc_id = file_id(doc['documentId'])
        call('docs', '/documents/' + doc_id + ':batchUpdate', 'POST',
             {'requests': [{'insertText': {'endOfSegmentLocation': {}, 'text': a['text']}}]})
        return {'id': doc_id, 'url': 'https://docs.google.com/document/d/' + doc_id + '/edit'}
    if name == 'google.docs.append':
        return call('docs', '/documents/' + a['id'] + ':batchUpdate', 'POST',
                    {'writeControl': {'requiredRevisionId': a['revision']},
                     'requests': [{'insertText': {'endOfSegmentLocation': {}, 'text': '\n' + a['text']}}]})
    if name == 'google.sheets.create':
        cells = [[{'userEnteredValue': ({'boolValue': cell} if type(cell) is bool else
                  {'numberValue': cell} if type(cell) in (int, float) else {'stringValue': '' if cell is None else str(cell)})}
                  for cell in row] for row in a['rows']]
        return call('sheets', '/spreadsheets', 'POST',
                    {'properties': {'title': a['title']}, 'sheets': [{'properties': {'title': 'Sheet1'},
                     'data': [{'rowData': [{'values': row} for row in cells]}]}]})
    if name == 'google.sheets.write':
        current = read('google.sheets.read', a)
        if current != a['before']:
            raise HTTPException(409, 'Sheet cells changed since the preview. Prepare the edit again.')
        return call('sheets', '/spreadsheets/' + a['id'] + '/values/' + quote(a['range'], safe=''),
                    'PUT', {'values': a['rows']}, {'valueInputOption': 'RAW'})
    if name == 'google.tasks.create':
        body = {'title': a['title']}
        if a.get('notes'):
            body['notes'] = a['notes']
        if a.get('due'):
            body['due'] = a['due']
        return call('tasks', f"/lists/{quote(a.get('list_id', '@default'), safe='@')}/tasks", 'POST', body)
    if name == 'google.tasks.complete':
        return call('tasks', f"/lists/{quote(a.get('list_id', '@default'), safe='@')}/tasks/{a['id']}",
                    'PATCH', {'id': a['id'], 'status': 'completed'})
    raise HTTPException(422, 'Unknown Google write tool.')
