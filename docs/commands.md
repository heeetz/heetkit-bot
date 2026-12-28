# Commands and customization

Use **Commands** and **Filters** on Desktop or Server. The command list shows
built-in commands, custom commands and reactions to ordinary chat messages.
It opens on **Active** and **Newest saved**. Use **Disabled** or **All statuses**
to find disabled entries, or narrow the list by search and type. Newly saved
commands and reactions appear at the top. Edits keep their position in
**Newest saved** order, including after restart. **Name A–Z** changes the
view. Use the question-mark buttons for field help.

- [Create a custom reply](#custom-commands)
- [Edit a built-in command](#permissions-cooldowns-and-responses)
- [Let moderators, VIPs or subscribers skip cooldowns](#role-cooldowns)
- [Let individual viewers skip cooldowns](#user-whitelist)
- [Schedule an announcement](#scheduled-announcements)
- [Restrict a user](#user-restrictions)
- [Set up and test filters](#filters)
- [Use settings of several channels](#settings-per-channel)
- [Look up a built-in command](#built-in-commands)

## Settings per channel

Commands, chat reactions, [AI auto-replies](ai-setup.md#auto-replies-in-chat),
announcements, filters, limits and user restrictions are saved for each channel.
AI personalities and providers are shared by all channels.

**In HeetKit:** **Commands**, next to **Limits**, on Desktop or Server.

- When you switch the connected channel in **Settings > Twitch**, HeetKit loads that
  channel's settings. A channel used for the first time starts with default settings.
- To edit or use another channel's settings while the bot stays in the connected
  channel, pick that channel in **Channel settings**. It stays loaded until the
  connected channel changes.
- To start a channel from your current settings, use **Copy to…** and pick the
  channel. Its old settings are replaced and kept in a backup.

## Custom commands

Add a command that replies with your own text. You can set it up with the bot
stopped. To test it in chat, [connect Twitch](twitch-setup.md#give-the-bot-channel-access-then-connect).

**In HeetKit** · **Commands > Command list** on Desktop or Server.

1. Open **Commands**.
2. Select **Create > Command**.
3. In **Command name**, enter `hello` without the prefix.
4. Open **Access & aliases** and set **Permission** to **user** to let any
   viewer run it.
5. In **Response type**, select **Single**.
6. In **Message**, enter `Welcome, {sender}!`.
7. Check that the switch shows **Enabled**.
8. Select **Save command**. The change takes effect immediately.

**Check:** Find `!hello` in the command list. Send it in the connected channel
from an allowed account. Check that the bot replies with your Twitch name.

### Optional replies and settings

- **Send as** controls how a Single or Random response appears in chat. See
  [delivery options](#delivery-options).
- **Random** picks one of 1–100 responses. Enter one response per non-empty
  line in **Responses**. Commas stay in the text.
- **Burst** repeats one message. Set **Permission** to **moderator** or
  **broadcaster**. Set **Default repeat count** to 1–10. If you turn on
  **Allow argument count override**, `!promo 5` sends five copies.
  With `!promo 5 @alice`, the template sees `@alice` as the first argument.
  An invalid count produces no reply. See [Burst limits and spacing](#burst-limits-and-spacing).
- **Script** runs JavaScript and sends what it returns. See [Scripts](#scripts).
- Use **Aliases** for alternate names. See [command name rules](#command-name-rules).
- Use **Per-user cooldown (seconds)** to limit repeats from one account. Use
  **Global cooldown (seconds)** to limit repeats across all accounts in the
  channel. Both start at 0 for a new custom command. The global cooldown of
  `!ask` and `!weather` starts only after a reply is sent, so a failed answer
  does not block others; one `!ask` per channel is answered at a time.
- On Server, use **Stream availability** to limit when the command runs.
  See [Server command availability](#server-command-availability).

Expand **Available variables** for templates. Each reply can use up to 450
UTF-8 bytes. A Burst renders the template once and repeats the same result.
Use `{{` and `}}` for literal braces; migrated community messages keep literal text.
The rendered reply is checked against your [bot filters](#filters) before sending;
a reply that matches one, for example through viewer arguments, is not sent.

| Variable | What HeetKit inserts |
| --- | --- |
| `{sender}` | The chatter who ran the command. |
| `{target}` | The first argument, or the sender if there is no argument. |
| `{args}` | All arguments. |
| `{arg1}` through `{arg9}` | Individual arguments. A missing argument becomes blank. |
| `{random_user}` | A chatter seen in the last 30 minutes, or the sender if there is none. |
| `{channel}` | The channel name. |
| `{time}` | The current time (`HH:MM`) on the computer that runs HeetKit. On Server, set `TZ` (for example `TZ: Europe/London` under `environment` in the Compose file); otherwise the container uses UTC. |
| `{game}` | The stream category. |
| `{title}` | The stream title. |
| `{uptime}` | How long the stream has been live, for example `1h 05m 12s`, or `offline`. |
| `{random:1-100}` | A random whole number from the first to the second number, both included. Negative numbers work, for example `{random:-5-5}`. |
| `{pick:heads\|tails}` | One of the options separated by `\|`, chosen at random. Spaces around options are trimmed. |
| `{count}` | The command's counter after this use. See [Counters](#counters). |

`{game}`, `{title}` and `{uptime}` come from Twitch and are refreshed at most every
90 seconds. They stay blank if Twitch could not be reached. Offline, `{game}` and
`{title}` show what is set for the next stream.

### Scripts

**Script** runs a short JavaScript program instead of a template. What the script returns is the chat reply; a script that returns nothing
sends nothing. Select **Script** in **Response type** and write the code in **Script**.
**Available in scripts** under the editor lists what a script can use.

```js
const r = await api(`https://example.com/stats?user=${encodeURIComponent(args[0] ?? user)}`)
return r.error ? r.message : `${args[0] ?? user} has ${r.points} points`
```

- The code is the body of an `async` function: use `return` and `await`.
- `user` is the chatter, `target` the first argument (or `user`), `query` all text
  after the command, `args` its words and `channel` the channel name.
- `await api(url)` reads a public `https://` address with GET and returns its JSON,
  or its text when the reply is not JSON. On failure it returns
  `{ error: true, status, message }`.
- Limits: 5 seconds per run, 32 MB of memory, 3 `api()` calls, 64 KB per API reply,
  4 seconds per API request, no redirects. A reply is cut to 450 UTF-8 bytes.
- The script cannot read files, keys or the profile, and `api()` refuses local,
  LAN and plain `http://` addresses on Desktop and Server alike.
- Viewer text reaches the script only as data, never as code. The reply is checked
  against your [bot filters](#filters) like any other.
- A script that fails, times out or runs out of memory sends nothing; **Logs** shows
  `script_failed` with the error kind (for example `ReferenceError` or `timeout`).

`api()` sends the address you build, including any viewer arguments in it, to that
site. Use addresses you trust. `{variables}` and counters are for templates only.

### Counters

A command that uses `{count}` keeps a counter. Each use adds 1 and the reply
shows the new value, for example `!hugs` with `Hugs given: {count}`.

Moderators and the broadcaster can change the counter from chat with the first
argument: `!deaths +1`, `!deaths -2` or `!deaths =0`. The reply shows the new value
and the change replaces the usual +1. Viewers' `+N` text is an ordinary argument.
Burst commands add 1 per use and ignore `+N`, `-N` and `=N`. A counter stays from 0
to 1,000,000,000.

To set the value in the panel, open the command and edit **Counter**. The field
appears when a response contains `{count}`. Saving other changes keeps uses that
happened while the editor was open. Counters are saved with the profile and move
with [configuration transfer](data-and-privacy.md#portable-configuration-transfer).

Use **Edit** to change a saved command. **Save command** saves edits across all
sections. **Cancel**, Esc and clicking the backdrop close the editor and prompt
before discarding unsaved changes. A failed save leaves the draft open.
Select **Delete** beside **Edit** in the list to remove a custom command after
confirmation.

## Permissions, cooldowns and responses

Choose who can use a built-in command and how often it can run. You can edit
with the bot stopped. To check the change, you need a connected channel and an
account with the chosen permission.

**In HeetKit** · **Commands > Command list** on Desktop or Server. Find
`!erase` in the list and storage opt-out controls under **Storage opt-outs**.

1. Open **Commands**.
2. Select **Edit** for the command.
3. Set **Enabled**. The editor saves it with the other settings. The switch
   in the list saves the enabled state immediately.
4. Open **Access & aliases** and select the minimum role in **Permission**.
5. Open **General** and set **Per-user cooldown (seconds)**.
6. Set **Global cooldown (seconds)**.
7. Select **Save** for a built-in or **Save command** for a custom command.

**Check:** Reopen the command to check its saved settings. Try the command
from an account with the chosen role. If you set a cooldown, try it again
before and after the cooldown ends.

Roles from lowest to highest are User, Subscriber, VIP, Moderator and
Broadcaster. A higher role meets a lower requirement. Burst commands and Erase require
at least Moderator. On Server, check [Stream availability](#server-command-availability)
if an enabled command stays silent. Also check [filters](#filters) and
[user restrictions](#user-restrictions).

### Role cooldowns

Let moderators, VIPs or subscribers use commands more often than other viewers.

**In HeetKit:** **Commands > Limits** on Desktop or Server. Role cooldowns belong to
the loaded [channel settings](#settings-per-channel).

1. Open **Commands** and select **Limits**.
2. Under **Who can skip cooldowns**, turn on **Moderators**, **VIP** or
   **Subscribers**.
3. Enter a role cooldown in seconds for each role you turned on. 0 means no
   role cooldown.
4. Select **Save**.

A checked role skips the global and per-user cooldown of every command,
including `!ask`. Its use still starts the global cooldown for everyone else.
Everyone with that role shares one role cooldown per command. For example,
with a 10-second moderator cooldown, a second moderator waits 10 seconds after
the first one, even if the global cooldown for other viewers lasts longer.
A viewer with several checked roles uses whichever role cooldown is free.
AI requests from these roles still cost provider tokens. Role cooldowns travel
with [configuration transfer](data-and-privacy.md#portable-configuration-transfer).

**Check:** From a moderator account, run a command twice within its global
cooldown. With no role cooldown, both replies arrive, and another viewer still
waits for the global cooldown.

### User whitelist

Open **Commands > Limits > User whitelist** for the channel you want to edit.
Enter a Twitch login and press Enter or comma, or paste several logins separated
by spaces, commas or newlines. Select **Save**. HeetKit checks new logins with
Twitch while connected. If any cannot be verified, correct the draft and retry.
To revoke an exemption, remove the tag and save. Removal also works offline.

The exemption follows the verified account even if its login changes. Tags show
the login at the time of verification. To grant access to a new owner of the same
login, remove the old tag, save, then add and verify the login again.

Listed viewers skip per-user, global and role cooldowns for all commands and
aliases, including `!ask` and `!weather`. Their requests leave those timers unchanged.
The reply interval, permissions, blocks, filters, concurrent request checks and
provider limits still apply. AI requests can still cost tokens.

Each chat uses its own whitelist even when another channel's commands are loaded.
**Copy to…** and configuration transfers leave both whitelists intact. The legacy
profile exception for `!ask` stays limited to that command.

### Delivery options

Use **Send as** for custom Single and Random commands and built-ins that send
ordinary replies, including `!ask` and `!weather`.

- **Chat message** sends ordinary chat text.
- **Mention sender** adds one automatic `@username` for the viewer who ran the command.
- **Reply to message** uses the Twitch thread for the invoking message. If its ID
  is missing, HeetKit sends one ordinary chat message. If Twitch rejects the
  reply, HeetKit records the failure without retrying in chat.

Existing commands keep their prior delivery until you change the setting.
Mentions written into templates and template variables still work. Burst and
scheduled announcements use their own delivery paths.

### Command name rules

In a built-in editor, **Primary chat name** changes the chat trigger.
Add the previous trigger to **Aliases** if you want both names to work.
**Name in UI** changes only the label in HeetKit. Save with the command.
Renaming keeps the command's behavior, including its minimum permission.

Each name or alias is one word of up to 40 characters without the prefix.
Enter up to ten aliases, separated by commas. Names and aliases ignore
case. They cannot conflict with another command, an alias, a reserved
factory name, or `optout`.

### Server command availability

On Server, select **Stream availability** under **Conditions** in the built-in
or custom editor.
Save with the command. This setting controls when a command can run while
the bot is connected. The [operation mode](twitch-setup.md#choose-when-the-server-connects)
controls the connection itself.

| Setting | When the command runs |
| --- | --- |
| **Anytime** (default) | Live or offline, including when stream status is unknown. |
| **Live only** | A recent successful check shows the stream is live. |
| **Offline only** | A recent successful check shows the stream is offline. |

An unavailable command stays silent and uses no cooldown or provider request.
Its aliases follow the same rule. Desktop ignores this setting for commands.
Announcements can use stream conditions on both hosts.

### Fate

New profiles include `!fate` as an ordinary custom Random command. Edit its
responses like any other custom command, or delete it. Profiles from older
versions keep their Fate text, aliases, access and cooldowns when it becomes a
custom command; see [Fate upgrade](data-and-privacy.md#versioned-database-upgrade-and-recovery).
Built-ins generate their own replies.


### Disable, enable or reset a built-in

Switch off **Enabled** in the list to disable a built-in. To bring it back,
choose **Disabled** and switch it on. This keeps the command name, aliases,
access and cooldowns. Commands removed in older versions also
appear under **Disabled**. If a name or alias is now in use, HeetKit shows the
conflicting name and leaves the command disabled. Edit the name or alias to
resolve the conflict before enabling it.

**Reset settings** in an editor restores that built-in's settings and keeps
its current enabled state. Under **Advanced: reset all built-ins**,
**Restore all factory defaults** resets built-in settings
after confirmation. Custom commands, including Fate, stay as they are. Each built-in keeps its current enabled state.

### Burst limits and spacing

In a custom Burst editor, set **Maximum repeat count** to 1–20.
The default is 10.
Existing enabled or customized built-in `!tg` commands convert once to custom Burst commands.
Select **Save command**. With no argument, a converted `!tg` makes one send attempt.
`!tg 5` makes five attempts when the saved maximum allows it.

In a custom Burst editor, set **Burst interval (ms)** to 0–1000.
At the default 0, HeetKit starts the sends together. At 200, it starts
them about 200 ms apart. Twitch controls when the messages appear and can
reject individual sends. Check **Logs** if only some messages arrive.

### Reply interval

Set the minimum pause between two bot replies in chat.

**In HeetKit:** **Commands > Limits > Reply interval** on Desktop or Server.

Enter 0–60 seconds (default 5) and select **Save**. The value belongs to the loaded
channel settings and moves with
[configuration transfer](data-and-privacy.md#portable-configuration-transfer). A reply
that would arrive sooner is skipped and shows as a limiter skip in **Logs**. 0 turns the limit off.
Burst commands keep their own spacing.

## Scheduled announcements

Send a reminder at regular intervals. You need a connected bot to see it in
chat. For **Highlighted**, the bot must be a moderator or the broadcaster
and have [announcement authorization](twitch-setup.md#give-the-bot-channel-access-then-connect).

**In HeetKit:** **Commands > Announcements** on Desktop or Server.

1. Open **Commands**.
2. In **Announcements**, select **New announcement**.
3. Enter a **Name**.
4. Set **Interval (s)** to 60–86400. The default is 900 seconds.
5. Set **Trigger after** to the minimum number of eligible chat messages per
   interval, from 0 to 1000. Use the default 0 to allow quiet chat.
6. Choose **Anytime**, **Live only** or **Offline only** in **Works when:**.
7. Choose **Single message** or **Random message** in **Message selection**.
8. Enter one line for **Single message** or 1–30 lines for **Random message**.
   Each line can use up to 450 UTF-8 bytes. HeetKit sends the text as entered.
9. Set **Announcement type**. **Regular message** uses ordinary chat.
   **Highlighted** is the default for new schedules and reaches every
   participating channel during Twitch Shared Chat.
10. Select **Save announcements**. Saving restarts enabled schedules with a
    full interval. HeetKit sends no catch-up messages.

**Check:** For a simple test, use **Regular message**, **Anytime** and a threshold
of 0. With the bot connected, wait a full interval. Check chat and **Last outcome**
in the help beside the saved schedule's name.

### If an announcement does not appear

- Check that the schedule is enabled and that the bot stayed **Connected** for
  the full interval. A reconnect, restart or channel change starts a new interval.
- Check the activity threshold. Only eligible chat messages the bot observes
  during that interval count. Its own output, duplicates, bot-marked messages
  and filtered or ignored input are excluded.
- A live or offline condition needs a fresh matching stream check on either
  host. Unknown status pauses restricted announcements.
- If **Highlighted** fails for access or authorization, renew consent and check
  the moderator role. HeetKit does not resend it as a **Regular message**.

Use **Edit** to change a schedule. A saved row's **Enable** and **Disable**
actions take effect immediately. **Delete** permanently removes the schedule
after confirmation. You can save up to 50 schedules.

## User restrictions

Prevent a Twitch account from using selected commands in one channel or in all
channels. A rule belongs to the loaded [channel settings](#settings-per-channel)
unless you check **On all channels**. You need the account's Twitch username and a
configured target for a channel rule. The rule only controls
HeetKit. The account can still chat and use self-service `!optout`.

**In HeetKit:** **Commands > User restrictions** on Desktop or Server.
The **?** next to the title shows the channel ID that channel rules use, or what to
set up when no target channel is configured.

1. Open **Commands**.
2. In **User restrictions**, select **Add restriction**.
3. Enter the **Twitch username**.
4. Choose **Affected commands**. Select individual commands or **All commands
   and chat reactions**. To apply the rule in every channel, check **On all channels**.
5. Choose **Expiry**. Use **Permanent**, **Duration** or **Local date and time**.
6. If the rule expires, set the duration or the local date and time.
7. Optionally enter a **Private note (one line)** of up to 200 characters.
8. Select **Save restriction**. HeetKit verifies the username before it applies
   a new rule. An unresolved username prevents the save.

**Check:** Find the rule in **Search restrictions**. Check the account, scope
and expiry. To test a rule for an account you control, run a restricted command
that works from a permitted account. The restricted request produces no reply.

To ignore someone quickly, enter the username in **Dashboard > Ignore user** and
select **Ignore**. This saves a permanent rule for all commands in the current
channel; it then appears here for editing or removal.

Use **Edit** to change the commands, expiry or note. A change of account or
scope needs a new rule. **Remove** takes effect after confirmation. Other active
rules still apply. Expiry continues while the bot is stopped. For an older
unresolved AI rule, **Verify / edit** retries verification on save.

Renames and aliases do not bypass restrictions. Blocking `!ask` leaves existing
memory subject to the normal retention rules. See
[private command restrictions](data-and-privacy.md#private-command-restrictions)
for data and backup details.

## Filters

HeetKit checks incoming chat and every outgoing chat message against the
channel's filters. This includes command replies, scripts, AI replies, reactions,
raid greetings and both regular and highlighted announcements. Each repeat is
checked just before sending, after substitutions and mentions are added.

A match or a regex timeout suppresses the whole message. For example, if
`1234` is a blocked word and `!rank` reports 1234 messages, the bot skips
that reply. Filtering the reply does not undo an action such as `!optout`
or a Twitch shoutout. You can edit and test filters with the bot stopped.
New profiles start with empty rules.

**In HeetKit:** **Filters > Bot filters > Edit filters** on Desktop or Server.

1. Open **Filters** and select **Edit filters**.
2. Choose **Blocked words** for whole words, **Blocked phrases** for literal
   text snippets, or **Regex patterns** for Python regular expressions.
3. Enter one rule per line. HeetKit trims spaces at the ends of a rule.
   Blank lines and lines that start with `#` are ignored. Commas stay in the rule.
4. Select **Save filters**. If a rule fails validation, correct the line shown.

Rules also match common evasions: Latin/Cyrillic look-alike letters, styled or
full-width letters, invisible characters and three or more spaced-out letters such as `w.o.r.d`.
Case-sensitive regex rules match only the original text. Rare false positives are
possible where a word in one alphabet looks like a blocked word in another.

**Check:** Use [Filter Tester](#test-filters-locally) with a sample that
should match and one that should pass.

### Test filters locally

Check sample text against the current bot filters without Twitch or a provider request.

**In HeetKit:** **Filters > Filter Tester** on Desktop or Server.

1. Open **Filters**.
2. Enter a message in **Sample text**.
3. Select **Test sample**.

**Check:** **User filter matched** (`BLOCK`) identifies the category and rule
when available. **User filters passed** (`ALLOW`) means no editable rule blocked
the sample. **Regex timeout** (`BLOCK`) means a pattern took too long to check.
The tester makes no changes and covers the editable filters. Protected AI
safety checks still apply to real AI requests.

## Built-in commands

These are the shipped chat names and permissions. See
[Permissions, cooldowns and responses](#permissions-cooldowns-and-responses)
to change the settings.

| Command | Purpose | Default permission |
| --- | --- | --- |
| `!ask <question>` | Get an AI reply. See [AI setup](ai-setup.md). | User |
| `!del [1-10]` | Delete the bot's last 1–10 messages from chat. See [Delete the bot's messages](#delete-the-bots-messages). | Moderator |
| `!erase <username>` | Delete a known user's AI memory in this channel. Hidden from help. | Broadcaster (minimum Moderator) |
| `!followage` | Show how long you have followed the channel. | User |
| `!help [page]` | List public command help. | User |
| `!optout` | Delete your presence, AI history and leaderboard counts across the profile and stop future identifying storage. | User (self-only) |
| `!ping` | Check for a `pong` reply. | Moderator |
| `!rank` | Show your place and message count in this channel’s monthly leaderboard. | User |
| `!seen <username>` | Show when HeetKit last saw a known chatter in this channel. | User |
| `!so <channel>` | Shout out another channel: Twitch's shoutout plus a chat message. Can run on raids. | Moderator |
| `!top` | Show the most active chatters in this channel this month. | User |
| `!title` | Show the stream title. | User |
| `!game` | Show the stream category. | User |
| `!uptime` | Show how long the stream has been live, or that it is offline. | User |
| `!weather <city>` | Get current weather in English, Russian or Ukrainian. | User |

`!commands [page]` is a default alias for `!help [page]`. Both names use the
Help command's access, cooldown and output. When saved settings or an imported
configuration contain the former Commands built-in, active aliases and its
renamed chat name move to Help where available, up to 10 aliases total. A saved
disabled or removed Commands built-in leaves Help without the `commands` alias.

Help lists enabled public commands once under their primary names. An alias
still works in chat. Server help omits commands that conflict with a confirmed
stream state. If there are more pages, follow the hint in chat, for example
`!help 2`. The last page includes `!optout`.

`!title`, `!game` and `!uptime` only read the channel; they cannot change the
title or category. They share the Twitch data of the `{game}`, `{title}` and
`{uptime}` variables. If a custom command already used the name `title` or `game`
before these built-ins existed, it keeps the name and the built-in appears under
**Disabled**. Rename the built-in to use both. Before this version `!uptime` showed
how long HeetKit had run; the Dashboard still shows that.

### Shoutouts and raids

`!so <channel>` gives Twitch's own shoutout to the channel and sends the command
message. The message can use `{user}` (the channel's name), `{link}` (its Twitch
link), `{game}` (the category it streamed last) and `{sender}`.

The **Raids** tab of the `!so` editor turns on the automatic shoutout. When a raid
with at least the set number of viewers arrives, HeetKit gives Twitch's shoutout to
the raider and sends the raid message the set number of times (1–5) as a quick burst,
200 ms apart. The raid message can use `{raider}`, `{viewers}`, `{game}` and `{link}`. It
works even while `!so` is turned off in chat. A raid delivered twice within 10
minutes is shouted out once. Like other channel settings, raid settings belong to
the channel and travel with its commands in configuration transfer.

Twitch's shoutout works only while the stream is live, at most once every 2 minutes
and once an hour for the same channel, and only when the bot account is a moderator
with `moderator:manage:shoutouts` consent. After updating, authorize Twitch again
(see [Twitch setup](twitch-setup.md)). Otherwise only the chat message is sent. If a
custom command already used the name `so`, it keeps the name and the built-in
appears under **Disabled**.

### Delete the bot's messages

`!del` deletes the bot's last message from chat; `!del 3` deletes the last three
(up to 10). It removes only messages the bot sent since HeetKit connected and keeps no
copy: the message IDs live in memory and are gone after a restart. Highlighted
announcements cannot be deleted this way. It never bans or times out the bot.

Twitch deletes only messages younger than 6 hours, and only when the bot account is a
moderator with `moderator:manage:chat_messages` consent. After updating, authorize
Twitch again (see [Twitch setup](twitch-setup.md)). Twitch never deletes the
broadcaster's own messages, so `!del` does not work when the bot runs on the
streamer's account. If Twitch refuses, the bot says why in chat.

`!erase` removes AI memory for the named viewer in this channel only.
For a storage opt-out, see [Manage a storage opt-out in HeetKit](data-and-privacy.md#manage-a-storage-opt-out-in-heetkit).
For other presence deletion requests, see [manual privacy requests](data-and-privacy.md#manual-privacy-requests).
Fresh AI requests from opted-out viewers still reach the provider.

### Chat leaderboards

Analytics displays the current or last broadcast and the current calendar month side by
side. Each shows up to 10 entries for the connected channel. Tied message counts share
a place. The next place skips the tied positions, as in 1, 1, 3. Account ID keeps the
order stable when a tie reaches the entry limit.

HeetKit counts ordinary messages that pass its content filters, including Shared Chat
copies delivered to the connected channel. Command invocations, the bot's own
replies (matched outgoing echoes), duplicate events, opted-out accounts and configured
exclusions are excluded. Messages typed by hand on the bot's account count in any
channel; exclude that account by name to keep it out. Monthly collection includes offline chat while
HeetKit is connected. It continues even when the leaderboard commands are disabled.

Edit either command in **Commands** to set its own trigger, aliases, access, cooldowns,
delivery and message template. Top defaults to five entries and accepts a saved limit
from 1 to 10. Upgrades reserve the factory names `top` and `rank` for these built-ins.
A previously configured command or alias using either name can lose that trigger.
Use `{entries}` for the Top rows, `{place}` and `{messages}` for Rank,
and `{sender}` for the caller in either message. The chat limit can reduce the number
of complete Top rows shown. HeetKit uses the default template if the custom text cannot
fit a row or a rank. `!rank` replies with a short "no counted messages this month yet" when
the caller has no visible rank, and its cooldowns apply. An empty `!top` returns a short message.

Both leaderboard tables display UTC times. The monthly leaderboard resets on the first
day of each calendar month at 00:00 UTC. Use **Excluded bot names** below the Analytics
tables to enter up to 50 comma-separated bot logins for the selected channel. Verified
accounts stay excluded after a rename. Removing an exclusion reveals any retained
counts and resumes counting. See [leaderboard storage and coverage](data-and-privacy.md#chat-leaderboards).

### Weather locations

Use `!weather New York`, `!weather Київ, Україна`, `!weather London, Ontario`
or `!weather Los Angeles, California, US`. Check the city and country in the
reply. Add a region or country if you get a result for the wrong place.

Country names in English, Ukrainian or Russian and two-letter country codes
work with or without a comma. Use commas for regions. In a two-part query,
a recognized country takes priority, so `CA` means Canada. To name a region
that is also a country name, use three parts, as in `Atlanta, Georgia, US`.

HeetKit looks for exact settlement names. It respects the region and country
you supply. If several places qualify, it uses the first eligible match in
its preferred language and the provider's order. Use the spelling and region
name in the [Open-Meteo location service](https://open-meteo.com/en/docs/geocoding-api).
For example, `Київ`, `Киев` and `Kyiv` find the Ukrainian capital.

HeetKit handles one weather request per channel at a time. An accepted request
starts the per-user cooldown even if it finds no city. The global cooldown
starts when Twitch confirms it sent the forecast. Overlapping requests,
invalid locations, missing matches and provider or delivery failures can be
silent in chat. Check **Logs** for the outcome.

Bot filters also check the formatted forecast, including its city and country.
A match or regex timeout suppresses the reply and records the reason in
**Activity** and its JSON export.

## Reactions to ordinary messages

Make HeetKit reply to matching chat without a command prefix.

**In HeetKit** · **Commands > Command list** on Desktop or Server.

1. Select **Create > Chat reaction** and enter **Match text**.
2. Open **Matching & priority**. Choose **Exact** for the whole message or
   **Contains** to match within it.
   Turn on **Case sensitive** if uppercase and lowercase letters must match.
3. Set **Probability (%)** and **Cooldown (seconds)**. A 100% probability
   makes every match eligible. A zero cooldown allows consecutive matches.
4. Return to **General** and enter one to ten response lines. HeetKit picks one
   at random.
5. Select **Save reaction**. Changes apply immediately.

Use **Edit** to change a rule. **Move up** and **Move down** under
**Matching & priority** change its execution priority when you save. The command list's **Sort** control only
changes the displayed order. Select **Delete** beside **Edit** in the list to
remove a reaction after confirmation.

**Check:** With the bot connected, send matching text from a permitted account.
HeetKit checks rules from top to bottom and sends at most one reaction per
message. Reactions skip command-prefixed messages and the bot’s own output.

Rules are stored in the `triggers` section of `config/config.json` in the active
[profile](data-and-privacy.md#profiles). If the file is invalid, check **Logs** and
see [backups and recovery](data-and-privacy.md#backups-and-settings-recovery).

[Back to README](../README.md#documentation).
