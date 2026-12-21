---
name: muse-cli
description: Manage a personal muse.ai agent from the terminal (send messages, read chats, watch live events, feed/goals/ideas/sessions). Use when asked to message, check, or automate someone's Muse personal AI, work with muse.ai chats/threads/feed/goals outside the browser, or when the muse-cli tool itself needs installing or auth setup.
---

# muse-cli: drive a muse.ai personal agent from the terminal

Assume a bare machine: only this skill is present. No repo clone, no
dependencies, no auth. Work top to bottom; stop at the first step that
fails and report it.

The `muse-cli` package (from the zh-cn branch of github.com/ssabv/muse-cli,
not PyPI) talks to the muse.ai personal gateway
directly. No browser needed after the one-time cookie export. Every command
prints JSON except the interactive ones: `muse-cli` with no arguments (the
full-screen app on a terminal, else the plain chat), `muse-cli tui` and
`muse-cli chat`. They are for humans. Agents should never run them.

## 1. Install

```bash
curl -fsSL https://raw.githubusercontent.com/ssabv/muse-cli/zh-cn/install.sh | bash
```

This installs the CLI from the fork with
`uv tool install git+https://github.com/ssabv/muse-cli.git@zh-cn` (its
own isolated environment) and this skill (to `~/.agents/skills/muse-cli`; on a
Grok Bot box to `/home/box/skill-assets/muse-cli`; `MUSE_CLI_SKILLS`
overrides). CLI only? Use that same `uv tool install git+...` line, or
`pipx install git+https://github.com/ssabv/muse-cli.git@zh-cn`. Never
install `muse-cli` from PyPI: it lacks the fork's fixes. Add
`MUSE_CLI_NO_LAUNCH=1` before `bash` to install without opening the app.
The command is `muse-cli` (`muse` clashes with Muse Code, don't use it).
On Windows, in PowerShell:

```powershell
$env:MUSE_CLI_NO_LAUNCH = '1'; irm https://raw.githubusercontent.com/ssabv/muse-cli/zh-cn/install.ps1 | iex
```

The PowerShell installer uses the same zh-cn source, installs Bun for the
full-screen app, and honors `MUSE_CLI_NO_LAUNCH=1` (or `MUSE_CLI_NO_BUN=1`).
CLI only? Use `uv tool install git+https://github.com/ssabv/muse-cli.git@zh-cn`
or `pipx install git+https://github.com/ssabv/muse-cli.git@zh-cn`. Do not
install this fork from PyPI. Each installer reports the failing step; a shell
opened before installation may need to be reopened for the command to appear
on PATH. Verify before continuing:

```bash
command -v muse-cli
muse-cli --help >/dev/null && echo cli-ok   # proves the install + deps resolve
```

## 2. Auth

The CLI stores the user's muse.ai browser login at
`~/.config/muse-cli/cookies.txt` (mode 0600). Access and gateway tokens are
cached for 15 minutes in `tokens.json` (mode 0600) and refetched when refused. When a later command fails
with `auth error`, the cookies expired: repeat this step.

Easiest on any system: if the user uses Firefox, ask them to log in at
https://muse.ai/ there and confirm, then run `muse-cli auth export` (no
prompt, no Node.js; Firefox may stay open). Success ends with
`(from firefox (<profile>))`. Force it with `--browser firefox`. Plain
`auth export` already tries Firefox, after Chromium browsers on macOS.

### 2a. macOS: read the browser directly (try this first)

Needs no Node.js and no debugging port. The user must be logged in at
https://muse.ai/ in Chrome, Brave, Arc, Edge or Chromium (any profile; the
browser can be closed). Ask them to confirm, then:

```bash
muse-cli auth export
test -s ~/.config/muse-cli/cookies.txt && echo auth-ok
muse-cli status
```

The first run makes macOS show a dialog asking whether `security` may use the
browser's "Safe Storage" key. Tell the user to click **Allow** (or **Always
Allow**) and wait for them; do not retry in a loop while the dialog is open.
Success is `saved N muse.ai cookies to ... (from chrome (Default))`. The
cookie values are never printed; do not print the cookies file either.

- `no muse.ai login (hatch_sess) in ...`: they are not logged in in any
  supported browser. Ask them to log in at https://muse.ai/ and rerun. The
  cookies file on disk was kept.
- `could not read '... Safe Storage' from the keychain`: they denied the
  dialog or it timed out. Rerun and have them click Allow.
- To target one browser: `muse-cli auth export --browser brave` (also
  `chrome`, `arc`, `edge`, `chromium`). Safari is not supported; use 2d.
- Expired cookies are ignored. Empty or expired `hatch_sess` cookies never
  replace a saved login. Unreadable profiles are skipped if another works.
- Only cookies valid for `muse.ai` are exported, not subdomain-only cookies.
- `cookie database changed while reading ...`: close that browser and rerun
  once. The command retries a changing database at most three times.
- On Linux or Windows without a Firefox login, or if the Mac route is not
  possible, use 2b.

### 2b. Other systems: cookie reader (agent-browser)

```bash
command -v node >/dev/null && node --version
command -v npm >/dev/null && npm --version
command -v agent-browser >/dev/null && agent-browser --version
```

If `agent-browser` is missing and `npm` works:

```bash
npm i -g agent-browser
agent-browser --version   # must print a version
command -v agent-browser  # must print a path
```

`EACCES` from `npm i -g` means npm cannot write its global bin directory.
Stop and tell the user. They fix it with an npm prefix they own
(https://docs.npmjs.com/resolving-eacces-permissions-errors-when-installing-packages-globally)
or by installing with the same rights they use for other global npm tools.
Do not sudo unless they tell you to.

If `node` or `npm` is missing, stop. Tell them to install Node.js LTS from
https://nodejs.org, open a new terminal, and come back. Offer 2d if they
would rather not install Node.

### 2c. Other systems: Chrome, then export

Chrome hides its cookies until remote debugging is on. Walk the user through
this in the Google Chrome window they already use for muse.ai. Needs Chrome
144 or newer. Wait until they confirm, and do not run `auth export` before:

1. Address bar: `chrome://inspect/#remote-debugging`
2. Turn on remote debugging ("Allow remote debugging for this browser instance").
3. Open https://muse.ai/ and log in. Leave that tab in front. The export
   reads the active tab.

Then:

```bash
muse-cli auth export --browser agent-browser
test -s ~/.config/muse-cli/cookies.txt && echo auth-ok
```

If Chrome shows an Allow prompt, they click Allow. If the command failed
before that click, run it once more.

Success is a line like `saved N muse.ai cookies to ~/.config/muse-cli/cookies.txt`.

If it fails, the CLI prints the next step. Map it like this, and do not retry
in a loop:

- "No running Chrome" or "remote-debugging-port": the switch in step 2 is
  off, or they are in a different Chrome. Send them back to the steps above.
  Do not tell them to launch Chrome with `--remote-debugging-port`. That
  opens another profile, and it does not have their muse.ai login.
- "no muse.ai tab": Chrome connected. They still need https://muse.ai/ open
  and in front in that same window.
- "no hatch_sess" / "do not include a valid hatch_sess": the tab is open but
  the login is missing, empty or expired. The cookies file on disk was kept.
- "daemon already running": `agent-browser close`, then `muse-cli auth export --browser agent-browser` once.
- `agent-browser` not found: back to 2b.

### 2d. Copy cookies by hand

Use this when Node is unavailable, the browser is Safari, or the user does not want remote debugging on.

1. They are logged in at https://muse.ai/ in Chrome.
2. DevTools (F12) → Application → Cookies → `https://muse.ai`.
3. Write one line to `~/.config/muse-cli/cookies.txt`. `hatch_sess` is required.
   Separate cookies with `; `:

```
hatch_sess=VALUE; other_name=other_value
```

A Netscape jar (only `muse.ai` rows are read) or `{"hatch_sess": "..."}` JSON also works.

4. `chmod 600 ~/.config/muse-cli/cookies.txt`
5. `test -s ~/.config/muse-cli/cookies.txt && echo auth-ok`, then `muse-cli status`.
   Stop if status fails and report the error text.

## 3. Verify end to end

```bash
muse-cli status    # VM id, chat count, unread, identity: install + auth proven
```

## Everyday commands

```bash
muse-cli threads                                        # main chat + side chats (session_ids)
muse-cli history --limit 5                              # recent main-chat messages
muse-cli history --thread <session-id> --limit 5        # one side chat
muse-cli search "query" --limit 10                      # search messages across chats (--thread for one)
muse-cli send "message" --wait 120                      # send + wait for the reply
muse-cli send "message" --thread <session-id> --wait 0  # fire and forget to a side chat
muse-cli watch --timeout 60                             # tail live agent events
muse-cli watch --thread <session-id>                    # tail one side chat
muse-cli usage                                          # weekly limit % used, reset time, bonus tokens
muse-cli usage --json
muse-cli invite [--json]                                # invite code, uses left, rewards (read-only)
muse-cli files --limit 20                               # images/videos the agent produced
muse-cli download <seq|message-id|sandbox://...> -o DIR # save them locally
muse-cli history --limit 3 --download DIR               # save files from these messages
muse-cli send "make an image of X" --wait 300 --download DIR
muse-cli activity --limit 20                            # recent agent activity log
muse-cli feed --limit 5                                 # also: feed-status, feed-prompt
muse-cli goals                                          # one goal: muse-cli goal <id>; actions: goal-actions <id>
muse-cli ideas                                          # one idea: muse-cli idea <id>
muse-cli unread
muse-cli seen <thread-id>
muse-cli tasks                                          # scheduled tasks (id, enabled, pausable, schedule, next_run)
muse-cli task-runs --job <task-id> --limit 5            # what recent runs did
muse-cli connectors --connected                         # integrations (--search Q, or one: connector <id>)
muse-cli connector-webhooks <id>                        # webhook sources (--account <account-id>)
muse-cli spaces                                         # list your Muse Spaces
muse-cli space-side-chat <slug-or-id>                   # show the side chat linked to a Space
muse-cli space-share <slug>                             # share status (--settings, --review)
muse-cli space-export <slug> -o DIR/                    # download a Space as standalone HTML (trailing / creates dir)
muse-cli space-template tables <slug>                   # inspect template tables (110 s default timeout)
muse-cli space-template card <link>                     # preview a template gallery card
muse-cli voices --search calm --limit 5                 # voice catalog; --gender F|M|N --accent --tone
muse-cli voice                                          # current voice
muse-cli email                                          # Muse Mail mailbox + threads
muse-cli email-thread <thread-id>                       # also: email-message <id>
muse-cli email-attachment <message-id> <index> -o DIR
muse-cli peers                                          # Trusted Network status / connected agents
muse-cli peers-suggestions [--search Q]                 # also: peers-inbox, peers-invite-link <id>
muse-cli nodes                                          # paired devices
muse-cli travelers                                      # saved traveler profiles
muse-cli avatar                                         # avatar assets (--videos for avatar videos)
muse-cli export-data -o DIR                             # full data export ZIP (can be hundreds of MB)
```

Management (visible side effects, confirm with the user first when destructive):

```bash
muse-cli feed-react <unit-id> love
muse-cli idea-exec <idea-id>                      # the agent acts on the idea (real work)
muse-cli task-run <task-id>                       # runs a scheduled task now (real work)
muse-cli task-pause <task-id>                     # pause a recurring task; task-resume <id>, task-delete <id>
muse-cli delete-turn <message-id> [--thread ID]   # delete a conversation turn
muse-cli delete-message <message-id> [--thread ID]# delete one message (when enabled on the VM)
muse-cli connector-reconnect <id> [--account ID]  # get an OAuth reconnect URL
muse-cli space-rename <slug> "new name"
muse-cli space-side-chat <slug-or-id> --set <id>  # link a side chat (--clear to unlink)
muse-cli space-template publish <slug>            # publish a Space template; withdraw <slug> to unpublish
muse-cli peers-accept <delivery-id>               # also: peers-connect <id>, peers-confirm <id>
muse-cli node-rename <node-id> "name"
muse-cli session-start --title "x"                # new side chat
muse-cli session-rename <id> "title"              # also: pin, unpin, archive, unarchive, delete
muse-cli wake
muse-cli redeem <CODE>                # redeem a friend's invite code: one-time, ask first
```

## Driving Muse from an agent: never poll

- Never poll with `sleep` + `history` loops.
- Send with `muse-cli send "..." --until-done` (blocks until the turn ends), or
  `muse-cli send "..." --wait 0` (returns once delivered, prints `user_seq`) and
  then run `muse-cli wait --after-seq <user_seq> --timeout 1800` as a
  background command and act when it exits.
- `send` always waits for the delivery ack (our message appears in history
  with a seq) before exiting; it exits 5 if no ack arrives. Never close the
  connection before that (no raw fire-and-forget).
- `wait` (and `send --wait/--until-done`) survive a connection that dies
  silently: a heartbeat pings the gateway every 25 s when nothing has arrived,
  replaces a dead connection and resubscribes (each wait-path connect capped
  at 30 s, CLI wait path only — the Telegram follower uses the 60 s default
  cap; a reconnect storm switches to one bounded state check after 30 s),
  and checks the turn state on the server on a cadence, not only
  when a gap is suspected: every 60 s an unconditional safety-net state
  check runs on a separate short subscription (8 s budget) even on a
  healthy stream, and every 20 s without scoped progress the stream is
  ended and resubscribed, which replays the current state and
  re-settles (a mid-turn state re-read, not a no-op); the watchdog
  (20 s without scoped progress) and the reconnect-storm switch are
  additional triggers, so a turn that ended while the stream was deaf
  is reported at once with its final replies. A live terminal after
  `running` ends a turn at once with no history proof (a replayed
  `completed` or suspect terminal needs history proof);
  `interrupted` after `running` exits 2 with no history proof;
  `cancelled`/`canceled` are retained from the pre-existing cancel flow, not
  live-measured. A standalone `wait` (no `--after-seq`) started after
  a cancel exits 2 (new in 0.6.1; 0.6.0 returned 124): the replayed
  `interrupted` is accepted only when the boundary was read from history
  and no user message is newer than it. An explicit `--after-seq` wait
  (and `send --wait`, the Telegram bot) never treats a replayed, older
  cancel as failure; it keeps waiting (124 at its timeout). Approvals carry no session id, so auto-approve may
  decide an approval Muse did not scope to this session.
  Reconnects are quiet; only after about a minute without Muse does stderr
  get one `wait: can't reach Muse`
  line (and `wait: reconnected` when it is back). Exit codes are 0/2/4/124
  as listed below; the standalone-wait-after-cancel exit 2 above is new
  in 0.6.1 (0.6.0 reported 124 there).
- Exit codes of `wait` and `send --wait/--until-done`:
  `0` turn done (final replies printed) · `2` task failed/cancelled ·
  `4` needs a human: a question in the final reply (widget or plain text,
  printed), or a pending approval when auto-approve is off or could not
  decide it (`muse-cli approvals`, then `muse-cli approve ID --always` or
  `muse-cli deny ID`; ask the user first) · `124` timeout (run `wait` again).
- After every `wait`/`send` read the final reply text (`final_text` in JSON,
  or the printed reply), not just the exit code. Outcomes: `done`,
  `needs_input` (Muse asked you something in plain text, a widget, a
  non-empty gate/policy question, or stopped on a safety check; `question`
  holds it), `needs_approval`, `failed`, `timeout`. `send --text` prints the
  reply as plain text instead of JSON.


## Approvals and auto-approve

Muse's approval prompt (e.g. `network_access` to `uploads.github.com`) has
three choices: Allow once (`allow_once`), Always allow this site
(`allow_always`, the "forever" choice) and Deny (`deny`). `approve --always`
sends `allow_always`.

Auto-approve makes `wait` and `send --wait/--until-done` decide every pending
approval with `allow_always` and keep waiting for the turn instead of
exiting 4. When the separate `auto_allow_once` fallback toggle is on (and
auto-approve is on), an approval that offers no forever option is decided
with `allow_once` instead of being left for a human; the fallback applies
to every kind, never picks `options[0]`, and never uses session/today.
Each decision is logged on stderr with its real decision
(`auto-approved ID (allow_always|allow_once): ... [kind scope]`) and listed
in the JSON result as `auto_approved` (`approval_id`, `title`, `kind`,
`scope`, `decision`). Questions (`needs_input`) still exit 4: they can't
be auto-answered. An approval with neither option, or a failed decide, is
reported in `auto_approve_errors` and still exits 4 with `needs_approval`.
An approval that offers no forever option is warned about at most once
per id; the warning names its title, kind, scope and offered options.

```bash
muse-cli auto-approve status   # {"auto_approve": "always"|"off", "auto_allow_once": true|false, ...}
muse-cli auto-approve on       # persistent, in the active profile's config.json
muse-cli auto-approve off
muse-cli auto-approve once on|off   # the allow_once fallback toggle (default off)
MUSE_AUTO_APPROVE=always|off   # env override for one shell/process
MUSE_AUTO_ALLOW_ONCE=on|off    # env override for the fallback, one shell/process
muse-cli wait ... --auto-approve | --no-auto-approve   # per call (send too)
muse-cli wait ... --auto-allow-once | --no-auto-allow-once   # per call (send too)
muse-cli approve --all --always   # approve everything pending now, forever
muse-cli approvals --approve-all  # same
```

Precedence (each toggle separately): flag, then its env var, then the
config. Auto-approve defaults to off; the fallback defaults to off.

On the user's Grok Bot box auto-approve is ON for the default profile (the
user enabled it permanently); check with `muse-cli auto-approve status` and do not turn it off
unless the user asks.

## Profiles (several Muse logins)

Every command reads one profile: its cookies, config (auto-approve etc.) and
chat state. With no flag and no env var it is `default`, the original
`~/.config/muse-cli/` (the user's main Muse; never move or edit its files by
hand). A named profile is `~/.config/muse-cli/profiles/NAME/` (folder 700,
cookies 600). Names: letters, digits, `.`, `-`, `_` (no leading/trailing `.`).

```bash
muse-cli auth list                       # offline: profiles, active one (*), cookies or not
muse-cli --profile work auth export      # log a second account in (same Chrome steps as 2b)
muse-cli --profile work status
MUSE_CLI_PROFILE=work muse-cli send "hello" --until-done
muse-cli --profile work auto-approve on  # per-profile; new profiles start with it off
```

`--profile` goes before the subcommand and wins over `MUSE_CLI_PROFILE`.
Errors and help print the active profile's real cookie path and the exact
`muse-cli --profile NAME ...` command to run. For a named profile, use its
path wherever 2b/2c say `~/.config/muse-cli/cookies.txt`.

## System Files (fs)

Paths are relative to the System Files root (the agent home: AGENTS.md,
MEMORY.md, agents/, config/, memory/, workspace/ ...). Absolute paths and
`..` are rejected by the server; a leading `/` is stripped for you.

```bash
muse-cli fs ls [PATH] [-l] [-a] [--json]           # System Files (agent home); "" or / is the root
muse-cli fs tree memory --depth 3                 # recursive listing
muse-cli fs stat MEMORY.md
muse-cli fs cat config/home.yaml                  # text to stdout (binary refused unless --binary)
muse-cli fs get workspace/imagine_media/x.mp4 -o ./out   # download (-r for folders)
muse-cli fs find hello                            # search by name substring
muse-cli fs put ./notes.md docs/notes.md          # upload (-r for folders, -n no-clobber)
echo hi | muse-cli fs write data/hi.txt           # stdin -> file (--append)
muse-cli fs edit docs/notes.md --replace OLD NEW  # or no flags: opens $EDITOR
muse-cli fs mkdir data/new ; muse-cli fs mv a b [-f] ; muse-cli fs rm PATH [-r] --yes
```

Writes (`put`, `write`, `edit`, `mkdir`, `mv`, `rm`) change files Muse reads
(MEMORY.md, SOUL.md, config/*). Confirm with the user before touching existing
files; `rm` requires `--yes`.

## Telegram bot

General always routes to Muse Main (session_id=None). Private topics are off by default; `/topics on|off|status` controls the feature, and the saved value in `telegram-state.json` takes precedence over the `MUSE_TG_TOPICS=1` environment default. When enabled, the bot tries to configure Bot API 10.5 private topics, user topic creation, and the sidebar at startup; rejected settings leave ordinary Main chat available. Missing or ambiguous topic metadata, including message_thread_id=1, fails closed to Main. Only explicitly confirmed non-General topics receive side sessions isolated by profile, chat, and topic ID. Topic service updates keep titles and open/closed state without sending them to Muse. /new in General does not create a session; in a topic it resets that side session. /topic lists mappings and /topic clear unbinds the current topic.

Operate Muse from Telegram (chat with streamed replies, buttons for Muse's
questions, photos/files into System Files `telegram-inbox/`, chats,
approvals, fs, feed, goals, ideas, usage, profiles, update). One-time setup
on the machine that runs it, after creating a bot with @BotFather:

```bash
muse-cli telegram setup             # token at a hidden prompt (or piped on stdin, never an argument);
                                    # then send `/start CODE` to the bot to pair the owner
muse-cli telegram install-service   # systemd unit, Restart=always (root; --user for a user unit)
muse-cli telegram status            # config, allowed users, token/service and topic/sidebar state
muse-cli telegram run               # foreground instead of a service
```

Config is `telegram.json` (mode 600) in the active profile's folder; use
`--profile NAME` before `telegram` for another login. Bot commands: /help
/status /stop /chats /main /new /topics /topic /history /unread /rename /pin /unpin /archive
/unarchive /delete /approvals /autoapprove /watch /files /fs /feed /goals
/goal /ideas /usage /wake /profile /login /update /raw. Auto-approve is on by
default in the bot (allow_always). The allow_once fallback is off by
default; enable it with `/autoapprove once on` (stored in
`telegram-state.json`, mirrored to the profile's `config.json`, effective
in the running bot); check both
toggles with `/autoapprove once status`. `muse-cli auto-approve once on|off`
writes only `config.json` and does not change the bot (not even after a
restart); `muse-cli telegram status` reports the bot's stored value. `muse-cli stop [--thread ID]` stops
Muse's current turn from the terminal (`chat.cancel`).

## Escape hatch

`muse-cli raw <method> --body '{...}' [--param k=v] [--query k=v] [-o FILE]`
calls any of the 457 gateway methods in `routes.json`. Prefer the named
commands above; use raw only for methods with no wrapper.

## Gotchas

- Muse can pause a requested action for human approval. Direct the user to
  the Muse app or the full-screen terminal picker (`F2` to reopen). Review
  the details and scope before choosing; changed requests require a new
  selection, and expired requests cannot be answered. A card with no
  choices is not actionable.
- `Ctrl+T` (or clicking **Call Muse**) calls Muse over ICE-TCP and `Ctrl+T`
  again hangs up. Starting needs the chat
  view open with no overlay; hanging up works anywhere. Run
  `MUSE_CLI_VOICE_COSMOS=0 muse-cli tui` to check the audio path with local
  loopback. Both modes need the `voice` extra on Python 3.11+: the one-line
  installers include it, and otherwise the first call installs it before
  connecting (`pip install 'muse-cli[voice] @ git+https://github.com/ssabv/muse-cli.git@zh-cn'` by hand).
  macOS uses the default microphone and speaker with built-in echo
  cancellation (allow microphone access for the terminal); Windows takes the
  same path but is untested. Cosmos uses temporary echo-cancel devices on
  compatible Linux setups and
  falls back to the regular devices when unavailable. Check
  `~/.config/muse-cli/tui.log` for echo-cancellation setup errors.
- `send` returns `{"sent": true, "reply": {...}}`, polling history until the
  reply lands (up to `--wait`). If `reply` is missing, the agent was slower
  than the wait: the message still landed, confirm with `history`. The reply
  is matched as a genuine answer, not background chatter.
- `send --wait 0` is fire-and-forget (no polling).
- `send --download DIR` keeps waiting after the reply until the thread has been
  quiet for 15 s (so it always takes at least that long), because generated
  images and videos arrive as separate messages after the text. The wait stops
  at `--wait`; if that comes first the result has a `download_note` and files
  may be missing.
- `idea-exec --thread` may be ignored by the server; the run can land in the
  main chat.
- Muse Mail, the Trusted Network (`peers`), Space templates, and single-message
  deletion are enabled per account/VM. `email` failing with
  `email_not_enabled` or `email_upstream_rejected` (`emailMailboxNotFound`,
  exit 3) means the account has no Muse Mail, not a broken install. `peers`
  prints `availability: "disabled"` and a note when the Trusted Network is off.
- `delete-turn` deletes a whole turn and works on current VMs;
  `delete-message` deletes one message when enabled (otherwise exits 3 with
  `chat.delete_message is disabled`).
- `connector-reconnect` on a multi-account connector (such as `github` or
  `gmail`) requires `--account <account-id>` (get ids from `connector <id>`).
- `space-side-chat` accepts either a Space UUID or its slug from `spaces`.
  `space-template tables` defaults to the server's 110 s timeout.
- `export-data` writes the user's entire agent data (workspace, chats) to
  disk. It takes about 20 s for a few hundred MB. Run it only when asked, and
  keep the ZIP private.
- Running `muse-cli` with no command opens the full-screen app (or the plain
  chat without Bun) and blocks on the terminal. From an agent, always pass an explicit command such as `status` or
  `send`.
- In `muse-cli tui`, users press `Ctrl+G` (or click the 🎙 in the message box)
  to dictate, and the same again to stop or cancel. Microphone audio is sent
  to Voyager for transcription and the final text is inserted for editing.
  On macOS and Windows it opens the microphone through PortAudio from the
  `voice` extra, installed on first use, and macOS needs microphone access for
  the terminal. Linux uses `arecord` (alsa-utils), or PortAudio without it.
  Dictation errors appear in the TUI.
- `history` without `--thread` reads the main chat only.
- `invite` prints "none yet" until the code exists. The code is created
  when the Invite friends sheet is opened in the app, or by `invite
  --create` (POST /api/hatch/invite, only sent when there is no code yet).
- `usage` goes to muse.ai with cookies only (no VM connection), so it still works
  while the VM sleeps. The first run after a web app deploy may take a few
  seconds while it re-finds the action id in the JS bundle.
- Agent media shows up as `sandbox://workspace/...` paths, often in a
  separate `delta.presentation` event after the text reply. `download` looks
  up a message id or seq in the last `--limit` messages (main chat unless
  `--thread`); existing files are skipped unless `-f`.
- The gateway API is unversioned. Whole classes of calls failing at once means
  the protocol drifted: see `docs/PROTOCOL.md` for the re-derivation notes,
  don't guess at crypto or framing.
- A WebSocket upgrade HTTP 502, 503, or 504 is retried automatically. It is
  not an expired login. In the full-screen app, press R to retry or L to read
  the browser login again if needed.
- Respect rate limits. Writes (send, react, execute, session ops) act as the
  user in their agent: announce them before running, never loop them.
- A stderr line `A new release of muse-cli is available` is an upgrade
  notice, not a failed command: the `zh-cn` branch has a newer version.
  Upgrade with `muse-cli update`, which also refreshes this skill
  (`muse-cli update --skill` refreshes only the skill). The check runs at
  most once a day, shows updates in the full-screen app too, and never
  changes the install by itself. `MUSE_NO_UPDATE_CHECK=1` silences it.
