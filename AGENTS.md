# muse-cli agent notes

## Layout

- `src/muse_cli/` is the package: `cli.py` (commands), `gateway.py` (auth,
  Noise transport), `conn.py` (the shared warm connection with heartbeat and
  reconnect, used by both `wait` and the Telegram bot), plus `routes.json` and `desc0.bin`/`desc1.bin` data files.
- `telegram/tgbot.py` is `muse-cli telegram` (bot loop, commands, systemd unit) and
  `telegram/tgapi.py` its Telegram Bot API client and formatting (curl_cffi, no bot
  framework). The CLI registers it via `telegram.add_telegram_parser`. Bot logic calls
  shared helpers via `telegram/backend.py` (`deliver`,
  `run_wait`, `session_op`, `status_data`, ...), never the CLI's print paths.
  Tests drive it with fakes in `tests/test_telegram.py`.
- `pyproject.toml` holds all packaging metadata (hatchling). Keep its static
  version field in sync with `__version__` in `src/muse_cli/__init__.py`.
- Maintain the Telegram integration on `ssabv/muse-cli:zh-cn`. `nikships/muse-cli:main`
  is the upstream for merges, and `thoitiettxl-cyber/muse-cli` supplied the original bot.
  Install the `zh-cn` branch explicitly.
- Profiles: `--profile NAME` / `MUSE_CLI_PROFILE`. `default` is
  `~/.config/muse-cli/` and must never move; named profiles are
  `~/.config/muse-cli/profiles/NAME/`. Code reads `cli.CONFIG_DIR`,
  `CONFIG_FILE`, `COOKIES_FILE` at call time (set by `activate_profile`);
  never capture them at import. `update.json` (update check) stays global.
- No CI: there are no GitHub Actions workflows (the account has no Actions
  minutes). Run tests locally before pushing.

## Rule for agents driving Muse from an agent: never poll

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
  and checks the turn state on the server on a cadence, not only when a
  gap is suspected: every 60 s an unconditional safety-net state check
  runs on a separate short subscription (8 s budget) even on a healthy
  stream, and every 20 s without scoped progress the stream is ended
  and resubscribed, which replays the current state and re-settles (a
  mid-turn state re-read, not a no-op); the watchdog (20 s without
  scoped progress) and the reconnect-storm switch are additional
  triggers, so a turn that ended while the stream was deaf is reported
  at once with its final replies. A live terminal
  after `running` ends a turn at once with no history proof (a replayed
  `completed` or suspect terminal needs history proof); `interrupted`
  after `running` exits 2 with no history proof; `cancelled`/`canceled`
  are retained from the pre-existing cancel flow, not live-measured.
  A standalone `wait` (no `--after-seq`) started after a cancel exits 2
  (new in 0.6.1; 0.6.0 returned 124): the replayed `interrupted` is
  accepted only when the boundary was read from history and no user
  message is newer than it. An explicit `--after-seq` wait (and `send
  --wait`, the Telegram bot) never treats a replayed, older cancel as
  failure; it keeps waiting (124 at its timeout).
  Reconnects are quiet; only after
  about a minute without Muse does stderr get one `wait: can't reach Muse`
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

- `src/muse_cli/cli.py`: argparse setup (`main()`), every `cmd_*` command,
  config loading, and `auth export` (direct Firefox read anywhere, Chromium on macOS,
  `agent-browser` elsewhere).
- `src/muse_cli/browsers.py`: direct read of the muse.ai login from Firefox (any OS) or
  Chromium browsers on macOS (`auth export`), no network.
- `src/muse_cli/gateway.py`: `Gateway` client (tokens, Noise transport,
  request/subscribe/download), `AuthError`, `GatewayError`, `load_cookies`.
- `src/muse_cli/chat.py`: the plain interactive REPL (`muse-cli chat`, and
  bare `muse-cli` when the full-screen app can't run).
- `src/muse_cli/tui.py`: launcher for the full-screen app (`muse-cli tui`,
  bare `muse-cli` on a terminal with Bun). Copies `src/muse_cli/tui` to
  `~/.cache/muse-cli/tui/<hash>`, runs `bun install`, then the app.
- `src/muse_cli/tui/`: the full-screen app, TypeScript on OpenTUI (React) and
  Bun. It is the one non-Python part, and talks to muse.ai only through
  `src/muse_cli/bridge.py`, a JSON-lines process over pipes. `demo.py` is the
  made-up backend for `--demo`. Read `docs/TUI.md` before changing the
  protocol.
- `src/muse_cli/update.py`: daily version notice for the `zh-cn` branch and
  `muse-cli update`, which also refreshes an installed skill.
- `src/muse_cli/bridge.py`: the TUI's backend process: one JSON-lines request
  per method (`METHODS`), emitting `chat`, `approvals`, `dictation` and
  `voice_call` events. It also polls approvals and owns the dictation and
  call sessions.
- `src/muse_cli/audio.py`: recorder command lines (`arecord`, or `ffmpeg`
  with ALSA/AVFoundation), starting and terminating one. Shared by dictation
  and the Linux call path, so keep one implementation.
- `src/muse_cli/dictation.py`: `Ctrl+G` dictation: Voyager token, the ASR
  WebSocket, 16 kHz mono PCM in 80 ms frames, and the final transcript. It
  opens the microphone like a call: `arecord` with the ALSA tools on Linux,
  otherwise PortAudio (`devices.Input`) resampled from 48 kHz.
- `src/muse_cli/media.py`: WebRTC audio for calls on aiortc
  (`Call`, `Session`, `Loopback`, `Echo`), ALSA and PortAudio device paths,
  and `attach()`, which produces this side's offer.
- `src/muse_cli/voice_call.py`: Cosmos call signaling: media endpoint, the
  ULLC JOIN payload (hand-written Thrift), `voice.end_call`, and the
  `VoiceCall` worker behind the TUI.
- `src/muse_cli/ice_tcp.py`: ICE-TCP candidates and RFC 4571 framing for the
  Cosmos media path, patched onto aiortc's transport.
- `src/muse_cli/extras.py`: installs the `voice` extra into the running
  environment (pip, or uv for a uv tool) the first time a call needs it. The
  installers install this fork; calls and dictation install the extra on
  first use when it is missing.
- `src/muse_cli/update.py`: daily zh-cn branch update notice and `muse-cli update`,
  which also refreshes an installed skill.
- `src/muse_cli/skill.py`: copies the bundled `SKILL.md` to
  `~/.agents/skills/muse-cli` (`MUSE_CLI_SKILLS` overrides the root). The wheel
  carries `skills/muse-cli/SKILL.md` as `muse_cli/SKILL.md` via
  `force-include` in `pyproject.toml`, so keep that mapping.
- `src/muse_cli/routes.json`, `desc0.bin`, `desc1.bin`: the 457 gateway
  methods and the protobuf descriptors for the framing. Generated data, so do
  not hand-edit.
- `src/muse_cli/__init__.py` and `pyproject.toml`: both define the release
  version and must be kept in sync.
- `tests/`: `unittest` tests, no network needed.
- `scripts/extract_routes.py`: regenerates `routes.json`, `desc0.bin` and
  `desc1.bin` from the live web bundle (needs a working login). Run it instead
  of editing those files.
- `skills/muse-cli/SKILL.md`: the agent skill that `install.sh` copies to
  `~/.agents/skills/muse-cli`.
- `install.sh` and `install.ps1`: one-line installers (curl | bash, and
  PowerShell irm | iex). Each installs uv, the CLI with `uv tool`, the skill,
  and Bun when missing. `install.sh` hands off to `install.ps1` in Git Bash.
  Keep `install.ps1` ASCII and free of `exit` (it runs inside the user's
  session under `iex`), and keep both minimum Bun versions equal to
  `MIN_BUN` in `tui.py` (`tests/test_installers.py` checks).
- `site/`, `firebase.json`, `.firebaserc`: static landing page for Firebase
  Hosting project `muse-cli-web`. No workflow deploys it.

## Development environment

- Run from a checkout: `uv run muse-cli --help`
- Real commands need a logged-in cookie file at
  `~/.config/muse-cli/cookies.txt`. Without it they exit with an
  `auth error`. Use unit tests and `--help` for checks that must not touch the
  user's account.
- State lives in `~/.config/muse-cli/` (`config.json`, `cookies.txt`, `tokens.json`,
  `chat.json`, `chat_history`, `update.json`).
- Environment variables: `MUSE_VM_ID` (skip VM discovery), `MUSE_NODE_ID`
  (fixed device id), `MUSE_NO_UPDATE_CHECK=1` (silence the update notice),
  `MUSE_CLI_SKILLS` (skills root used by `update`, same as `install.sh`),
  `MUSE_CLI_UI=plain` (bare `muse-cli` opens the plain chat),
  `MUSE_CLI_TUI_DIR` (run the app from this directory instead of the cache),
  `MUSE_CLI_DEMO=1` (same as `tui --demo`). The installers also read
  `MUSE_CLI_NO_LAUNCH=1` (do not open the app) and `MUSE_CLI_NO_BUN=1`
  (skip Bun).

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
`scope`, `decision`). The shared helper is `choose_auto_decision` in
`wait.py`, used by both `make_auto_approver` (`cli.py`) and
`Bot.approve_forever` (`tgbot.py`). Questions (`needs_input`) still exit
4: they can't be auto-answered. An approval with neither option, or a
failed decide, is reported in `auto_approve_errors` and still exits 4 with
`needs_approval`. An approval that offers no forever option is warned
about at most once per id (a `warned` set that gates only the warning);
the warning names its title, kind, scope and offered options. If the
monitor and a turn present the same approval at once, the second caller
waits up to 15 seconds for the in-flight claim to resolve instead of
ending the turn as `needs_approval`; if the claim fails or times out,
the second caller decides it itself. Approvals carry no session id
(`approvals.snapshot` has none), so auto-approve may decide an approval
Muse did not scope to this session.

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
config. Auto-approve defaults to off; the fallback defaults to off. The
Telegram bot defaults auto-approve to on and the fallback to off;
`/autoapprove once on|off|status` toggles the fallback, stored in
`telegram-state.json` and mirrored to the profile's `config.json`, and
takes effect in the running bot. The bot only ever reads its own
`telegram-state.json` value: `muse-cli auto-approve once on|off` writes
only `config.json` and changes `wait`/`send`, not the bot (not even after
a restart); use `/autoapprove once on|off` for the bot.
`muse-cli telegram status` reports the bot's stored `auto_allow_once`
value. In the bot, an approval auto-approve cannot decide (no forever
option with the fallback off, or deny-only) gets buttons for the choices
Muse offers (Always allow, or Allow once, and Deny).

## Cutting a release

There is no PyPI and no CI. A release is a version bump on the `zh-cn` branch;
`install.sh` and `muse-cli update` install `git+https://github.com/ssabv/muse-cli.git@zh-cn`
on `zh-cn`, and the daily update notice compares the installed version with
`__version__` in `src/muse_cli/__init__.py` on `zh-cn`. When asked to "cut a
release", "publish a new version", or similar, follow these steps in order.
Stop and report if any step fails.

1. **Pick the version.** Use the `0.6.1+zh.N` scheme: increment `N` for each
   zh-cn release unless the user directs a different base version. Confirm the
   version with the user, then check whether an optional tag is unused:

   ```bash
   git fetch --tags github
   git tag -l 'v*'
   ```

   For feature or route changes, keep the relevant docs in sync:
   - `README.md` (usage and development tree)
   - `skills/muse-cli/SKILL.md` (command list and gotchas)
   - the `--help` text in `cli.py`
   - `docs/PROTOCOL.md`, if you learn a new server quirk
   - the 457-route count in the README, skill, and `site/index.html`, if
     `routes.json` changes

2. **Check the working tree.** Be on `zh-cn`, up to date with `github/zh-cn`
   (`ssabv/muse-cli`), with no uncommitted changes
   (`git status -sb`). Git author identity must already be configured; never
   set it yourself.

3. **Bump the version** in both `src/muse_cli/__init__.py` and the static
   `version` field in `pyproject.toml`.

4. **Test locally** (no CI will do it for you):

   ```bash
   uv run --no-project --with-editable . --with pytest pytest -q tests
   rm -rf /tmp/muse-release && uv venv -q /tmp/muse-release
   uv pip install -q --python /tmp/muse-release/bin/python .
   /tmp/muse-release/bin/muse-cli --version   # must print the new version
   rm -rf /tmp/muse-release
   ```

5. **Commit and push the bump to zh-cn.** This is the release:
   installs and `muse-cli update` pick it up from zh-cn.

   ```bash
   git commit -am "chore(release): bump version to X.Y.Z"
   git push github zh-cn
   ```

6. **Optional: tag and create a GitHub release** on the fork:

   ```bash
   git tag -a vX.Y.Z -m "muse-cli X.Y.Z"
   git push github vX.Y.Z
   gh release create vX.Y.Z -R ssabv/muse-cli --target zh-cn --title "muse-cli X.Y.Z" --generate-notes
   ```

7. **Verify it is live:**

   ```bash
   curl -fsSL https://raw.githubusercontent.com/ssabv/muse-cli/zh-cn/src/muse_cli/__init__.py | grep __version__
   uv tool run --from git+https://github.com/ssabv/muse-cli.git@zh-cn muse-cli --version
   ```

   raw.githubusercontent.com can cache for a few minutes; retry before
   assuming failure. Report the commit (and release, if made) links.

### If something goes wrong

- **Bad version pushed to zh-cn:** fix forward with a new patch version; don't
  force-push `zh-cn`.
- **Wrong tag:** ask the user before deleting and re-pushing it
  (`git tag -d vX.Y.Z && git push github :refs/tags/vX.Y.Z`, and
  `gh release delete vX.Y.Z -R ssabv/muse-cli` if a release exists).

### Don't

- Don't build for or upload to PyPI (`twine`, `uv publish`, publish
  workflows), and don't add a PyPI install path back to `install.sh`,
  `update.py`, the skill, or the README.
- Don't add GitHub Actions workflows unless the user asks; there are no
  minutes for them.
