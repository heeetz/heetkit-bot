# Data, profiles and privacy

HeetKit stores settings and chat data in the operator's profile on their computer
or server. Twitch and optional AI features communicate with external providers.
The developer receives no automatic telemetry, profile uploads or chat history.

## Privacy notice for viewers

Your channel's bot operator chooses the settings and handles access, correction,
deletion and storage opt-out requests. Use their published contact route.
Operators should publish their identity, contact route and AI use beside this notice.
This document describes software behavior; operators remain responsible for their
legal basis, provider permissions and retention decisions for their instance.

Ordinary chat messages are not archived. Presence records, delivered AI exchanges
when memory is enabled, and leaderboard counts are stored as described below.
Messages sent to Twitch or an AI provider have separate provider retention rules.

Send `!optout` with the configured command prefix to stop identifying local storage
for your authenticated account. It deletes your presence, AI memory and leaderboard
counts across the profile, including pending identifying writes. Extra text cannot
select someone else. The request precedes normal restrictions and cooldowns.

An opt-out retains your stable Twitch ID, available verified/stored username and
actual request date (unknown for historical entries) until withdrawal or profile
retirement. It prevents recollection after an account rename. It also suppresses
later request logs; previously captured logs require operator handling.

Opt-out excludes you from automatic AI replies and their context. You can still
use chat commands and send explicit AI requests. Ask the operator to add an
AI command restriction if you also want `!ask` ignored. Local requests cannot erase
Twitch or provider copies. Deletion is logical removal, not forensic disk erasure.

## Profiles

| Platform | Default profile location |
| --- | --- |
| Windows | `%LOCALAPPDATA%\HeetKit` |
| macOS source | `~/Library/Application Support/HeetKit` |
| Linux source | `${XDG_DATA_HOME:-~/.local/share}/HeetKit` |

Desktop: **Settings > Data & diagnostics > Open profile folder** or **Copy path**.
Server uses its selected `--data-dir` or environment profile; Docker uses the
[mounted volume](docker.md#run-and-inspect). Browser management cannot open server folders.

`--data-dir` overrides `HEETKIT_DATA_DIR`. Each profile has separate settings,
commands, Twitch authorization and databases. Desktop keyring credentials are tied
to its resolved path; moving a profile requires entering them again. The portable
build also uses app-data. Reinstalling or uninstalling retains profiles and secrets.

Quit Desktop with **tray Exit**, or stop the Server service/container, before
copying, editing or removing profile files. **Stop bot** does not close the database.
The local profile guard does not prevent duplicate bots on separate hosts or copies.

## Credentials and local data

| Location | Stored data | Retention |
| --- | --- | --- |
| `config/config.json` | Profile settings (including the manual stop), AI personalities and prompts | Until changed/deleted; review personal text separately |
| `config/channels/<set>/config.json` | Commands and their `{count}` counters, reactions (triggers), announcements, AI auto-reply rules and ignored logins, reply interval and role cooldowns | Until edited or deleted. Included in channel transfers; review personal text separately |
| `config/priority_viewers.json` | Per-channel Twitch IDs, verified account IDs and login labels. New logins are sent to Twitch for verification on save | Until removed. Channel copies and portable transfers exclude these exemptions |
| `config/channels/<set>/filters/` | That channel's filter word, phrase and pattern lists | Until changed/deleted |
| `config/` (other files) | Filters, private access policy | Until changed/deleted |
| `data/heetkit.db` | Presence, AI exchanges, leaderboard counts, opt-outs, schema metadata | Personal retention below; opt-outs until withdrawal/retirement |
| `<database-name>.analytics.sqlite3` | Anonymous daily/hourly counters and coverage | 60 UTC calendar days |
| `auth/twitchio_tokens.json` | Twitch access/refresh tokens | Until revoked/replaced/deleted |
| `auth/server_credentials.json` | Browser-managed Server credentials/provider keys | Until removed/replaced |
| `auth/management_sessions.json` | Server only: SHA-256 digests and expiry of remembered panel sessions plus a digest of the management token; no tokens; not exported | 7 days after last use, or until sign-out / token change |
| `auth/ai_safety_salt` | Random secret for the OpenAI viewer safety identifier; not exported | Until deleted (a new one is created) |
| OS keyring | Desktop secrets/provider keys | Separate from profile files |

Server credential file permissions restrict access; they are not encryption at rest.
Protect host access, volumes and backups. Server environment/`_FILE` secrets override
browser-managed values. Desktop keyring values override environment fallbacks.
HeetKit does not load `.env` files. See [process configuration](development.md#advanced-process-configuration).

Logs can show permitted command inputs, reply attempts, outcomes and lifecycle events.
Dashboard **Recent commands** shows the viewer login with each outcome (opted-out viewers leave no entry).
They exclude ordinary chat, provider payloads, reasoning, rejected AI output and raw
exception prose. The live buffer is memory-only, capped at 500 entries / 1 MiB.
**Clear view** clears only the display. Exported JSON and console/service/Docker logs
need separate operator retention and deletion. HeetKit creates no application log files.

Custom command [scripts](commands.md#scripts) send the addresses they build with `api()`,
including viewer arguments placed in them, to those sites. HeetKit keeps no API reply
after the run; the chat message a script sends appears in the activity log like any
other bot message.

For `!del`, HeetKit keeps the IDs (not the text) of the bot's last 10 chat messages in
memory for up to 6 hours; a restart clears them.

UI drafts and Playground results stay in memory. Close the UI to clear drafts.
Application state uses no cookies or IndexedDB. Browser storage holds only the interface
language and, on Server, the panel session token (`sessionStorage`, or `localStorage`
with **Remember me**);
browser engines and OAuth pages may retain their own data. Temporary cooldown and
message-correlation caches are bounded, transient state rather than a chat archive.

## AI processing and memory

With [auto-replies](ai-setup.md#auto-replies-in-chat) enabled, the AI provider and
any fallback used receive the triggering message and its author's Twitch login.
For random messages in **Answer about the streamer** mode, they also receive
the available Twitch stream title and category.
Context can include up to 20 earlier lines from the last five minutes, including
sent auto-replies, plus the message a viewer replied to on Twitch. Each line
includes its author's login. HeetKit keeps this context only in session RAM
and excludes it from logs, conversation memory, backups and exports. Opting out
removes your buffered lines and any pending reply to you. Session memory can
hold one pending mention or reply per channel for up to 30 seconds. When the
bot uses the streamer's account, it also keeps the text and available Twitch
message IDs of its last 20 auto-replies per channel to recognize its own posts.
Channel rules and ignored logins persist until edited
and can be exported.

Explicit AI questions send the question, shared/profile/personality instructions and available
stream category to the selected Gemini, DeepSeek or OpenAI provider. With memory on,
up to M recent successful exchanges for that viewer/channel are included. A configured
cross-provider fallback can receive the same permitted context after explicit consent.
Search tools can also receive context.
A custom OpenAI-compatible server receives the same context at the address you
enter. The provider list (names, custom addresses and **Private networks** choices)
stays in the profile's `config/config.json` under `ai.connections`; keys stay in the
OS keyring on Desktop or in `auth/server_credentials.json` on Server, as
`<provider>_api_key` for the first provider of a type and `<provider>-<id>_api_key`
for others. The list and keys are not exported and are deleted with **Remove**.

OpenAI requests from chat carry `safety_identifier`: a hash of the viewer's Twitch
user ID keyed with the profile's `auth/ai_safety_salt`, so OpenAI can attribute
abuse to that viewer instead of your account. The hash is stable per profile.
HeetKit keeps the raw ID local. Other providers get no viewer identity field.
Auto-reply prompts include Twitch logins, and message text can identify people.
The provider receives its key and normal network connection information.
OpenAI requests use `store: false` without server conversation history. Provider
retention and deletion terms remain independent of local controls.
See [AI setup](ai-setup.md#thinking-search-and-fallback-boundaries).

Only successfully delivered answers to explicit AI questions enter memory. Thinking/tool continuations
are not saved. Stored exchanges expire 60 days after creation or sooner under the
count cap. Defaults per viewer/channel are N = 100 stored and M = 5 context exchanges.
N supports 1–500; M supports 1–50 and cannot exceed N. Save limits under
**AI > Conversation memory**. Turning memory off stops subsequent memory reads/writes;
existing exchanges still expire. `!erase <username>` deletes current-channel AI memory
only; it neither removes presence nor prevents future storage.

Playground makes real provider requests with applied instructions and filters, but
without viewer memory, stream category or chat delivery. Results stay in memory.
Filter Tester runs locally. Twitch receives authorization, account/channel lookups
(including the Settings user ID lookup, whose app token stays in memory only)
and outgoing replies. Weather sends place queries and coordinates to Open-Meteo.
Desktop's manual update check uses GitHub's release API without profile credentials.
Never include secrets or unnecessary personal information in chat or prompts.

## Chat leaderboards

Presence stores stable channel/viewer IDs, current login and first/last observation
for `!seen` and recent-viewer replies. It expires after 60 days without observed
activity. First observed means first in this retained database, not first ever on Twitch.
Leaderboards store counts by account, channel, UTC month and broadcast, without
ordinary message bodies or individual event IDs. They follow presence retention.
Leaderboard exclusions (`data/heetkit.db`, per channel) keep each excluded login and,
once that viewer chats, their Twitch ID until you remove the exclusion. Retention,
storage opt-out and offline deletion do not remove them; review them separately.

Stream counts require consecutive observations of the same broadcast. Connection gaps,
restarts and the final unconfirmed interval can leave partial coverage. The last
confirmed broadcast remains until another is identified. **Count chat messages** pauses
future leaderboard collection; existing counts remain. Paused messages are not replayed.

Expiry excludes old records from lookups immediately. Physical cleanup runs at startup
and hourly while the application runs, even with the bot stopped or memory off.
Overdue cleanup waits until startup if the whole process is stopped. Backups and
external copies need separate handling; 60 days is a maximum, not a required minimum.

## Daily local aggregates

**Analytics** shows Today / 7 / 30 / 60 UTC calendar-day counts, command/provider
breakdowns and token usage. Today uses hourly observations; older daily records do
not gain invented hourly data. Current retained users are a snapshot. Playground
usage is separate. Missing coverage is unknown rather than zero.

The separate analytics database stores channel IDs, bounded command/provider/model
dimensions, counters and coverage, without viewer IDs, chat, prompts, replies or request
IDs. Rows expire after 60 UTC calendar days, including when collection is paused.
Collection is prospective; crashes, buffers and failed writes can lose updates.

**Collect analytics** controls new collection. **Reset all profile analytics** clears
all channels and Playground totals plus pending updates. It leaves personal data and
opt-outs intact. Alternatively remove only the identified analytics file and matching
`-wal`/`-shm` files with the whole application stopped. Startup creates an empty store.
Small anonymous buckets may still identify people in combination with other data;
keep them private. Totals have no per-viewer contribution ledger.

## Private command restrictions

The separate cooldown whitelist never overrides a restriction. The legacy profile
field `ai.cooldown_bypass_user_id` becomes `ai.ask_cooldown_bypass_user_id` on the
next profile save. It remains local and applies only to `!ask`. It does not add
accounts to any channel's whitelist.

`config/command_restrictions.json` stores user/channel IDs, a creation-time login label,
command IDs, expiry or permanent status, and optional private notes. Rules stop matching
at expiry; startup, management reads and saves remove expired entries. Global AI-only
rules and unresolved legacy username blocks can also appear in User restrictions.

These rules and notes do not go to chat, AI prompts or portable exports. Storage
opt-out leaves them in place; operators must review/delete them separately.
Malformed policy files stop startup without overwriting them. Repair while stopped.

## Manage a storage opt-out in HeetKit

Verify account control before acting for someone. In **Commands > Storage opt-outs**,
enter their Twitch username and select **Add**. This deletes presence, AI history and
leaderboard counts across the profile and prevents identifying recollection.
**Refresh** shows recent chat opt-outs. **Withdraw** permits future storage without
restoring erased history. The bot attempts one chat confirmation; completed repeats
are silent until withdrawal. Failed recovery cleanup can be retried after a short delay.

## Manual privacy requests

For deletion without suppression or offline administration, stop the entire process
and use `scripts/privacy_request.py` with the actual personal SQLite path, verified
numeric Twitch ID and `--action delete`, `opt-out` or `opt-in`. See `--help` for syntax.
`delete` preserves existing opt-outs; `opt-in` removes suppression only. The tool also
handles managed migration recovery copies and creates no backup.

Review settings, notes, old profiles, logs, exports and other backups separately.
Handle provider/Twitch deletion independently. Before restoring any copy, reapply
current deletions and suppression before restarting. Deleting the personal database
also deletes opt-outs and allows recollection. Confirm the local scope privately.

## Portable configuration transfer

Use **Settings > Configuration transfer** to export a ZIP, preview it on the destination
and confirm import. **Export configuration** opens a window: keep **Everything** on, or
pick a channel and the sections to include. Channel sections are commands with their
counters, chat reactions, AI auto-replies, announcements, filters, user restrictions and limits (role
cooldowns and the reply interval); shared sections are AI personalities with instructions
and AI settings. The import window lists the sections the ZIP carries; turn off the ones to
keep. Selected sections replace the destination's; files of unselected sections stay
untouched. Channel sections go into the loaded channel settings; exporting another
channel does not change what the running bot uses. The preview expires after ten minutes. Applied session edits transfer.

Keys, OAuth, management credentials, personal databases, opt-outs, private notes of user
restrictions, machine paths and host preferences are excluded. An imported restriction
replaces the loaded channel's restrictions and keeps the note of the same rule; restrictions
on all channels with the same rule are replaced. Without a connected channel, channel
restrictions are kept unassigned (and exported with the loaded channel) until the first
connected channel takes them over, like the other channel settings. Text in configuration can still be
private; protect the ZIP. Legacy AI blocks merge into restrictions on import.
Exact replaced files remain in `config/import-backups/configuration-<unique-id>/` with a
manifest. Remove unneeded copies yourself. Interrupted multi-file replacement can need
manual recovery from that manifest; see [configuration API](management-api.md).

## Backups and settings recovery

Stop the entire application before copying a profile. Protect backups like originals.
OS keyring and injected secrets need separate handling. Other copied credentials and
authorization can be inside the profile. See [Docker backup/restore](docker.md#backup-restore-and-updates).
Operator copies need fixed expiry no later than 60 days after creation and earlier
deletion where required. They are recovery copies, not additional model history.

### Versioned database upgrade and recovery

Both hosts upgrade before connecting or serving requests. Schema 2 upgrades to schema 3
after a verified SQLite recovery backup. Pre-1.5.1 databases must first upgrade through
HeetKit 1.6. Unsupported/corrupt schemas or failed backups stop startup with sources intact.
The managed `data/<database-name>.recovery/` snapshot expires seven days after creation;
startup/hourly cleanup removes it without extending expiry. Privacy actions scrub it.
Never run an older binary against an upgraded database or restore expired snapshots.

Settings live in one `config/config.json`. The first start after 1.6 moves the 1.6
settings files into it and keeps their exact copies in `config/backup-1.6/`; an
unreadable 1.6 file stays only in that backup. HeetKit 1.6 cannot read `config.json`,
so going back to 1.6 means restoring those files.

Commands (with `!so` raid settings), custom commands, chat reactions, announcements, filters and limits (role
cooldowns and the reply interval) belong to a channel: they live in `config/channels/<channel user ID>/` (`config.json` and
`filters/`), while `config/config.json` keeps app settings and AI personalities. The
first start with this layout moves the current ones into the configured channel and
first copies `config.json` and `filters/` into `config/backup-channels/`. Without a
configured channel they use `config/channels/unassigned/`, which the first configured
channel takes over. Switching the connected channel loads that channel's set; a channel
without one starts from defaults, and a set without its own limits uses the limits saved in
`config/config.json`. The Commands page can load another channel's set
until the connected channel changes (`config/channels/selection.json`), and copy the
loaded set to another channel; the replaced set moves to
`config/backup-channels-<channel user ID>/`. Configuration transfer exports a chosen
channel's set and imports into the loaded set.

The first start after the Fate change turns the former `!fate` built-in into an
ordinary custom Random command with the same name, aliases, access, cooldowns and
text. It first copies `config.json` into `config/backup-fate/`. A profile with more
than 100 Fate responses keeps the first 100 and logs how many were dropped; the
full list stays in that backup. Older versions do not read the new command.

Unreadable/future settings stay intact and refuse saves/resets. Stop, back up and repair
only the named file. Lossy saves retain exact `<filename>.<unique-id>.recovery` copies;
these, `backup-1.6/`, `backup-fate/`, `backup-channels*/` and import backups have no automatic expiry. Review/delete them separately.
Rotate exposed credentials at their provider and follow [SECURITY.md](../SECURITY.md).
