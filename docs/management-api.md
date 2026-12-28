# Private management API

Server uses the same bot core and settings as Desktop. Its optional private HTTP
listener serves the browser panel and a JSON API for one administrator.

For ordinary use, start with [Browser panel](#browser-panel) and
[Twitch setup](twitch-setup.md#server-browser-setup). The remaining sections are the
administrator/API reference: keep the authentication, proxy and request limits intact.

## Enable private access

The API can start with a fresh, unconfigured profile. It is disabled by default.
Enable it with `--management-api`; the
default bind is `127.0.0.1:8765`. Supply `HEETKIT_MANAGEMENT_TOKEN_FILE` pointing to
a private ASCII file, or `HEETKIT_MANAGEMENT_TOKEN` through a private service
environment. Providing both fails. Files must be regular, at most 1 KiB, and contain
43–128 URL-safe characters with an optional trailing newline. Generate the value
from at least 32 random bytes. There is no default token, token in a URL/CLI option,
public registration or cookie authentication. Setup requires authentication from
the first request, including on a fresh installation.

For example, on Linux, create a new file outside the checkout without printing
its contents or placing the secret in shell history:

```bash
install -d -m 700 "$HOME/.config/heetkit-secrets"
python - <<'PY'
import os, secrets
from pathlib import Path
path = Path.home() / ".config/heetkit-secrets/management_token"
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="ascii") as output:
    output.write(secrets.token_urlsafe(32) + "\n")
PY
export HEETKIT_MANAGEMENT_TOKEN_FILE="$HOME/.config/heetkit-secrets/management_token"
python -m app.headless --data-dir /absolute/private/profile --management-api
```

On Windows, create the secret file under a private directory with owner-only ACLs
and set the same environment variable to its absolute path. The token grants full
management authority. Protect it like the profile's other secrets. Rotate it by
replacing the private file and restarting the process; existing values remain in
memory until restart. No token content is exported to the environment from a file.

`--management-host` accepts a literal loopback or private bind IP;
`--management-port` sets port 1–65535. Outside HTTPS proxy mode, an explicit
all-interface bind additionally requires `--management-allowed-host IP:port`, an
exact trusted HTTP Host authority. Loopback's default Host allowlist accepts its
configured IP and `localhost`, with the configured port. Forwarding headers are
rejected outside explicitly configured proxy mode. IPv6 authorities use `[address]:port`.
For a different local IPv4 loopback, pass `--management-host 127.0.0.2` and open
`http://127.0.0.2:8765/`. HTTP browser access recognizes IPv4 loopback addresses
in `127.0.0.0/8`, `localhost` and IPv6 `::1`, but still requires an exact allowed
Host and matching Origin, including the published port.

Keep this service on loopback or an explicitly trusted private interface. Do not
publish it to the internet. HTTP carries the bearer token in each request: use an
SSH tunnel or a protected private network when accessing another machine. This
feature does not provision TLS, tunnels, proxies, cloud resources or firewall rules.

## Local Twitch callback

Local Server authorization returns to `http://localhost:8765/oauth/callback` by
default, on the existing management listener. Register that **exact URL** in the
Twitch Developer Console and start a new Connect Twitch attempt after changing it.
Use the callback displayed in Settings when the management/published port differs.
Twitch's [Authorization Code Grant](https://dev.twitch.tv/docs/authentication/getting-tokens-oauth/#authorization-code-grant-flow)
supports localhost HTTP callbacks; the registered URL, authorization request and
server-side code exchange must match, including port and path. Keep Desktop's
`http://localhost:4343/oauth/callback` registration if you also use Desktop.
Server no longer sends authorization to that Desktop listener.

With the default Docker management overlay, Twitch redirects the browser to the
already published loopback port; no second listener or port publication is needed.
Keep the initiating Settings tab signed in. The callback validates its pending state,
exchanges the code and persists verified authorization on the server, then redirects
to an inert `/oauth/result` page. Settings reports success/failure automatically.
Only these two routes accept the exact `localhost:published-port` callback authority
when the management Host is an explicit `127.0.0.1:published-port`; this does not
add localhost to the API's Host allowlist. Existing Host/Origin/proxy checks remain.

Automatic localhost callbacks apply to `127.0.0.1` or `::1` access, including an SSH
tunnel on the displayed port. An alternate loopback such as `127.0.0.2` does not
necessarily receive localhost traffic. Those configurations retain authenticated
paste completion using the displayed localhost callback **on the management port**:
copy the full error-page URL into the initiating Settings tab within five minutes.
Keep other HeetKit instances on that callback port stopped. For automatic completion,
use the default loopback binding or configure private remote HTTPS below. Never
publish port 4343 or a public listener to repair a Server callback.

### Twitch authorization diagnostics

If Twitch returns a code and Settings reports a failed attempt, inspect the private
Server stderr/container logs. Each failure identifies the operation, exception class
and an HTTP status (or `none` when unavailable), for example:

```text
Server Twitch OAuth failed operation=user_lookup exception=HTTPException http_status=403
```

| Operation | Meaning |
| --- | --- |
| `callback_response`, `client_create` | Denial/invalid code, or temporary client construction |
| `code_exchange` | Server exchanged the authorization code with Twitch |
| `token_registration` | TwitchIO registered, validated or refreshed the user token |
| `account_verification` | Application, bot ID/login and required scopes were checked |
| `user_lookup`, `target_verification` | Authenticated Twitch user lookup, then bot/channel identity matching |
| `session_validation` | Initiating session and attempt were checked again before saving |
| `token_persistence` | Atomic private token-cache write |
| `client_cleanup` | Temporary HTTP client/token-validation task cleanup |
| `runtime_reconciliation` | Runtime connection status was reconciled after cleanup |

An accepted callback is distinct from a successful exchange, lookup or save. Use
the failing operation to investigate; a later-stage failure does not by itself mean
the registered redirect or credentials are wrong. Cleanup failures are recorded
separately when another operation already failed. The normal browser log feed
uses an allowlisted activity projection; callback diagnostics remain in private Server logs.
No exception text, traceback, response body, code, token, secret or callback query
is logged. Failed attempts consume their state; start a new Connect Twitch attempt
after addressing the identified failure rather than replaying a callback URL.

## Private remote HTTPS

The preferred Linux server reference uses host-side **Tailscale Serve**, providing
HTTPS to authorized devices on the tailnet. Use Serve, not public Funnel. Install
and authenticate Tailscale on the host and browsing devices, enable tailnet HTTPS,
and restrict access to the intended administrator through tailnet policy. See the
[Serve command](https://tailscale.com/docs/reference/tailscale-cli/serve).
HeetKit still requires its management token; Tailscale identity grants no API authority.

First create the private secret directory, two provider secret files (empty is
valid for browser setup), and random management token as described in
[Docker preparation](docker.md#prepare-private-storage-and-authorization) and above.
Keep the parent directory mode 700 and the three mounted files readable by UID
10001 (mode 444 under that parent). No profile import is needed for a fresh server.
From a Linux checkout with Docker Engine/Compose and Tailscale already installed:

```bash
export HEETKIT_SECRETS_DIR="$HOME/.config/heetkit-secrets"
export HEETKIT_MANAGEMENT_ORIGIN=https://server.example-tailnet.ts.net
export HEETKIT_TWITCH_REDIRECT_URI="$HEETKIT_MANAGEMENT_ORIGIN/oauth/callback"
docker compose -f compose.yaml -f compose.remote.yaml up -d --build
sudo tailscale serve --bg http://127.0.0.1:8765
tailscale serve status
```

Replace the example hostname with the exact HTTPS name reported by your host's
Tailscale configuration. Open that HTTPS origin from an authorized tailnet device
(including a phone), sign in with the privately retrieved management token, and
follow [Server setup](twitch-setup.md#server-browser-setup). Keep these non-secret
variables set for subsequent Compose operations. This overlay uses **Linux host
networking** so the application binds only host `127.0.0.1:8765` and sees Serve's
actual socket peer as `127.0.0.1`. It adds no published ports, DNS, certificates or
cloud resources. Do not combine it with `compose.management.yaml`; that separate
bridge-network overlay remains the Docker Desktop/local/SSH option. Base profile,
UID, read-only filesystem, secrets and restart protections remain in use. Verify
the listener with `ss -ltn` on the host. Reserve this port for this one instance.

For source/service installations the equivalent options are:

```bash
python -m app.headless --data-dir /absolute/private/profile --management-api \
  --management-host 127.0.0.1 \
  --management-trusted-origin https://server.example-tailnet.ts.net \
  --management-trusted-proxy 127.0.0.1 \
  --twitch-redirect-uri https://server.example-tailnet.ts.net/oauth/callback
```

The origin is an exact lowercase ASCII DNS HTTPS origin with no trailing slash,
path, credentials, query or fragment. Wildcards, DNS suffixes and IP origins are
refused. Omit default port 443; an explicit other port is part of both Host and
Origin. Proxy mode replaces `--management-allowed-host` and accepts only that
external Host and Origin. `--management-trusted-proxy` accepts repeatable exact
socket IPs, never networks; there is no default trust. The listener requires that
peer and exactly one `X-Forwarded-Proto: https`. Preserve the original Host and
Origin; overwrite `X-Forwarded-Host` with that same external authority if supplied,
and overwrite `X-Forwarded-For` with one client IP if supplied. Multiple values,
chains, mismatches, `Forwarded` and other `X-Forwarded-*` fields are rejected.
These values never select a redirect or grant authentication. Tailscale Serve
[preserves Host and replaces these headers](https://github.com/tailscale/tailscale/blob/main/ipn/ipnlocal/serve.go).
Local processes sharing the trusted proxy's socket IP are inside this boundary;
use a controlled host and prevent direct access to the backend from other networks.

Another HTTPS reverse proxy, including an intentionally public one, is optional
and must meet the same header/peer contract, enforce its own TLS/access policy,
and keep the backend private. Never enable public access merely to make Twitch's
redirect reachable: the **browser**, connected to Tailscale, follows that redirect.
Configure proxy access/error logging to omit callback query strings and sensitive
headers; do not log full request URLs. HeetKit disables HTTP access logs and
returns no-referrer/no-store responses. It cannot erase provider/browser/proxy
history: a code reaches the browser in the initial redirect before the fixed clean
redirect to `/oauth/result`. Do not share or bookmark callback URLs.

Incorrect Host/Origin, missing HTTPS forwarding or an unexpected peer returns a
fixed 403 diagnostic. If the callback is inaccessible, check tailnet connectivity,
Serve status, the host loopback listener and the exact registered redirect. If
Twitch rejects the redirect, register precisely the URL displayed in Settings,
including scheme, hostname, optional port and `/oauth/callback`. The application
can validate configuration syntax, but cannot verify your Twitch registration or
external reachability without a real browser/provider test.

For SSH fallback use the local management overlay and the tunnel below. Its
default localhost callback uses the same forwarded management port and completes
automatically; alternate loopbacks retain the paste procedure described above.
The tunnel does not turn localhost into the configured remote HTTPS name.
To retain automatic HTTPS callbacks the
browser must still reach the exact registered HTTPS origin through a correctly
configured trusted proxy. Choose one access configuration and restart to change it.
Closing the management browser or leaving Tailscale does not disconnect chat.
An unfinished OAuth attempt expires after five minutes even without browser polling.
Actual VM provisioning, monitoring, live migration and account acceptance are
separate operator-controlled deployment work.

## Browser panel

Open the local panel after enabling management. Source installs need `npm ci` and
`npm run build` in `frontend/`; Docker compiles the same UI during its image build.
Missing assets return a safe 503 without disabling the API.

Sign in with the management token. The panel exchanges it for a session token and
never stores the management token. By default the session lives in this tab's
`sessionStorage`: it survives reload, ends when the tab closes or after one hour, and a
restart invalidates it. **Remember me on this device** keeps it in `localStorage`
instead: it lasts 7 days after the last use (renewed at most once a day), survives
restarts and is shared by this browser's tabs for the same origin. **Sign out on all
devices** revokes the other sessions and signs out this device; replacing the management
token invalidates all remembered sessions. At most eight sessions exist. A new sign-in
is refused until an active session ends, while expired sessions are removed. Session
tokens never enter URLs or cookies.
Sign out clears local drafts immediately and revokes the server session when reachable.

Use loopback HTTP (or an SSH tunnel), or the explicitly configured private HTTPS
proxy. Private-LAN plain HTTP cannot sign in. The page calls only its own origin;
there is no CORS access. Keep management private and retain exact Host/proxy checks.
Cookies from other services are ignored and never authenticate HeetKit requests.

The panel shares Desktop's Commands, filters/tester, AI/Playground, Analytics, Logs
and settings operations. Apply is session-only; Save persists. Stopping the bot does
not close management. Native folders/tray/update actions remain Desktop-only.

[Server Twitch setup](twitch-setup.md#server-browser-setup) supports first-run consent,
private credential changes and saved channels. Saving a preset does not switch the
active channel; explicit Switch stops the old session and preserves authorization
and operation mode. [Configuration transfer](data-and-privacy.md#portable-configuration-transfer)
previews changes before import and excludes credentials, history and deployment policy.

Status/AI poll every five seconds; Logs polls only while open. Hidden tabs pause
polling. Requests do not overlap within a polling loop. A 401 returns to sign-in;
failed mutations are never automatically retried.

## Docker opt-in

The default Compose file still publishes no ports. Create the normal Twitch/Gemini
secret files (leave both empty for browser-managed setup), then create
`management_token` in `HEETKIT_SECRETS_DIR` as
above. Follow [Docker secret file permissions](docker.md#prepare-private-storage-and-authorization):
the private parent stays mode 700; make the mounted token file readable by UID
10001 (mode 444 under that private parent is sufficient for native Compose).

```bash
chmod 444 "$HEETKIT_SECRETS_DIR/management_token"
docker compose -f compose.yaml -f compose.management.yaml up -d --build
```

The overlay mounts that one additional secret, enables the API inside the
container and defaults to **only host loopback** `127.0.0.1:8765`. Set the optional
`HEETKIT_MANAGEMENT_LOOPBACK` to another literal IPv4 loopback address to change
both Docker's published address and the API's exact accepted Host together:

```bash
export HEETKIT_MANAGEMENT_LOOPBACK=127.0.0.2
docker compose -f compose.yaml -f compose.management.yaml up -d --build
```

Open `http://127.0.0.2:8765/` in that example. Keep the variable set for subsequent
Compose operations. Use only a loopback IP here; never set `0.0.0.0` or a public/LAN
address. Alternative loopback publication depends on the host OS and Docker Desktop
networking. Verify the page is reachable on your host. If the alternative binding
fails, retain the supported default by running `unset HEETKIT_MANAGEMENT_LOOPBACK`
and recreating with both Compose files, then open `http://127.0.0.1:8765/`.
PowerShell uses `$env:HEETKIT_MANAGEMENT_LOOPBACK = '127.0.0.2'` to select it and
`Remove-Item Env:HEETKIT_MANAGEMENT_LOOPBACK` to return to the default.

SSH access uses the same exact browser authority, without trusting forwarded headers.
For the default on both machines, run
`ssh -N -L 127.0.0.1:8765:127.0.0.1:8765 user@server` and open
`http://127.0.0.1:8765/` locally. For an alternative address, use that same address
for the local tunnel bind, server-side destination and configured allowed Host.
Keep tunnels bound to loopback; there is no need for a public management listener.
Container root/filesystem/UID, capability, profile-volume and restart protections stay in
the base Compose configuration. Use both Compose files for subsequent operations
on this configuration. Removing the overlay and recreating the container disables
HTTP access. No live profile migration is performed by enabling the API.

## Requests and operations

Every JSON route requires `Authorization: Bearer <private token or session token>`.
The optional GET `/oauth/callback` is the sole exception: it accepts only a pending,
single-use state belonging to a still-authorized initiating session, exchanges the
code on the server and redirects to the fixed `/oauth/result` page. It grants no
management session. Cross-site navigation is allowed for that callback and its
fixed inert result page; management/assets retain the same-origin checks below.
Requests must use the
exact path without query parameters, JSON objects for POST, and an explicit
Content-Length. JSON duplicate keys, non-finite values, compressed/chunked bodies,
unknown operation arguments and invalid domain settings are rejected. GET has no
body. Cross-origin/same-site browser requests and preflights are rejected;
an exact trusted same-origin browser request is allowed, with unrelated cookies
ignored. A cookie alone cannot authorize reads, login or mutations. No CORS policy or cookie
is issued. Public static assets carry no configuration or credentials, refuse
cross-site loading, and use a restrictive content security policy. Only the entry
page, icon and named compiled JS/CSS and bundled font (`.woff2`) assets can be served;
profiles, source maps and arbitrary paths are excluded. Assets are limited to 4 MiB each.
Compiled assets are named by content hash, so the browser may cache them; JS/CSS are
sent compressed (fonts already are). The entry page and every API response stay
`no-store` and uncompressed. Each panel page is its own compiled file, loaded the first
time the page opens; if a panel left open across an update cannot load a page, it
offers to reload.

Authenticated requests are limited to 120 per minute for each session (and for the
management token itself) and 600 per minute for all of them together, at most 16 at
a time. A visible Dashboard tab uses about 40 per minute, so several open tabs or
devices do not slow each other down. Over the limit the API answers 429
`management_request_limit_reached`. Unauthenticated and asset requests have their
own separate 120-per-minute limits.

This native Python example reads the private token into memory and does not print
it. It also avoids environment-configured HTTP proxies:

```python
import json, os
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler

token = Path(os.environ["HEETKIT_MANAGEMENT_TOKEN_FILE"]).read_text(encoding="ascii").strip()
client = build_opener(ProxyHandler({}))

def request(name, payload=None):
    data = json.dumps(payload or {}).encode("utf-8")
    req = Request("http://127.0.0.1:8765/v1/ops/" + name, data=data,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with client.open(req, timeout=30) as response:
        return json.load(response)

print(request("get_app_status"))
print(request("set_ai_memory_enabled", {"enabled": False}))
print(request("stop_bot", {}))  # API stays available; profile stays locked
print(request("start_bot", {}))
```

All panel operations use `POST /v1/ops/<name>` with a JSON object. Unknown names
return 404 and unknown arguments return 400. Writes persist and apply immediately
unless noted. Sessions use `POST /v1/session`, `GET /v1/session`, `POST /v1/session/logout` and
`POST /v1/session/logout_all`. The administrator creates a session with `{}` (one hour)
or `{"remember": true}` (7 days, sliding); `GET` returns the session's remaining
`expires_in`. Both logout endpoints accept `{}`. Logout revokes the current session.
`logout_all` revokes every session for the caller's identity, including the current session.

Channel editors receive `command_set` with their data. Send that same string as
`expected_command_set` when applying, saving, deleting, enabling or resetting commands
(including Ask), reactions, announcements, filters, auto-replies, command restrictions,
reply intervals, cooldown priorities or the user whitelist. A missing or invalid key returns HTTP 400.
If the loaded set changed, the operation returns `management.command_set_changed`
before writing. Keep the draft and switch back to its channel before retrying.
Copy uses the confirmed `source` and `target` keys.

| Operation | Arguments | Notes |
|---|---|---|
| `lookup_twitch_user_ids` | `client_id`, `logins` (1-2 logins) | returns `user_ids` (login -> numeric ID; unknown logins left out) through an in-memory app token of that Client ID and the saved secret; Desktop has the same operation |
| `save_twitch_preset` | `preset_id` (`null` creates), `display_name`, `channel`, `channel_user_id` | stores a unique named target without applying it |
| `delete_twitch_preset` | `preset_id` | deletes the preset without changing target or connectivity |
| `switch_server_twitch_preset` | `preset_id` | explicitly applies the stored target through controlled shutdown and mode reconciliation, retaining bot credentials and OAuth |
| `start_ai_playground` | `prompt` | starts one isolated test and returns `request_id`, `status: pending`; may consume real provider quota |
| `get_analytics` | `days` = 1, 7, 30 or 60 UTC calendar days (default 7) | configured-channel totals, daily series/coverage, command/provider breakdowns, current retained-user snapshot, collection metadata and `count_chat_messages`; Playground excluded |
| `get_leaderboards` | `{}` | returns the active channel’s monthly and current/last stream rankings together, with period, coverage, settings and `counting_enabled`. Uses the configured channel when disconnected. |
| `save_leaderboard_settings` | `channel_id`, `exclusions` (up to 50 bot logins). The channel must match the current leaderboard view. Monthly rollover uses UTC. | ? |
| `configure_leaderboard_counting` | `enabled` boolean | immediately saves the profile-wide chat message counting setting. Independent of aggregate analytics collection. |
| `configure_analytics`, `reset_analytics` | `enabled` boolean persists collection preference | reset requires `confirmed: true` and clears all profile aggregates including pending updates |
| `get_ai_memory_limits`, `save_ai_memory_limits` | Read returns `stored`, `context` | save requires integer `stored` 1–500 and `context` 1–50, no greater than stored; shared transactional prune/persist on both hosts |
| `get_ai_playground_result`, `cancel_ai_playground` | `request_id` | inspect/cancel only the initiating bearer's current test; completed results include safe `generation` provider/model/thinking/fallback/search metadata |
| `get_snapshot` | Combined `status` and `ai_status` for browser polling | ? |
| `get_management_setup`, `get_about_info` | Effective non-secret setup status (including fixed management/callback URLs, `authorization_mode` and this session's `authorization_attempt` with `authorization_expires_in` seconds while pending) / shared application metadata | ? |
| `update_server_twitch_settings` | `client_id`, `bot_username`, `bot_user_id`, `channel`, `channel_user_id` | save/apply after stopping the old session |
| `replace_credential` | `name` (`twitch_client_secret`, `gemini_api_key`, `deepseek_api_key` or `openai_api_key`), `value` | browser-managed credentials only |
| `remove_credential`, `test_credential` | `name` | remove the browser value / check the effective value against its provider |
| `begin_twitch_authorization` | `{}` | checks application credentials and returns Twitch's `url`, `expires_in` (300 seconds); the running bot and its saved authorization stay until Twitch returns a code |
| `complete_twitch_authorization` | `callback_url` | authenticated paste completion for this session and the fixed configured redirect, returning no tokens; stops the old session only to save the new authorization, and a failed exchange keeps the old one; default local and configured HTTPS modes complete through GET `/oauth/callback` |
| `cancel_twitch_authorization` | `{}` | cancels this session's pending attempt |
| `get_app_status` | Running, Twitch connection state, session uptime, account/channel and `operation` policy/monitor status | ? |
| `export_configuration` | optional `channel` (channel settings key; default: the loaded ones) and `sections` (list of `commands`, `triggers`, `announcements`, `filters`, `restrictions`, `limits`, `auto_replies`, `personalities`, `ai`; default: all) | returns `filename` and ZIP `archive_base64` |
| `preview_configuration_import` | `archive_base64` | validates ZIP and returns a ten-minute `preview_token`, source `application_version`, `format_version`, the loaded `channel`, `sections` the ZIP carries (with `channel: true` for channel sections) with counts/details, `effects` and `preserved` settings. Section names, `effects` and `preserved` are stable codes; a detail is either plain data (a name) or `{code, params}`, and the panel shows both in its UI language |
| `apply_configuration_import` | The same `archive_base64`, `preview_token` and `confirmed: true`; optional `sections` to apply (default: all in the ZIP) | saves/applies only after revalidation against the preview and unchanged destination |
| `get_auto_replies`, `save_auto_replies` | `{}` / `settings` object | returns the loaded `command_set`, `name` and [auto-reply settings](ai-setup.md#auto-replies-in-chat). Saves and applies immediately |
| `get_reply_interval`, `set_reply_interval` | `{}` / `seconds` (integer 0–60) | minimum pause between bot replies in the loaded channel settings; saves and applies at once |
| `start_bot`, `stop_bot` | `{}` | clear or save the manual stop (`paused`) and reconcile, `changed` and current `operation`; completion is asynchronous |
| `set_bot_mode` | `mode`: `always_on`, `stream_only`, `manual` or `disabled` | persist and reconcile without process restart |
| `get_commands` | Built-ins with stable `name` IDs, effective/default `primary_name` triggers, aliases, permissions, cooldowns, delivery and response pools | ? |
| `save_command_settings` | Stable `command_name` ID, `enabled`, `per_user_seconds`, `global_seconds`, `permission`. Optional `options` includes `primary_name`, `aliases`, `display_name`, `burst_interval_ms`, `burst_max_count` and `reactivate_removed` to explicitly enable a legacy removed command. | ? |
| `save_builtin_enabled` | Stable `command_name` and boolean `enabled`. Saves only the enabled state and clears legacy removal when enabling. A name conflict returns an error and leaves the command disabled. | ? |
| `reset_command_settings`, `remove_builtin_command`, `restore_builtin_command` | `command_name`. Reset accepts `preserve_enabled: true` to keep the enabled state. Factory administrative permission floors remain enforced. | ? |
| `apply_command_settings`, `reset_all_builtin_commands` | Apply uses the same settings as Save for the session. Reset all restores factory settings and responses and accepts `preserve_enabled: true` to keep each enabled state. | ? |
| `get_custom_commands` | Commands, allowed template variables and permissions. Optional `creation_order` orders entries created in the profile alongside chat reactions. | ? |
| `get_announcements`, `save_announcements` | Read: saved schedules plus transient `status` (`next_run_at`, `last_sent_at`, `last_outcome`, `eligible_messages`) and the list `revision`. Save: complete `announcements` list, at most 50; supply the returned `revision` to reject stale edits | each has UUID `id` (null/omitted for new rows), `name` (80 UTF-8 bytes), `enabled`, `messages` (1–30 single lines, 450 UTF-8 bytes each), `message_mode` (`single`/`random`), optional `delivery_mode` (`regular`/`highlighted`, defaults to `regular` for older clients/archives), `interval_seconds` (60–86400), `min_messages` (0–1000), `stream_availability` (`anytime`/`live_only`/`offline_only`). Saved edits restart full intervals; both hosts enforce announcement availability. Highlighted sends use the configured user token and channel accent; 401/403 produce `authorization_required`/`permission_denied`, without Regular fallback. Body limit: 768 KiB. See [announcements](commands.md#scheduled-announcements). |
| `save_custom_command` | `command` object in the existing command format: `name`, `enabled`, `responses`, `permission`, `per_user_seconds`, `global_seconds`, `aliases` | an existing `id` edits that command; existing optional response-mode/burst fields are supported |
| `delete_custom_command` | `identifier` (saved command ID) | ? |
| `get_ai_status` | AI availability, enablement, memory, model and active personality | ? |
| `set_ai_enabled`, `set_ai_memory_enabled` | Boolean `enabled` | ? |
| `get_ai_provider_settings` | Active `provider_id`, selected/fallback models, presets and credential status, no secret values | ? |
| `get_ai_setup`, `save_ai_setup` | Read: typed primary/fallback selections, connection status, documented capabilities, default shared instructions and retained restrictions. Save: `settings` containing `primary`, nullable `fallback` (each `provider`, `model`, `thinking`, `search`), `cross_provider_acknowledged`, `max_question_length` (1–4000), `max_answer_length` (1–450), nullable `shared_instructions` (empty is deliberate), and `provider_drafts`. Atomic non-secret save. `save_ai_shared_instructions` takes `text` and changes only the shared instructions | credential operations remain separate. Imported cross-provider routing requires a fresh acknowledgement. |
| `get_setup_guide`, `save_setup_guide` | Profile-local dismiss/resume and optional-AI skip preferences. Save requires boolean `dismissed`, `ai_skipped` | this does not configure or authorize Twitch. |
| `discover_ai_models` | Optional `provider` (otherwise active) | bounded discovery with that provider's configured key, returns `provider_id` and `models`. An empty list is valid; listing does not prove generation/tool access and never changes saved models |
| `save_ai_connection`, `remove_ai_connection` | Save: optional `connection_id` (omit to add), `provider` (`gemini`, `deepseek`, `openai`, `custom`) for a new one, `label` (40 characters), `api_key` (required for a new hosted provider, empty keeps the saved key), custom only `base_url` and `private_network`. Remove: `connection_id` | at most 20 providers; a key already used by another provider is refused (`ai_connections.duplicate_key`); `private_network` needs `HEETKIT_CUSTOM_AI_PRIVATE_NETWORKS=true` on Server and the [address rules](ai-setup.md#custom-server-addresses-and-private-networks) apply; a new custom host or port removes its key unless one is entered. Keys go to `auth/server_credentials.json` and appear only as status in `get_ai_setup` `providers`. Removing a provider used by the saved setup is allowed; its requests then report the provider as unavailable. `replace_credential` accepts only the fixed names, so it sets the key of the first provider of each type only |
| `get_ai_language_settings`, `update_ai_language_settings` | Update: `mode` (`auto` or `limited`), `allowed_languages` (codes), `fallback_language` | ? |
| `get_personalities` | Prompts, saved state, active personality and protected instructions | ? |
| `create_personality` | `name`, `prompt` | ? |
| `rename_personality` | `personality`, `name` | ? |
| `delete_personality`, `set_active_personality`, `reset_personality` | `personality` | ? |
| `save_personality` | `personality`, `prompt` | ? |
| `apply_personality` | `personality`, `prompt` | session-only |
| `save_profile_instructions`, `reset_profile_instructions` | `prompt` / `{}` | ? |
| `apply_profile_instructions` | `prompt` | session-only |
| `get_filters` | Active/saved word, phrase and pattern rules | ? |
| `save_filters` | `payload` object containing `words`, `phrases`, `patterns` lists | ? |
| `apply_filters` | Same as filters Save, session-only | ? |
| `test_filters` | `text`, `source` (`active` or `draft`), `payload` (`null` for active | filter object for draft) |
| `get_blocked_ai_users` | Compatibility view of migrated legacy AI rules | manage all access rules through `command-restrictions` |
| `block_ai_user` | `username` | legacy AI block, migrated at once into a visible channel `!ask` restriction; returns the compatibility view |
| `block_ai_user_only`, `unblock_ai_user` | Legacy `username` compatibility operations | creation migrates into visible channel AI restrictions |
| `get_command_restrictions` | Private authenticated list, configured numeric `channel_id`, and current stable command IDs/labels | ? |
| `get_cooldown_priority` | `{}` | Returns role settings, the loaded `command_set` and its `viewers` list of login labels. |
| `set_priority_viewers` | `viewers` (up to 1,000 logins), `expected_viewers` (last loaded list), `expected_command_set` | New logins require Twitch verification. Existing logins keep their verified IDs. A stale edit or unresolved login leaves the list unchanged. |
| `save_command_restriction` | `data`: `username`, `command_ids` (empty means all), `expires_at` (UTC-offset ISO date or null), `note` | optional `scope` (`channel` default or `global_ai`, which requires exactly `["ask"]`), optional `id` edits while preserving identity/scope; unresolved legacy edits retry verification |
| `remove_command_restriction` | `restriction_id` | immediate removal, with other rules/global AI blocks still effective |
| `get_opt_outs` | Optional `query` (stored username, up to 100 characters), `offset` (nonnegative integer), `limit` (1-100, default 50). Returns bounded `users`, `total`, `offset`, `limit` | each user has internal `twitch_user_id`, nullable stored `username` and nullable UTC `opted_out_at`. |
| `add_opt_out` | `username` | verifies identity and applies profile-wide deletion/suppression using the self-service operation. Repeated adds preserve the original timestamp. |
| `withdraw_opt_out` | `twitch_user_id`, `confirmed: true` | allows future storage without restoring history or permitting old in-flight work to save. |
| `get_message_triggers`, `save_message_triggers` | Read returns reactions in execution priority order and includes their `revision`. Optional `creation_order` is for the Commands display. Save accepts the complete `triggers` list with at most 100 unique IDs. Supply the returned `revision` to reject stale edits. | ? |
| `get_recent_logs` | Optional integer `after_id` (default 0), `limit` (1–200, default 100). With `after_id: 0`, optional `snapshot: true` uses the bounded retained window (up to 500 events and 1 MiB before projection). Returns allowlisted operator activity and `next_after_id`, which also advances across excluded entries. Authentication required. | ? |
| `get_recent_commands` | Returns up to five final command outcomes from the same retained activity, newest first. Each entry includes its UTC timestamp and command, without viewer identifiers or chat text. Authentication required. | ? |
| `get_diagnostics` | Process uptime, desired session state and settings/restart boundaries | ? |
When a rule fails validation, `save_filters` and `apply_filters` return HTTP 400
with `invalid_rule.category` and the zero-based `invalid_rule.index` in the
submitted list for that category.

Playground controls are ephemeral and return promptly; generation runs separately
from the serialized HTTP operation lock, with one slot per application and a 60-second
deadline. The same shared pipeline and applied/saved settings serve Desktop and Server.
There are no Twitch sends, viewer history/activity writes or command cooldowns.
Only the initiating bearer can inspect/cancel its current request. Browser logout or
session expiry revokes result access and requests cancellation immediately.
Expiry does not require another HTTP request. Direct administrator-bearer tests remain
owned by that bearer until replaced, explicitly logged out or shut down.

Leaving the AI page requests cancellation. Closing a browser tab without signing out
relies on the deadline or session expiry. Cancellation holds the slot until provider
cleanup finishes and rejects late output; shutdown revokes results and cancels work
before provider clients close. Results stay in process memory only and are replaced
by the next test or removed on session end. Provider error bodies, credentials, reasoning
and tool payloads are never returned. OpenAI also reports its effective response model and
bounded input/output token counts. Unavailable usage is null. `generation.search_enabled`
is the saved setting for the selected model, `search_requested` indicates that search
tools were offered, and `search_used` records provider evidence of tool use. Check `status`
to distinguish an answer from a search failure or an answer withheld for attribution.
OpenAI's inline citation URLs are clickable in the shared Playground. See
[AI Playground](ai-setup.md#test-locally-with-ai-playground) for quota, settings and attribution limits.

Each trigger has `id` (1–40 ASCII letters/digits/underscore/hyphen), boolean
`enabled` and `case_sensitive`, `match_mode` (`exact` or `contains`), `text`
(one nonempty line, at most 100 characters), `probability` (0–1),
`cooldown_seconds` (0–86400) and `responses` (1–10 nonempty single lines,
at most 450 UTF-8 bytes each). Reactions stay literal text; templates, expressions
and AI are not executed. Existing command templates use their fixed variable
allowlist and cannot run code. Filters retain their shared regex execution budget.

## Operation modes

The browser Dashboard selects a headless policy independently of the actual Twitch
connection state. The policy is stored as `app.startup.operation_mode` in the
profile `config/config.json`; the profile volume must be retained across
container/host restarts. Desktop continues to use its own auto-start preference.
Portable configuration import/export preserves the destination operation policy.

| Mode | Startup and controls |
| --- | --- |
| Always On | Connect on process start and retain TwitchIO's existing connection recovery. This is the default for profiles without a mode setting. |
| Stream Only | Start monitoring while chat is disconnected; connect on confirmed live status and disconnect on confirmed offline status. Monitoring runs without a browser. |
| Manual | Start stopped after every process restart. Start/Stop explicitly controls this process's session. |
| Disabled | Stay disconnected across restarts. Start is rejected until the mode changes. |

Stop saves a manual stop (`app.startup.paused`) in any mode and stops the session, so
a later stream change, mode change or process restart cannot undo an intentional stop.
The mode is kept. Start clears it: Manual connects, Always On reconnects and Stream
Only resumes waiting for a confirmed live stream. Start is rejected in Disabled.
Entering Manual or Disabled stops the current session; entering Always On requests
connection. Entering Stream Only retains a currently desired active session while
confirming the broadcaster state. Pending close/token flush finishes before a new
session can start; subsequent mode changes replace pending intent. The `operation`
projection includes `mode`, `desired_running`, `paused`, `pending`, `error`, `stream_status`,
`last_known_stream_status` and UTC `last_checked_at`. Inspect it after mutations;
an accepted request does not prove Twitch readiness.

Stream Only checks Twitch's supported [Get Streams API](https://dev.twitch.tv/docs/api/reference/#get-streams)
for the configured broadcaster ID using TwitchIO's app authentication and the
existing client ID/secret. No new user scopes, second bot, EventSub session or
OAuth token-file writer is introduced. Two consecutive successful matching samples,
normally 60 seconds apart, confirm either transition. An unknown result resets
confirmation, retains the desired connection and last known live/offline status,
and backs off checks from 120 seconds to at most 900 seconds. Each check has a
15-second deadline; TwitchIO retains its rate-limit handling. Timing and confirmation
thresholds are internal constructor settings for controlled testing/operation.
The same single monitor also runs in Always On and connected Manual when any
built-in/custom command or enabled announcement has a stream restriction. Those
observations gate execution; they never connect or disconnect chat in these modes.
Manual while stopped, Disabled, and Always On without restrictions need no such
polls. Settings edits wake monitoring only when this demand changes, preserving
poll intervals and backoff. Desktop announcements use their own bounded poll with
the same freshness limit; Desktop commands retain their existing behavior.

For command execution, a successful Get Streams response confirms the current
state until a failed check, monitoring stops, configuration/mode changes, or the
observation reaches 135 seconds old (two polling intervals plus the request
deadline). Unknown/stale status blocks both restricted policies while Anytime
commands continue. The two-sample Stream Only connection confirmation is unchanged.
Safe lifecycle codes expose polls, confirmed transitions,
mode changes and connection failures without credentials or provider payloads.

Monitoring errors never prove a stream ended. Once confirmed offline, closing may
allow an already-running command/provider request to finish under the existing
session cleanup rules. Terminal chat authorization/storage failures pause automatic
connectivity and show `connection_failed`; management stays available for repair.
Choose Manual and Connect after repair, or change to another automatic mode.
Invalid mode values and corrupt/unsupported settings fail closed for headless
connectivity; repair the profile file before saving if recovery preflight refuses it.
Live broadcaster transition/refresh/reconnection acceptance remains a separately
approved check before cloud deployment.

## Persistence, limits and failures

Management requests serialize on the core asyncio loop, including awaited
operations. Existing store locks, immutable snapshots and atomic replacements
protect state shared with Twitch events. Settings publish after successful saves;
invalid/failed saves retain prior active values. Trigger writes use the existing
recovery preflight and preserve unknown/external valid data in recovery files.
Malformed/unreadable/future-version trigger files require repair before editing.
Normal UTF-8 and Windows UTF-8 BOM trigger files are supported.

Commands, responses, AI enablement/memory/models/language, personality selection
and prompts, filters, blocks and triggers apply to subsequent processing immediately.
Already-running command/provider requests may finish with their earlier snapshot.
Stopping the bot leaves the API, database and profile lock alive; starting it uses
the same core/state. Intentional idle modes have a healthy supervised heartbeat;
connecting/reconnecting and terminal connection errors are unhealthy. Compose does
not restart a container merely for being unhealthy. Terminal Twitch failures keep
enabled management available with a fixed error; without management they exit headless.

Twitch edits wait for session close/token flushing. Application/account/secret changes
discard the old local OAuth cache before persistence and require Connect Twitch again;
a failed save may therefore require reauthorization. Channel changes retain bot tokens
but verify the target login/ID again before subscribing. Always On resumes when setup
is valid, Stream Only waits for confirmed live status, Manual needs Connect, and
Disabled stays stopped. No duplicate session or process restart is needed. Gemini
changes apply to subsequent requests; in-flight requests can finish with the old key.
External secret and API bind/token or privacy/storage policy changes still require
host-side configuration and process restart. No OAuth/access/refresh token, keyring content, local
folder operation or raw provider exception is returned. Logs expose bounded command
inputs, permitted reply attempts, semantic outcomes/context and fixed lifecycle messages,
with the same projection as Desktop. Ordinary chat and raw log prose are excluded.
The feed remains in memory (500 events / 1 MiB, 16 KiB per event; text capped at 4 KiB
with an explicit truncation marker), independent of AI memory. Level, command, outcome,
source and local-time range filters apply to retained entries; request details link
related events. Cooldown remaining time and uncertain delivery stay visible.
Dashboard shows the latest five retained final outcomes in UTC. Only a confirmed
reply is shown as sent. It works independently of opt-in process tracing.
Clear view is display-only. Export requires confirmation and saves only the filtered
snapshot; the resulting private JSON copy has no automatic expiry. Desktop uses a native Save dialog;
the authenticated Server view downloads its confirmed snapshot in the browser. See
[activity privacy and retention](data-and-privacy.md#credentials-and-local-data).
All responses disable caching.

Server credentials live in private `auth/server_credentials.json`, separate from
portable configuration. Nonempty environment/`_FILE` inputs take priority and reject
browser replace/remove; clearing them and restarting reveals any previously saved
browser value. Rotate through the same external source, or remove the old browser
value before switching provisioning methods. Empty secret files permit browser setup.
Saved non-secret Twitch settings retain their existing precedence over environment
defaults. Validation results are process-local and reset after edits/restart.

Authorization attempts are single-use, expire after five minutes, and belong to
the initiating administrator bearer or browser session. For a supported loopback
or configured HTTPS redirect, the browser returns to the exact GET
`/oauth/callback` without sending a bearer. The callback requires the pending
state and a still-active owner and redirects to the fixed `/oauth/result` page.
Paste completion sends the full callback URL to the authenticated completion
endpoint under the initiating bearer. Another session cannot finish or replace
an active attempt. Logout, restart and configuration changes clear pending state.
A failed exchange or denied authorization requires a new attempt. Treat callback
URLs as sensitive and keep them out of logs.

Limits are 64 KiB per JSON request, except AI setup allows 256 KiB for escaped Unicode
instructions, announcements allow 768 KiB for their message collections, chat reactions
allow 3 MiB for the full collection with JSON escaping,
and configuration preview/import allow
1,399,128 bytes for a base64-encoded ZIP of at most 1 MiB and its fixed arguments.
Configuration export retains the 2 MiB response limit. Format version 1 requires
exactly `manifest.json` and `configuration.json`, with a validated byte size/SHA-256
manifest record, source application version and supported configuration schema;
the hash detects corruption, not source authenticity. Schema/collection validation
uses the destination's existing registry and validators, so incompatible versions
are rejected rather than partially imported. Previews are one-use, expire after ten
minutes, and at most eight are retained per process. Uploads and previews are held
in memory, with no arbitrary extraction or caller-selected server paths.

Other limits are 2 MiB per response and 16 active authenticated requests.
Authenticated requests, public assets (including the inert OAuth result page),
and rejected unauthenticated requests each have a per-instance limit of
120 requests per minute. An automatic OAuth return with a valid pending state and active owner
uses its own single exchange slot. Connection limits still apply to all traffic.
The listener allows 32 open connections, bounded HTTP header fields/count, five seconds to read a body,
25 seconds per operation including queue time, and a 35-second absolute connection
lifetime. Responses close their connection. API cleanup gets up to five seconds
plus cancellation grace before the existing bounded core shutdown proceeds.

Errors use safe fixed text: 400 rejected input/operation, 401 authentication required,
403 untrusted Host/browser origin, 404 unknown resource, 405 unsupported method,
413 body limit, 415 content type, 429 request limit, 500 operation/storage failure,
503 missing/oversized frontend asset, 504 deadline (with the operation's own timeout code
when it has one). A 500 is logged with the operation name and exception type only. After a timeout or disconnect, inspect current state before retrying:
an operation may already have committed. The token authenticates the administrator;
it does not defend an exposed service against network denial of service.

Focused integration tests use disposable profiles, real loopback HTTP, SQLite and
synthetic Twitch boundaries. They cover authentication/browser protections, private
response shapes, validation, permissions, persisted/live changes, concurrent writes,
limits, lifecycle stop/start and cleanup. They do not establish live Twitch/Gemini
or an internet-facing deployment. Focused browser checks cover transport/session
behavior, desktop regressions, mobile layout and built-interface access to a synthetic
server; they do not establish live account or native packaged-desktop acceptance.
The opt-in Chrome/Firefox matrix in `frontend/` runs with
`npx playwright test --config playwright.compatibility.config.ts` after building the
frontend. It requires installed Google Chrome and Playwright's Firefox runtime
(`npx playwright install firefox`). It exercises both `127.0.0.1` and `127.0.0.2`
using synthetic profiles and cookies from another local port. It does not validate
Docker port forwarding; check that separately on the intended Docker host.
