# Connect Google Workspace & Gmail to ORA

Open ORA on the web, then **Connections → Google Workspace → Connect Google**. Sign in to your Google account, grant the requested services, return to ORA and refresh status. One sign-in connects **Gmail, Google Drive, Google Docs, Google Sheets, Google Calendar, Google Contacts, and Google Tasks** across both the web app and paired Android phones—no manual `GOOGLE_REFRESH_TOKEN` or new APK is required.

## One-time owner setup

1. In https://console.cloud.google.com/ select or create a project.
2. Under **APIs & Services → Library**, enable:
   - **Gmail API**
   - **Google Drive API**
   - **Google Docs API**
   - **Google Sheets API**
   - **Google Calendar API**
   - **People API** (for Google Contacts search)
   - **Google Tasks API**
3. In **Google Auth Platform**, configure Branding, Audience and Data Access. For a personal account, select **External** and add your own Google email as a test user while Testing. Add the scopes listed below. Google may require verification before broader public use; Gmail and Drive read access include restricted scopes.
4. Under Clients, create an OAuth client of type **Web application**. Set its authorized redirect URI to your actual Render backend URL plus `/api/v2/google/callback` (for example `https://ora-oovf.onrender.com/api/v2/google/callback`). Confirm the backend URL in Render before saving. This is a backend callback, not the Vercel frontend URL.
5. Set these private environment variables on the Render backend:

   - `GOOGLE_CLIENT_ID`: the web OAuth client ID.
   - `GOOGLE_CLIENT_SECRET`: the web OAuth client secret.
   - `GOOGLE_REDIRECT_URI`: exactly the authorized redirect URI above.
   - `ORA_GOOGLE_TOKEN_KEY`: a Fernet encryption key. Generate once using `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` in an environment with cryptography installed. Keep it stable and private. Changing it requires reconnecting Google.
   - Optional `ORA_GOOGLE_SCOPES`: space- or comma-separated list of Google OAuth scopes if you want to request only a subset of services instead of the full suite.

6. Redeploy the backend, then connect from ORA's web owner session. Do not put these secrets in Vercel frontend variables, the APK, GitHub source, chat, or screenshots.

The Connections page reads the backend's own readiness report, so it tells you which of these four settings is still missing or invalid instead of a single generic note. It also prints the redirect URI the backend expects for your deployment; copy that value into the Google client rather than typing it, and confirm the host is the Render service. Surrounding whitespace and one accidental trailing slash are trimmed, because Google compares the redirect URI exactly.

The OAuth refresh token is obtained automatically and encrypted in the existing workspace database. Ensure Render's existing `DATABASE_URL` is configured for durable storage. No `GOOGLE_REFRESH_TOKEN` is needed for this flow. Legacy Gmail uses its separate environment-token integration and is not included in this consent flow. Calendar now uses the new Workspace connection rather than the legacy manual token.
The OAuth refresh token is obtained automatically and encrypted in the existing workspace database. Ensure Render's existing `DATABASE_URL` is configured for durable storage. No `GOOGLE_REFRESH_TOKEN` is needed (though `GOOGLE_REFRESH_TOKEN` remains supported as an optional legacy fallback for Gmail if already configured).

## Permissions and limits

Default unified scopes (`backend/mini/google_workspace.py`):

- `https://www.googleapis.com/auth/userinfo.email`
- `https://www.googleapis.com/auth/calendar.readonly`
- `https://www.googleapis.com/auth/calendar.events`
- `https://www.googleapis.com/auth/drive.readonly`
- `https://www.googleapis.com/auth/documents`
- `https://www.googleapis.com/auth/spreadsheets`
- `https://www.googleapis.com/auth/gmail.readonly`
- `https://www.googleapis.com/auth/gmail.compose`
- `https://www.googleapis.com/auth/gmail.send`
- `https://www.googleapis.com/auth/contacts.readonly`
- `https://www.googleapis.com/auth/tasks`

If an earlier connection was made before Gmail, Contacts, or Tasks scopes were added, existing Drive/Docs/Sheets/Calendar tools continue working and ORA's Connections screen displays `Reconnect Google` so you can grant the new scopes whenever ready.

Google's External Testing refresh tokens generally expire after seven days for these scopes. Reconnect when required, or configure the production consent application according to Google's verification requirements.

## Available tools

- Calendar: list events, find free time, propose a new event.
- Drive: search file names and return IDs and links.
- Docs: read, create, and append text. Existing-document appends use Google's revision check.
- Sheets: read bounded A1 ranges, create spreadsheets, and overwrite an explicit range after preview. Use up to 200 rows × 30 columns. All cell inputs are literal values, not formulas. Edits compare the current cells against the preview before writing; Google Sheets does not provide an atomic compare-and-swap here, so avoid concurrent edits during approval.

Use Tools & activity for exact previews and approvals. A file-creation request may leave an empty Doc if its subsequent text insertion fails; check Google before retrying. ORA does not automatically retry ambiguous writes. Reconnecting or disconnecting invalidates previously prepared Google write approvals.

Disconnect removes ORA's stored credentials and attempts to revoke access at Google. It does not delete files, events, or previously saved chat/tool results. If revocation cannot reach Google, remove ORA from https://myaccount.google.com/connections as well.

## If Connect Google stays disabled

Open **Connections → Google Workspace** and read the checklist. Each row is one backend setting, marked _Ready_, _Missing on the backend_, or _Set, but not valid_:

- **Missing on the backend** — the variable was not saved on the Render service that serves the API, or the service has not redeployed since. Saving an environment variable, then **Manual Deploy → Deploy latest commit**, is what makes it visible to the running container. Vercel variables do not reach the backend.
- **`GOOGLE_REDIRECT_URI` set, but not valid** — it must be `https://` and end at exactly `/api/v2/google/callback` with no query string. A Vercel address, a port, or an extra path segment is rejected here rather than failing later on Google's error page.
- **`ORA_GOOGLE_TOKEN_KEY` set, but not valid** — the value must be the whole Fernet key, not the `b'...'` repr, a password, or a truncated copy. Regenerate it only if it was never used; replacing a working key requires reconnecting Google.
- **Ready, but Google still refuses** — check the client's authorized redirect URI matches the printed value character for character, then reconnect. `redirect_uri_mismatch` comes from Google, not ORA.

Once status shows **Connected**, press **Test connection**. It refreshes the stored token, reads the account email, then sends one cheap read-only request to each of the Calendar, Drive, Docs and Sheets APIs. The result proves the saved authorization still works and shows which Cloud APIs are enabled, so a forgotten enable step surfaces here instead of in the middle of a task. Reconnect whenever Google revokes the grant or a Testing-mode refresh token expires.

## Verification
- **Gmail:** search messages (`email.search`), read plain-text bodies (`email.read`), prepare drafts (`email.draft`), and send approved emails (`email.send`). Draft creation and sending require explicit approval with recipient, subject, and body shown.
- **Drive:** search file names (`google.drive.search`) and read file metadata/text or exported Doc/Sheet/Slide content (`google.drive.read`).
- **Docs:** read (`google.docs.read`), create (`google.docs.create`), and append text (`google.docs.append` with Google revision checks).
- **Sheets:** read bounded A1 ranges (`google.sheets.read`), create spreadsheets (`google.sheets.create`), and overwrite an explicit range after preview (`google.sheets.write`, up to 200 rows × 30 columns, literal values).
- **Calendar:** list events (`calendar.list`), find free time (`calendar.free`), and propose creating (`calendar.create`), updating (`calendar.update`), or deleting (`calendar.delete`) primary calendar events.
- **Contacts:** search Google Contacts by name, email, or phone (`google.contacts.search`).
- **Google Tasks:** list tasks (`google.tasks.list`), propose new tasks (`google.tasks.create`), and complete tasks after review (`google.tasks.complete`).

Use **Tools & activity** for exact previews and approvals. Reconnecting or disconnecting invalidates previously prepared Google write approvals so stale actions never run against a different Google account.

Disconnect removes ORA's stored credentials and attempts to revoke access at Google. It does not delete emails, files, tasks, or calendar events. If revocation cannot reach Google, remove ORA from https://myaccount.google.com/connections as well.
