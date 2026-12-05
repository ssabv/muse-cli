#!/usr/bin/env bash
# muse-cli installer: CLI (from the zh-cn branch, via uv) + agent skill.
# No browser needed afterwards. Never installs from PyPI or upstream.
# Usage: curl -fsSL https://raw.githubusercontent.com/ssabv/muse-cli/zh-cn/install.sh | bash
#   no curl yet: wget -qO- https://raw.githubusercontent.com/ssabv/muse-cli/zh-cn/install.sh | bash
set -u

REPO_URL="${MUSE_CLI_REPO:-https://github.com/ssabv/muse-cli.git@zh-cn}"
RAW_URL="${MUSE_CLI_RAW:-https://raw.githubusercontent.com/ssabv/muse-cli/zh-cn}"
# Skill target: MUSE_CLI_SKILLS wins; on a Grok Bot box use the shared skill
# folder every assistant can read; otherwise the generic agents path.
GROKBOT_WORKFLOWS="/home/box/agent-data/workflows"
if [ -n "${MUSE_CLI_SKILLS:-}" ]; then
  SKILL_DIR="$MUSE_CLI_SKILLS"
elif [ -d "$GROKBOT_WORKFLOWS" ]; then
  SKILL_DIR="/home/box/skill-assets"
else
  SKILL_DIR="$HOME/.agents/skills"
fi
BIN_NAME="muse-cli"   # 'muse' clashes with Muse Code, don't use it
LEGACY_BIN="${MUSE_CLI_BIN:-$HOME/bin}/$BIN_NAME"

fail() { echo "install failed: $1" >&2; exit 1; }

# Fresh Debian/Ubuntu (and Fedora, Arch, Alpine) images often lack curl, git
# or CA certificates; uv needs git to install from the fork. Install whatever
# is missing with the system package manager (sudo when not root).
need=""
command -v curl >/dev/null || need="$need curl"
command -v git >/dev/null || need="$need git"
[ -e /etc/ssl/certs/ca-certificates.crt ] || [ -d /etc/pki/tls/certs ] || need="$need ca-certificates"
if [ -n "$need" ]; then
  SUDO=""
  if [ "$(id -u)" -ne 0 ]; then
    command -v sudo >/dev/null || fail "missing:$need. Install them (no sudo found) and rerun"
    SUDO="sudo"
  fi
  echo "installing system packages:$need"
  if command -v apt-get >/dev/null; then
    $SUDO apt-get update -qq && $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $need
  elif command -v dnf >/dev/null; then
    $SUDO dnf install -y -q $need
  elif command -v pacman >/dev/null; then
    $SUDO pacman -Sy --noconfirm --needed $need
  elif command -v apk >/dev/null; then
    $SUDO apk add --no-cache $need
  elif command -v zypper >/dev/null; then
    $SUDO zypper -n install $need
  else
    fail "missing:$need and no known package manager; install them and rerun"
  fi || fail "could not install:$need"
fi
command -v curl >/dev/null || fail "curl not found"
command -v git >/dev/null || fail "git not found"

if ! command -v uv >/dev/null; then
  echo "installing uv"
  curl -fsSL https://astral.sh/uv/install.sh | sh || fail "uv install failed"
  export PATH="$HOME/.local/bin:$PATH"
fi
command -v uv >/dev/null || fail "uv not found after install"

echo "installing $BIN_NAME with uv from $REPO_URL"
uv tool install --upgrade "git+$REPO_URL" || fail "uv tool install failed"

# Older installers wrote a launcher into ~/bin that runs a git checkout's
# cli.py; it would shadow the new command and break once the checkout updates.
if [ -f "$LEGACY_BIN" ] && grep -q "cli.py" "$LEGACY_BIN" 2>/dev/null; then
  rm -f "$LEGACY_BIN"
  echo "removed old launcher at $LEGACY_BIN"
fi

mkdir -p "$SKILL_DIR/muse-cli"
SKILL_TARGET="$SKILL_DIR/muse-cli/SKILL.md"
SKILL_TMP="$(mktemp "$SKILL_DIR/muse-cli/.SKILL.md.XXXXXX")" || fail "could not create temporary skill file"
if ! curl -fsSL "$RAW_URL/skills/muse-cli/SKILL.md" -o "$SKILL_TMP"; then
  rm -f "$SKILL_TMP"
  fail "skill download failed"
fi
if [ ! -s "$SKILL_TMP" ]; then
  rm -f "$SKILL_TMP"
  fail "skill download was empty"
fi
mv -f "$SKILL_TMP" "$SKILL_TARGET" || {
  rm -f "$SKILL_TMP"
  fail "could not replace installed skill"
}
echo "skill installed at $SKILL_DIR/muse-cli"
if [ -z "${MUSE_CLI_SKILLS:-}" ] && [ -d "$GROKBOT_WORKFLOWS" ]; then
  echo "Grok Bot box: skills are registered by an assistant, not by copying files."
  echo "  Ask your assistant to register (or refresh) the muse-cli skill from"
  echo "  $SKILL_DIR/muse-cli/SKILL.md; it then loads for every assistant."
fi

BIN_DIR="$(uv tool dir --bin 2>/dev/null || echo "$HOME/.local/bin")"
# uv prints the bin dir with a literal ".." inside; normalize it so the PATH
# check below compares real paths.
[ -d "$BIN_DIR" ] && BIN_DIR="$(cd "$BIN_DIR" && pwd)"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "NOTE: $BIN_DIR is not on your PATH; run 'uv tool update-shell' or use $BIN_DIR/$BIN_NAME" ;;
esac

# The pipe owns stdin. Reopen stdout's terminal device for Bun's keyboard input;
# Bun on macOS cannot watch the generic /dev/tty alias with kqueue.
if [ -t 1 ] && [ -z "${CI:-}" ] && [ "${MUSE_CLI_NO_LAUNCH:-}" != 1 ] &&
    { tty_path="$(tty <&3)"; } 3>&1 && { exec 3<"$tty_path"; } 2>/dev/null; then
  echo "Opening $BIN_NAME..."
  if [ "${MUSE_CLI_UI:-}" = plain ]; then
    exec "$BIN_DIR/$BIN_NAME" chat <&3 3<&-
  fi
  exec "$BIN_DIR/$BIN_NAME" tui <&3 3<&-
fi

echo
echo "muse-cli is installed. Log in once before any other command."
if [ "$(uname -s)" = "Darwin" ]; then
  echo "On a Mac, log in at https://muse.ai/ in Chrome, Brave, Arc or Edge, then:"
  echo "  1. $BIN_NAME auth export"
  echo "     macOS asks once to let \`security\` use the browser's Safe Storage key."
  echo "     Click Allow. No Node.js or debugging port is needed."
  echo "     Success looks like:"
  echo "       saved N muse.ai cookies to ~/.config/muse-cli/cookies.txt (from chrome (Default))"
  echo "  2. $BIN_NAME status"
  echo
  echo "Using Safari, or the export does not work? Copy cookies by hand:"
  echo "    DevTools (F12) → Application → Cookies → https://muse.ai"
  echo "    One line in ~/.config/muse-cli/cookies.txt (hatch_sess is required):"
  echo "      hatch_sess=VALUE; other_name=other_value"
  echo "    chmod 600 ~/.config/muse-cli/cookies.txt"
  echo "    $BIN_NAME status"
else
  echo "Chrome shares its cookies after you turn on remote debugging"
  echo "in the window where you are logged in to muse.ai."
  echo
  if command -v agent-browser >/dev/null 2>&1; then
    ab_ver="$(agent-browser --version 2>/dev/null || echo found)"
    echo "agent-browser: already installed ($ab_ver)"
  else
    echo "agent-browser: not installed. auth export needs it to read Chrome."
    if command -v npm >/dev/null 2>&1; then
      echo "  npm is available. Run:"
      echo "    npm i -g agent-browser"
      echo "    agent-browser --version"
    else
      echo "  Node.js is not on PATH (no npm)."
      echo "    1. Install Node.js LTS from https://nodejs.org"
      echo "    2. Open a new terminal"
      echo "    3. npm i -g agent-browser"
      echo "    4. agent-browser --version"
    fi
    echo "  If npm says EACCES, it cannot write to its global bin directory."
    echo "  Use an npm prefix you own, or the same rights you use for other global npm tools."
  fi
  echo
  echo "Then, in the Google Chrome window you already use for muse.ai:"
  echo "  1. Paste this in the address bar and open it:"
  echo "       chrome://inspect/#remote-debugging"
  echo "     Turn on remote debugging"
  echo "     (\"Allow remote debugging for this browser instance\")."
  echo "     Needs Chrome 144 or newer. Leave Chrome open."
  echo "  2. Open https://muse.ai/ in that same window and log in."
  echo "     Leave that tab in front. The export reads the active tab."
  echo "  3. $BIN_NAME auth export"
  echo "     If Chrome asks to allow the connection, click Allow."
  echo "     If the command failed before that click, run it again."
  echo "     Success looks like:"
  echo "       saved N muse.ai cookies to ~/.config/muse-cli/cookies.txt"
  echo "  4. $BIN_NAME status"
  echo
  echo "Stay in that Chrome. A second Chrome started with --remote-debugging-port"
  echo "is a different profile and does not have your muse.ai login."
  echo
  echo "The export command prints this same fix when it fails. Two other cases:"
  echo "  - \"daemon already running\": agent-browser close && $BIN_NAME auth export"
  echo "  - no Node, or you do not want remote debugging on: copy cookies by hand"
  echo "    DevTools (F12) → Application → Cookies → https://muse.ai"
  echo "    One line in ~/.config/muse-cli/cookies.txt (hatch_sess is required):"
  echo "      hatch_sess=VALUE; other_name=other_value"
  echo "    chmod 600 ~/.config/muse-cli/cookies.txt"
  echo "    $BIN_NAME status"
fi
echo
echo "Then, in the Google Chrome window you already use for muse.ai:"
echo "  1. Paste this in the address bar and open it:"
echo "       chrome://inspect/#remote-debugging"
echo "     Turn on remote debugging"
echo "     (\"Allow remote debugging for this browser instance\")."
echo "     Needs Chrome 144 or newer. Leave Chrome open."
echo "  2. Open https://muse.ai/ in that same window and log in."
echo "     Leave that tab in front. The export reads the active tab."
echo "  3. $BIN_NAME auth export"
echo "     If Chrome asks to allow the connection, click Allow."
echo "     If the command failed before that click, run it again."
echo "     Success looks like:"
echo "       saved N muse.ai cookies to ~/.config/muse-cli/cookies.txt"
echo "  4. $BIN_NAME status"
echo
echo "Stay in that Chrome. A second Chrome started with --remote-debugging-port"
echo "is a different profile and does not have your muse.ai login."
echo
echo "The export command prints this same fix when it fails. Two other cases:"
echo "  - \"daemon already running\": agent-browser close && $BIN_NAME auth export"
echo "  - no Node, or you do not want remote debugging on: copy cookies by hand"
echo "    DevTools (F12) → Application → Cookies → https://muse.ai"
echo "    One line in ~/.config/muse-cli/cookies.txt (hatch_sess is required):"
echo "      hatch_sess=VALUE; other_name=other_value"
echo "    chmod 600 ~/.config/muse-cli/cookies.txt"
echo "    $BIN_NAME status"
echo
echo "Full write-up: https://github.com/ssabv/muse-cli/tree/zh-cn#log-in-once"
echo
echo "Updates: in a terminal, $BIN_NAME notices a newer version on the zh-cn branch once a day."
echo "Upgrade with: $BIN_NAME update"
echo "Telegram bot (run Muse from Telegram): $BIN_NAME telegram setup"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    # Make the command available in new terminals automatically.
    uv tool update-shell >/dev/null 2>&1 || true
    echo "NOTE: open a new terminal (or run: export PATH=\"$BIN_DIR:\$PATH\") before using $BIN_NAME"
    ;;
esac
