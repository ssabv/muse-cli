"""muse-cli: CLI for your personal muse.ai agent. No browser needed after cookie export.

One-time setup:
  1. Log in at https://muse.ai/ in Chrome, Brave, Arc or Edge.
  2. muse-cli auth export   # saves session cookies locally (chmod 600)
On Linux/Windows `auth export` needs agent-browser and Chrome remote debugging
instead; it prints those steps when something is missing.

Then: muse-cli status | muse-cli threads | muse-cli history | muse-cli send "hello" | ...
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.parse

from . import __version__, browsers
from .gateway import (Gateway, AuthError, GatewayError, RETRYABLE_UPGRADE_STATUS,
                      create_invite, fetch_access_token, fetch_hatch_token, media_path,
                      fetch_invite, fetch_session_info, fetch_subscription,
                      redeem_invite_code, load_cookies)
from .update import cmd_update, finish_update_check, start_update_check

# -- Profiles -------------------------------------------------------------------
# The `default` profile is the original layout, ~/.config/muse-cli/{config.json,
# cookies.txt,chat.json}, and never moves. A named profile is a sibling login
# at ~/.config/muse-cli/profiles/NAME/ with its own copies of those files.
DEFAULT_PROFILE = "default"
PROFILE_ENV = "MUSE_CLI_PROFILE"
_PROFILE_RE = re.compile(r"^(?!\.)[A-Za-z0-9._-]{1,64}(?<!\.)$")


def base_config_dir():
    """~/.config/muse-cli, resolved now (so a changed HOME is honored)."""
    return os.path.expanduser("~/.config/muse-cli")


def validate_profile_name(name):
    """Return NAME if it is a safe slug ([A-Za-z0-9._-], 1-64 chars, no leading/trailing '.'), else raise ValueError."""
    if not isinstance(name, str) or not _PROFILE_RE.match(name):
        raise ValueError(
            f"invalid profile name {name!r}: use 1-64 letters, digits, '.', '-' or '_' (not starting or ending with '.')")
    return name


def resolve_profile(flag=None, environ=None):
    """Active profile name: --profile flag, then $MUSE_CLI_PROFILE, then `default`."""
    if flag is not None:
        return validate_profile_name(flag)
    env = (os.environ if environ is None else environ).get(PROFILE_ENV)
    if env is not None and env.strip():
        return validate_profile_name(env.strip())
    return DEFAULT_PROFILE


def profile_dir(name):
    name = validate_profile_name(name)
    if name == DEFAULT_PROFILE:
        return base_config_dir()
    return os.path.join(base_config_dir(), "profiles", name)


def profile_paths(name):
    d = profile_dir(name)
    return {"dir": d, "config": os.path.join(d, "config.json"),
            "cookies": os.path.join(d, "cookies.txt"), "chat": os.path.join(d, "chat.json")}


PROFILE = DEFAULT_PROFILE
CONFIG_DIR = base_config_dir()
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
COOKIES_FILE = os.path.join(CONFIG_DIR, "cookies.txt")


def activate_profile(name):
    """Point CONFIG_DIR/CONFIG_FILE/COOKIES_FILE at profile NAME. Creates nothing."""
    global PROFILE, CONFIG_DIR, CONFIG_FILE, COOKIES_FILE
    paths = profile_paths(name)
    PROFILE = name
    CONFIG_DIR, CONFIG_FILE, COOKIES_FILE = paths["dir"], paths["config"], paths["cookies"]
    return paths


def ensure_config_dir():
    """Create the active profile's folder. Named profiles get mode 700; the
    default folder is created exactly as before (it predates profiles)."""
    if PROFILE == DEFAULT_PROFILE:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        return CONFIG_DIR
    os.makedirs(os.path.dirname(CONFIG_DIR), mode=0o700, exist_ok=True)
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)
    return CONFIG_DIR


def cli_cmd(rest):
    """`muse-cli REST` as the user should type it for the active profile."""
    if PROFILE == DEFAULT_PROFILE:
        return f"muse-cli {rest}"
    return f"muse-cli --profile {PROFILE} {rest}"


def _read_json(path):
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def list_profiles():
    """Every profile (default first, then profiles/*), read-only: no network, no writes."""
    names = [DEFAULT_PROFILE]
    pdir = os.path.join(base_config_dir(), "profiles")
    try:
        found = sorted(n for n in os.listdir(pdir)
                       if os.path.isdir(os.path.join(pdir, n)) and _PROFILE_RE.match(n)
                       and n != DEFAULT_PROFILE)
    except OSError:
        found = []
    names += found
    if PROFILE not in names:
        names.append(PROFILE)
    rows = []
    for n in names:
        paths = profile_paths(n)
        try:
            has_cookies = os.path.getsize(paths["cookies"]) > 0
        except OSError:
            has_cookies = False
        cfg = _read_json(paths["config"])
        rows.append({"name": n, "active": n == PROFILE, "dir": paths["dir"],
                     "exists": os.path.isdir(paths["dir"]), "cookies": has_cookies,
                     "cookies_file": paths["cookies"],
                     "auto_approve": str(cfg.get("auto_approve") or "off").lower()})
    return rows


def cmd_auth_list(args):
    rows = list_profiles()
    if getattr(args, "json", False):
        out({"active": PROFILE, "profiles": rows})
        return
    width = max(len(r["name"]) for r in rows)
    for r in rows:
        mark = "*" if r["active"] else " "
        state = "cookies" if r["cookies"] else ("no cookies" if r["exists"] else "not created")
        print(f"{mark} {r['name']:<{width}}  {state:<11}  {r['dir']}")


def load_config():
    import secrets
    cfg = {}
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE) as fh:
            cfg = json.load(fh)
    changed = False
    # A named profile never borrows another profile's login: a config copied
    # from elsewhere still reads this profile's cookies.
    cf = cfg.get("cookies_file")
    if (PROFILE != DEFAULT_PROFILE and cf and cf != COOKIES_FILE
            and os.path.abspath(cf).startswith(base_config_dir() + os.sep)):
        cfg["cookies_file"] = COOKIES_FILE
    cfg.setdefault("cookies_file", COOKIES_FILE)
    if "vm_id" not in cfg and os.environ.get("MUSE_VM_ID"):
        cfg["vm_id"] = os.environ["MUSE_VM_ID"]
    if "node_id" not in cfg:
        if os.environ.get("MUSE_NODE_ID"):
            cfg["node_id"] = os.environ["MUSE_NODE_ID"]
        else:
            cfg["node_id"] = secrets.token_hex(8)
            changed = True
    if changed:
        ensure_config_dir()
        json.dump(cfg, open(CONFIG_FILE, "w"), indent=2)
    return cfg


def save_config(cfg):
    ensure_config_dir()
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(cfg, fh, indent=2)
    os.replace(tmp, CONFIG_FILE)


AUTO_APPROVE_ON = {"always", "on", "1", "true", "yes"}
AUTO_APPROVE_OFF = {"off", "0", "false", "no", "never", ""}


def auto_approve_setting(cfg, flag=None):
    """(enabled, source). Precedence: per-call flag, MUSE_AUTO_APPROVE, config.

    Enabled means: `wait` and `send --wait/--until-done` approve every pending
    approval with allow_always and keep waiting. Default is off.
    """
    if flag is not None:
        return bool(flag), "flag"
    env = os.environ.get("MUSE_AUTO_APPROVE")
    if env is not None:
        v = env.strip().lower()
        if v in AUTO_APPROVE_ON:
            return True, "env MUSE_AUTO_APPROVE"
        if v in AUTO_APPROVE_OFF:
            return False, "env MUSE_AUTO_APPROVE"
        raise ValueError(f"MUSE_AUTO_APPROVE must be always or off, not {env!r}")
    return str(cfg.get("auto_approve") or "off").lower() == "always", f"config {CONFIG_FILE}"


AUTO_ALLOW_ONCE_ON = {"on", "1", "true", "yes", "always"}
AUTO_ALLOW_ONCE_OFF = {"off", "0", "false", "no", "never", ""}


def auto_allow_once_setting(cfg, flag=None):
    """(enabled, source). Precedence: per-call flag, MUSE_AUTO_ALLOW_ONCE, config.

    Enabled means: when auto-approve is on, an approval that offers no
    forever option is decided with allow_once instead of being left for a
    human. Default is off. The config value is a bool (or an on/off word);
    the env var follows the same on/off words as MUSE_AUTO_APPROVE.
    """
    if flag is not None:
        return bool(flag), "flag"
    env = os.environ.get("MUSE_AUTO_ALLOW_ONCE")
    if env is not None:
        v = env.strip().lower()
        if v in AUTO_ALLOW_ONCE_ON:
            return True, "env MUSE_AUTO_ALLOW_ONCE"
        if v in AUTO_ALLOW_ONCE_OFF:
            return False, "env MUSE_AUTO_ALLOW_ONCE"
        raise ValueError(f"MUSE_AUTO_ALLOW_ONCE must be on or off, not {env!r}")
    v = cfg.get("auto_allow_once", False)
    if isinstance(v, bool):
        return v, f"config {CONFIG_FILE}"
    return str(v).strip().lower() in AUTO_ALLOW_ONCE_ON, f"config {CONFIG_FILE}"


def cmd_auto_approve(args):
    cfg = load_config()
    once_state = getattr(args, "once_state", None)
    if once_state is not None and args.state != "once":
        raise ValueError(f"unexpected {once_state!r}: use `auto-approve once on|off|status`")
    if args.state in ("on", "always"):
        cfg["auto_approve"] = "always"
        save_config(cfg)
    elif args.state == "off":
        cfg["auto_approve"] = "off"
        save_config(cfg)
    elif args.state == "once" and once_state in ("on", "off"):
        cfg["auto_allow_once"] = once_state == "on"
        save_config(cfg)
    enabled, source = auto_approve_setting(cfg)
    once_enabled, once_source = auto_allow_once_setting(cfg)
    out({"auto_approve": "always" if enabled else "off", "source": source,
         "config": cfg.get("auto_approve") or "off",
         "env": os.environ.get("MUSE_AUTO_APPROVE"),
         "auto_allow_once": once_enabled, "once_source": once_source,
         "once_config": cfg.get("auto_allow_once", False),
         "once_env": os.environ.get("MUSE_AUTO_ALLOW_ONCE")})


def connect(cfg):
    if not os.path.exists(cfg["cookies_file"]):
        raise AuthError(
            f"no cookies at {cfg['cookies_file']}. Run `{cli_cmd('auth export')}` "
            "after logging in at https://muse.ai/ in your browser, "
            "and follow the setup steps it prints.")
    cookies = load_cookies(cfg["cookies_file"])
    if not cookies.strip():
        raise AuthError(f"cookies file {cfg['cookies_file']} is empty; run `{cli_cmd('auth export')}`")
    key = (hashlib.sha256(cookies.encode()).hexdigest(), cfg.get("vm_id"), _token_file())
    cached = _TOKENS.get(key) or _cached_tokens(cookies)
    if cached and cfg.get("vm_id") in (None, cached["vm_id"]):
        try:
            return Gateway(cookies, vm_id=cached["vm_id"], access_token=cached["access_token"],
                           hatch_token=cached["hatch_token"])
        except AuthError:
            raise
        except TimeoutError:
            raise
        except GatewayError as e:
            if e.status in RETRYABLE_UPGRADE_STATUS:
                raise
        except Exception:
            pass
        _TOKENS.pop(key, None)
        _drop_tokens()
    vm_id = cfg.get("vm_id") or fetch_session_info(cookies)["vm_id"]
    access_token = fetch_access_token(cookies)
    hatch_token = fetch_hatch_token(cookies, access_token, vm_id)
    gw = Gateway(cookies, vm_id=vm_id, access_token=access_token, hatch_token=hatch_token)
    tokens = {"vm_id": gw.vm_id, "access_token": getattr(gw, "access_token", None),
              "hatch_token": getattr(gw, "hatch_token", None)}
    if tokens["hatch_token"]:
        _TOKENS[key] = tokens
        _save_tokens(cookies, tokens)
    return gw


_TOKENS = {}   # active-profile token cache: cookie hash + configured VM id + profile path
TOKEN_TTL = 15 * 60


def _token_file():
    """Resolve the token cache in the active profile, not at import time."""
    return os.path.join(CONFIG_DIR, "tokens.json")


def _cached_tokens(cookies):
    """Read recent tokens for the same cookies from this profile's cache."""
    try:
        with open(_token_file()) as fh:
            data = json.load(fh)
        age = time.time() - data["at"]
        if data["key"] == hashlib.sha256(cookies.encode()).hexdigest() and 0 <= age < TOKEN_TTL:
            return {k: str(data[k]) for k in ("vm_id", "access_token", "hatch_token")}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _save_tokens(cookies, tokens):
    """Persist short-lived credentials privately in the active profile."""
    path = _token_file()
    try:
        ensure_config_dir()
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w") as fh:
            json.dump(dict(tokens, key=hashlib.sha256(cookies.encode()).hexdigest(), at=time.time()), fh)
        os.replace(tmp, path)
    except OSError:
        pass


def _drop_tokens():
    try:
        os.remove(_token_file())
    except OSError:
        pass


def out(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _parse_browser_doc(stdout):
    """agent-browser prints a JSON envelope, sometimes after a warning line."""
    text = (stdout or "").strip()
    if not text:
        return None
    blobs = [text]
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line not in blobs:
            blobs.append(line)
    for blob in blobs:
        try:
            doc = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if isinstance(doc, dict):
            return doc
    return None


def _interpret_browser(returncode, stdout, stderr, require_json):
    """Turn one agent-browser invocation into data, or raise RuntimeError.

    `tab <id>` confirms success with a human line (`✓ Title` plus the URL)
    and exit 0. That is not a failure. A real failure is `success: false`
    or a non-zero exit.
    """
    doc = _parse_browser_doc(stdout) or _parse_browser_doc(stderr)
    if isinstance(doc, dict) and doc.get("success") is False:
        raise RuntimeError(str(doc.get("error") or "unknown error")[:400])
    if isinstance(doc, dict):
        data = doc.get("data")
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            return {"items": data}
        if "cookies" in doc or "tabs" in doc:
            return doc
        return data if isinstance(data, dict) else (doc if doc.get("success") else {})
    text = (stderr or stdout or "").strip()
    if returncode == 0 and not require_json:
        return {}
    raise RuntimeError(text[:400] or f"exit {returncode}")


def _browser_run(argv, require_json=True):
    """Run agent-browser and return the JSON envelope's data.

    On failure the tool prints {"success": false, "error": ...}. Some versions
    exit 0 anyway, some exit non-zero; trust the envelope when it is there.
    """
    import subprocess
    r = subprocess.run(argv, capture_output=True, text=True)
    return _interpret_browser(r.returncode, r.stdout, r.stderr, require_json)


def _export_error_kind(err):
    e = (err or "").lower()
    if "daemon already running" in e:
        return "daemon"
    if ("no running chrome" in e or "remote-debugging" in e
            or "auto-launch failed" in e or "auto-connect" in e):
        return "debug"
    if err == "no muse.ai tab open in Chrome":
        return "tab"
    # A page title from agent-browser means Chrome already answered.
    if "https://muse.ai" in e or e.startswith("✓") or e.startswith("connected to chrome"):
        return "connected"
    return "other"


def _print_hand_copy():
    print("Copy the login by hand instead:", file=sys.stderr)
    print("  1. In Chrome, open https://muse.ai/ and log in.", file=sys.stderr)
    print("  2. DevTools (F12) → Application → Cookies → https://muse.ai", file=sys.stderr)
    print(f"  3. Write one line to {COOKIES_FILE}", file=sys.stderr)
    print("       hatch_sess=VALUE; other_name=other_value", file=sys.stderr)
    print("     hatch_sess is required. Separate cookies with '; '.", file=sys.stderr)
    if PROFILE != DEFAULT_PROFILE and not os.path.isdir(CONFIG_DIR):
        print(f"     Create its folder first: mkdir -p -m 700 {CONFIG_DIR}", file=sys.stderr)
    print(f"  4. chmod 600 {COOKIES_FILE}", file=sys.stderr)
    print(f"  5. {cli_cmd('status')}", file=sys.stderr)


def _print_chrome_debug_steps():
    print("Turn on remote debugging so muse-cli can read the muse.ai cookies.", file=sys.stderr)
    print("Do this in the Chrome window where you already use muse.ai:", file=sys.stderr)
    print(file=sys.stderr)
    print("  1. Open chrome://inspect/#remote-debugging", file=sys.stderr)
    print("  2. Turn on remote debugging", file=sys.stderr)
    print('     ("Allow remote debugging for this browser instance").', file=sys.stderr)
    print("  3. Open https://muse.ai/ and log in. Leave that tab open.", file=sys.stderr)
    print(f"  4. Run `{cli_cmd('auth export')}` again.", file=sys.stderr)
    print("     If Chrome asks to allow the connection, click Allow.", file=sys.stderr)
    print("     If this command already failed, run it again after Allow.", file=sys.stderr)
    print(file=sys.stderr)
    print("Stay in that same window. A second Chrome started with", file=sys.stderr)
    print("--remote-debugging-port is another profile and has no muse.ai login.", file=sys.stderr)
    print(file=sys.stderr)
    print("Success looks like:", file=sys.stderr)
    print(f"  saved N muse.ai cookies to {COOKIES_FILE}", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy()


def _print_need_agent_browser():
    print("agent-browser is not installed, so muse-cli cannot read Chrome's cookies.", file=sys.stderr)
    print(file=sys.stderr)
    print("  1. Install Node.js LTS if `node --version` fails: https://nodejs.org", file=sys.stderr)
    print("  2. Open a new terminal, then:", file=sys.stderr)
    print("       npm i -g agent-browser", file=sys.stderr)
    print("       agent-browser --version", file=sys.stderr)
    print(f"  3. Run `{cli_cmd('auth export')}` again and follow the Chrome steps it prints.",
          file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy()


def _print_export_failure(err):
    kind = _export_error_kind(err)
    print("cookie export failed.", file=sys.stderr)
    if kind == "daemon":
        print("agent-browser is still running from an earlier attempt. Close it, then retry:", file=sys.stderr)
        print("  agent-browser close", file=sys.stderr)
        print(f"  {cli_cmd('auth export')}", file=sys.stderr)
        print(file=sys.stderr)
        _print_chrome_debug_steps()
        return
    if kind == "debug":
        _print_chrome_debug_steps()
        return
    if kind == "tab":
        print("Chrome is connected, but no muse.ai tab is open.", file=sys.stderr)
        print("Open https://muse.ai/, log in, leave that tab open, and run", file=sys.stderr)
        print(f"`{cli_cmd('auth export')}` again.", file=sys.stderr)
        return
    if kind == "connected":
        print("Chrome is connected and the muse.ai tab is open.", file=sys.stderr)
        print("Remote debugging is already on. The cookie read did not come back.", file=sys.stderr)
        print(f"Run `{cli_cmd('auth export')}` again. If Chrome asks, click Allow.", file=sys.stderr)
        print(file=sys.stderr)
        _print_hand_copy()
        return
    print(err, file=sys.stderr)
    print(file=sys.stderr)
    print(f"Check both of these, then run `{cli_cmd('auth export')}` again:", file=sys.stderr)
    print("  - chrome://inspect/#remote-debugging has remote debugging on", file=sys.stderr)
    print("  - https://muse.ai/ is open in that same Chrome and you are logged in", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy()


def _browser_cookies():
    """Read muse.ai cookies from the user's Chrome via agent-browser.

    Auto-connect attaches to the real profile. A fresh browser has no login,
    so this never falls back to launching one.
    """
    base = ["agent-browser", "--headed", "--auto-connect"]
    last_err = "unknown error"
    for attempt in range(3):
        try:
            # Cookies follow the active tab: focus a muse.ai tab first,
            # else the export comes back empty even when logged in.
            data = _browser_run(base + ["tab", "list", "--json"])
            tabs = data.get("tabs", []) if isinstance(data, dict) else []
            muse_tabs = [t for t in tabs
                         if isinstance(t, dict) and "muse.ai" in (t.get("url") or "")
                         and (t.get("id") or t.get("tabId"))]
            if not muse_tabs:
                return None, "no muse.ai tab open in Chrome"
            tab_id = (muse_tabs[0].get("id") or muse_tabs[0].get("tabId")
                      or muse_tabs[0].get("targetId"))
            # Switching tabs prints a human confirmation unless --json is set.
            # Exit 0 is success either way; the cookies read is the next call.
            _browser_run(base + ["tab", tab_id, "--json"], require_json=False)
            data = _browser_run(base + ["cookies", "get", "--json"])
            raw = []
            if isinstance(data, list):
                raw = data
            elif isinstance(data, dict):
                for key in ("cookies", "items"):
                    if isinstance(data.get(key), list):
                        raw = data[key]
                        break
            jar = [c for c in raw if isinstance(c, dict) and "muse.ai" in (c.get("domain") or c.get("url") or "")]
            return jar, None
        except RuntimeError as e:
            last_err = str(e)
            # Missing debug port and a stuck daemon will not change on retry.
            if _export_error_kind(last_err) in ("debug", "daemon") or attempt == 2:
                return None, last_err
            time.sleep(2)
    return None, last_err


def _print_need_browser_login(err):
    print(f"Could not read a muse.ai login from your browser: {err}", file=sys.stderr)
    print(file=sys.stderr)
    if browsers.supported():
        print("Log in at https://muse.ai/ in Firefox, Chrome, Brave, Arc or Edge, then run", file=sys.stderr)
        print("`muse-cli auth export` again. macOS may ask to let `security` use", file=sys.stderr)
        print("the browser's Safe Storage key; click Allow.", file=sys.stderr)
    else:
        print("Log in at https://muse.ai/ in Firefox, then run `muse-cli auth export` again.",
              file=sys.stderr)
        print("Firefox can stay open, and nothing else needs installing.", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy()


def cmd_auth_export(args):
    ensure_config_dir()
    choice = getattr(args, "browser", None) or "auto"
    jar, source = None, "Chrome"
    if choice != "agent-browser":
        print("Reading muse.ai cookies from your browser...", file=sys.stderr)
        try:
            jar, source = browsers.read_cookies(choice)
        except browsers.BrowserCookieError as e:
            if choice != "auto":
                print(f"cookie export failed: {e}", file=sys.stderr)
                sys.exit(1)
            if shutil.which("agent-browser") is None:
                _print_need_browser_login(e)
                sys.exit(1)
            print(f"({e}; trying agent-browser)", file=sys.stderr)
    if jar is None:
        if shutil.which("agent-browser") is None:
            _print_need_agent_browser()
            sys.exit(1)
        print("Reading muse.ai cookies from Chrome...", file=sys.stderr)
        jar, err = _browser_cookies()
        if jar is None:
            _print_export_failure(err)
            sys.exit(1)
    # Never clobber a working login with an empty or logged-out jar.
    now = time.time()
    if not any(c["name"] == "hatch_sess" and c.get("value")
               and (float(c.get("expires") or 0) <= 0 or float(c["expires"]) > now)
               for c in jar):
        print(f"{source} answered, but the cookies do not include a valid hatch_sess "
              "(non-empty and unexpired).", file=sys.stderr)
        print("That cookie is set only after you log in at https://muse.ai/.", file=sys.stderr)
        print(f"Log in, leave the muse.ai tab open, and run `{cli_cmd('auth export')}` again.",
              file=sys.stderr)
        print(f"Left {COOKIES_FILE} unchanged.", file=sys.stderr)
        sys.exit(1)
    lines = ["# Netscape HTTP Cookie File"]
    for c in jar:
        dom = c["domain"]
        lines.append("\t".join([
            dom, "TRUE" if dom.startswith(".") else "FALSE", c.get("path", "/"),
            "TRUE" if c.get("secure") else "FALSE",
            str(int(c.get("expires", 0) or 0)), c["name"], c["value"],
        ]))
    if os.path.exists(COOKIES_FILE):
        os.replace(COOKIES_FILE, COOKIES_FILE + ".bak")
    # Create the file at 0600 so the cookies are never readable by others,
    # not even between the write and a later chmod.
    fd = os.open(COOKIES_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"saved {len(jar)} muse.ai cookies to {COOKIES_FILE}"
          + (f" (from {source})" if source != "Chrome" else ""))


def status_data(gw):
    """VM id, session count, unread counts and identity (what `status` prints)."""
    sess = gw.call_json("sessions.list")
    unread = gw.call_json("chat.unread_count")
    ident = gw.call_json("identity")
    return {"vm_id": gw.vm_id, "sessions": len(sess.get("sessions", [])),
            "unread": unread, "identity": ident}


def cmd_status(_args):
    gw = connect(load_config())
    try:
        out(status_data(gw))
    finally:
        gw.close()


_SCALE = {"": 1, "K": 10**3, "M": 10**6, "B": 10**9, "T": 10**12,
          "nghìn": 10**3, "triệu": 10**6, "tỷ": 10**9}
_TOKENS_LEFT_RE = re.compile(
    r"(?:còn\s*)?([\d][\d.,]*)\s*(K|M|B|T|nghìn|triệu|tỷ)?\s*tokens?(?:\s*left)?", re.I)


def parse_tokens_left(label):
    """'0% used (3B tokens left)' / 'Đã dùng 4% (còn 12 tỷ token)' -> 3e9 / 12e9."""
    if not label:
        return None
    m = _TOKENS_LEFT_RE.search(label)
    if not m:
        return None
    num = m.group(1)
    num = num.replace(",", "") if "." in num or num.count(",") != 1 else num.replace(",", ".")
    unit = m.group(2) or ""
    scale = _SCALE.get(unit.upper() if len(unit) == 1 else unit.lower(), 1)
    try:
        return int(round(float(num) * scale))
    except ValueError:
        return None


def summarize_usage(sub):
    """Flatten fetchSubscriptionAction's result into the numbers that matter.

    topupBalance/topupTotal are NOT tokens (a server-side unit; 120M of them
    showed as "3B tokens left"). The web app uses them only for the bar
    percent and prints the server's topupRowValueLabel verbatim, so do the
    same: percent from the ratio, token count parsed from the label.
    """
    tier = sub.get("tier") or {}
    usage = sub.get("usage") or {}
    resets = usage.get("resetsAt")
    total, balance = sub.get("topupTotal") or 0, sub.get("topupBalance") or 0
    value_label = sub.get("topupRowValueLabel")
    bonus = None
    if total > 0 and value_label is not None and value_label.strip():
        used = total - min(max(balance, 0), total)
        bonus = {"label": sub.get("topupRowLabel") or "Additional tokens",
                 "value_label": value_label,
                 "used_percent": round(100 * used / total),
                 "remaining_tokens": parse_tokens_left(value_label),
                 "balance_units": balance, "total_units": total}
    return {
        "plan": tier.get("name"), "tier": tier.get("tierCode"), "paid": tier.get("isPaid"),
        "label": sub.get("usageRowLabel"),
        "value_label": sub.get("usageRowValueLabel"),
        "state": usage.get("state"),
        "used_percent": usage.get("percentUsed"),
        "quota_status": usage.get("quotaStatus"),
        "resets_at": (time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(resets))
                      if resets else None),
        "status": sub.get("statusSubtitle"),
        "bonus_tokens": bonus,
        "upgrade": sub.get("entryPointCtaLabel"),
    }


def _human_tokens(n):
    for div, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= div:
            return f"{n / div:.1f}".rstrip("0").rstrip(".") + unit
    return str(n)


def fetch_usage(cfg):
    """The raw subscription object; caches the server action id in config."""
    if not os.path.exists(cfg["cookies_file"]):
        connect(cfg)  # raises the usual "run auth export" error
    sub, aid = fetch_subscription(load_cookies(cfg["cookies_file"]),
                                  action_id=cfg.get("subscription_action_id"))
    if cfg.get("subscription_action_id") != aid:
        cfg["subscription_action_id"] = aid
        ensure_config_dir()
        json.dump(cfg, open(CONFIG_FILE, "w"), indent=2)
    return sub


def usage_lines(u):
    """`usage` as human lines, from summarize_usage()."""
    lines = []
    head = u["label"] or u["plan"] or "Plan"
    if u["value_label"]:
        line = f"{head}: {u['value_label']}"
    elif u["used_percent"] is not None:
        line = f"{head}: {u['used_percent']}% used"
    else:
        line = f"{head}: {u['state'] or 'unknown'}"
    if u["resets_at"]:
        line += f" (resets {u['resets_at'][:16].replace('T', ' ')} {time.strftime('%Z')})"
    lines.append(line)
    if u["quota_status"] and u["quota_status"] != "SUFFICIENT":
        lines.append(f"  quota: {u['quota_status']}")
    b = u["bonus_tokens"]
    if b:
        lines.append(f"{b['label']}: {b['value_label']} (never expire)")
    else:
        lines.append("Additional tokens: none")
    if u["upgrade"] and not u["paid"]:
        lines.append("Upgrade: https://muse.ai/settings")
    return lines


def cmd_usage(args):
    sub = fetch_usage(load_config())
    if args.raw:
        out(sub)
        return
    u = summarize_usage(sub)
    if args.json:
        out(u)
        return
    for line in usage_lines(u):
        print(line)


def summarize_invite(d):
    """The invite fields that matter, from GET /api/hatch/invite."""
    reward = d.get("reward") if isinstance(d.get("reward"), dict) else None
    remaining = d.get("uses_remaining")
    if remaining is None and d.get("max_uses") is not None and d.get("use_count") is not None:
        remaining = max(d["max_uses"] - d["use_count"], 0)
    return {
        "state": d.get("invite_state"),
        "code": d.get("code"),
        "link": d.get("invite_link"),
        "max_uses": d.get("max_uses"),
        "used": d.get("use_count"),
        "uses_remaining": remaining,
        "reward": ({"title": reward.get("title"), "body": reward.get("body")} if reward else None),
        "offer": d.get("subtitle"),
        "share_text": d.get("share_text"),
        "redeemed_someone_elses_code": d.get("has_redeemed_invite_code"),
    }


def cmd_invite(args):
    cfg = load_config()
    if not os.path.exists(cfg["cookies_file"]):
        connect(cfg)  # raises the usual "run auth export" error
    cookies = load_cookies(cfg["cookies_file"])
    d = fetch_invite(cookies)
    if args.create and not d.get("code"):
        create_invite(cookies)
        d = fetch_invite(cookies)
    if args.raw:
        out(d)
        return
    s = summarize_invite(d)
    if args.json:
        out(s)
        return
    if s["code"]:
        print(f"Invite code: {s['code']}")
        if s["link"]:
            print(f"Link: {s['link']}")
        if s["uses_remaining"] is not None:
            extra = f" of {s['max_uses']}" if s["max_uses"] is not None else ""
            print(f"Uses left: {s['uses_remaining']}{extra}")
    else:
        print(f"Invite code: none yet (state {s['state']}). Open Invite friends in the "
              "muse.ai app once, or run `muse-cli invite --create`.")
    if s["reward"]:
        print(" ".join(x for x in (s["reward"]["title"], s["reward"]["body"]) if x))
    if s["offer"]:
        print(s["offer"])


def cmd_redeem(args):
    cfg = load_config()
    if not os.path.exists(cfg["cookies_file"]):
        connect(cfg)
    try:
        status, body = redeem_invite_code(load_cookies(cfg["cookies_file"]), args.code)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        sys.exit(2)
    if args.json:
        out({"status": status, **body})
    elif body.get("success"):
        print(f"Redeemed: {body.get('redemptionStatus') or 'ok'}")
    else:
        print(f"Not redeemed ({body.get('reason')}): {body.get('detail') or ''}".rstrip(": "))
    if not body.get("success"):
        sys.exit(1)


def session_rows(d, include_archived=False):
    """sessions.list -> the rows `threads` prints."""
    rows = [{
        "session_id": s.get("session_id"),
        "title": s.get("title"),
        "thread": s.get("is_thread"),
        "pinned": s.get("pinned"),
        "archived": s.get("archived"),
        "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(s.get("updated_at_ms", 0) / 1000)),
        } for s in d.get("sessions", [])]
    if not include_archived:
        rows = [r for r in rows if not r["archived"]]
    return rows


def cmd_threads(args):
    gw = connect(load_config())
    try:
        out(session_rows(gw.call_json("sessions.list"), include_archived=bool(args.archived)))
    finally:
        gw.close()


def fmt_event(e):
    p = e.get("payload", {}) if isinstance(e.get("payload"), dict) else {}
    role = p.get("role") or e.get("event_name")
    text = p.get("display_text") or p.get("content") or ""
    return {"seq": e.get("seq"), "role": role,
            "message_id": p.get("message_id") or e.get("message_id"),
            "text": text}


def cmd_history(args):
    gw = connect(load_config())
    try:
        params = {"limit": args.limit}
        if args.thread:
            params["session_id"] = args.thread
        d = gw.call_json("chat.history", body=params)
        events = d.get("chat_events", [])
        if args.download:
            res = []
            for e in events:
                for r in event_resources(e):
                    if r["path"] not in [x["path"] for x in res]:
                        res.append(r)
            d["downloads"] = save_resources(gw, res, args.download)
            if not args.raw:
                rows = [fmt_event(e) for e in events if (e.get("payload", {}) or {}).get("display_text")
                        or (e.get("payload", {}) or {}).get("content")]
                out({"messages": rows, "downloads": d["downloads"]})
                return
        if args.raw:
            out(d)
            return
        out([fmt_event(e) for e in events if (e.get("payload", {}) or {}).get("display_text")
             or (e.get("payload", {}) or {}).get("content")])
    finally:
        gw.close()


# -- files the agent produced -------------------------------------------------
# Assistant messages carry media as payload.data.{videos,images,...}[]
# entries ({path: "sandbox://workspace/...", mime, byte_len, variants:
# {original: "https://<vm>.metaaivm.com/media/raw/..."}}), and as
# sandbox:// links in fallback_text.
_SANDBOX_RE = re.compile(r"sandbox://[^\s)\]\"'>]+")


def resource_identity(item):
    """Canonical identity of one produced file, across its path spellings.

    The same file arrives as sandbox://workspace/x.zip in reply text and as
    https://<vm>/media/raw/workspace/x.zip in resources/variants; both map
    to /media/raw/workspace/x.zip, so dedupe on that, never on the raw
    string (string dedupe sent the file once per spelling).
    """
    try:
        return media_path(item)
    except (ValueError, AttributeError):
        path = item.get("path") if isinstance(item, dict) else item
        return str(path or "").split("?", 1)[0].rstrip("/")


def event_resources(ev):
    """List the downloadable files referenced by one history event."""
    p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    found = {}

    def add(item, kind):
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            return
        path = item.get("path") or (item.get("variants") or {}).get("original")
        if not path or not (path.startswith("sandbox://") or "/media/raw/" in path):
            return
        if item.get("missing"):
            return
        r = found.setdefault(resource_identity(item), {"path": path})
        if path.startswith("sandbox://") and not str(r.get("path", "")).startswith("sandbox://"):
            r["path"] = path    # prefer the sandbox spelling for downloads
        r.setdefault("kind", kind)
        for k in ("mime", "byte_len", "label", "variants"):
            if item.get(k) is not None:
                r[k] = item[k]

    data = p.get("data") if isinstance(p.get("data"), dict) else {}
    for key, val in data.items():
        if isinstance(val, list):
            for item in val:
                add(item, key.rstrip("s"))
        elif isinstance(val, dict) and val.get("path"):
            add(val, key)
    for src in (ev.get("resources"), p.get("resources")):
        for item in src or []:
            add(item, "resource")
    for text in (p.get("fallback_text"), data.get("fallback_text"),
                 p.get("display_text"), p.get("content")):
        if isinstance(text, str):
            for m in _SANDBOX_RE.findall(text):
                add(m, "link")
    return list(found.values())


def _local_name(path, directory):
    name = os.path.basename(urllib.parse.unquote(path.split("?", 1)[0]).rstrip("/"))
    if name in ("", ".", ".."):
        name = "download"
    return os.path.join(directory, name)


def save_resources(gw, resources, directory, overwrite=False):
    """Download each resource into directory; return one result row each."""
    os.makedirs(directory, exist_ok=True)
    rows = []
    for r in resources:
        dest = _local_name(r["path"], directory)
        row = {"path": r["path"], "file": os.path.abspath(dest)}
        if os.path.exists(dest) and not overwrite:
            row.update(skipped="exists", bytes=os.path.getsize(dest))
            rows.append(row)
            continue
        try:
            data = gw.download_file(r)
        except (GatewayError, TimeoutError, ValueError) as e:
            row["error"] = str(e)
            rows.append(row)
            continue
        tmp = dest + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        row["bytes"] = len(data)
        if r.get("byte_len") and r["byte_len"] != len(data):
            row["warning"] = f"expected {r['byte_len']} bytes"
        rows.append(row)
    return rows


def _history_events(gw, thread, limit):
    params = {"limit": limit}
    if thread:
        params["session_id"] = thread
    return gw.call_json("chat.history", body=params).get("chat_events", [])


def file_rows(events):
    """One row per file referenced by these history events (what `files` prints)."""
    rows = []
    for ev in events:
        p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
        for r in event_resources(ev):
            rows.append({"seq": ev.get("seq"),
                         "message_id": p.get("message_id") or ev.get("message_id"), **r})
    return rows


def cmd_files(args):
    gw = connect(load_config())
    try:
        out(file_rows(_history_events(gw, args.thread, args.limit)))
    finally:
        gw.close()


def cmd_download(args):
    gw = connect(load_config())
    try:
        ref = args.ref
        if ref.startswith("sandbox://") or "/media/raw/" in ref:
            resources = [{"path": ref}]
        else:
            # A message id or history seq: collect that message's files.
            resources = []
            for ev in _history_events(gw, args.thread, args.limit):
                p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
                ids = {str(ev.get("seq")), str(p.get("message_id") or ""),
                       str(ev.get("message_id") or ""), str(p.get("id") or "")}
                if ref in ids:
                    for r in event_resources(ev):
                        if r["path"] not in [x["path"] for x in resources]:
                            resources.append(r)
            if not resources:
                print(f"no files found for '{ref}' in the last {args.limit} messages"
                      + (f" of thread {args.thread}" if args.thread else " of the main chat")
                      + " (try --thread / --limit)", file=sys.stderr)
                sys.exit(1)
        rows = save_resources(gw, resources, args.output, overwrite=args.force)
        out(rows)
        if any("error" in r for r in rows):
            sys.exit(3)
    finally:
        gw.close()


def reply_relation(ev, payload):
    """Return the quoted message ID and whether the event references itself."""
    target = ev.get("reply_to_message_id") or payload.get("reply_to_message_id") or None
    mid = payload.get("message_id") or ev.get("message_id")
    # Proactive pushes point at themselves; a quote names another message.
    if target and target == mid:
        return None, True
    return target, False


def is_reply(ev, baseline):
    """True for a genuine assistant reply (not a proactive push).

    Proactive pushes (Telegram drafts, background task updates) are
    self-referential: reply_to_message_id equals the message's own id
    (see wait.is_self_referential for the live id forms). A genuine reply
    may carry reply_to pointing at the message it answers, so only a
    self-reference drops it — the same rule as
    replies_after (see wait.is_self_referential, pinned by test
    test_is_reply_agrees_with_replies_after). Note: is_reply is
    currently uncalled in src (chat.new_replies uses the same helper);
    it is kept, fixed, and tested so the two reply filters cannot
    drift apart silently."""
    if ev.get("event_name") != "message.assistant":
        return False
    if (ev.get("seq") or 0) <= baseline:
        return False
    p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    from .wait import is_self_referential
    if is_self_referential(ev)[0]:
        return False
    if not (p.get("display_text") or p.get("content")):
        return False
    # A reply still being written has no status yet (and display_text_ready
    # is already true), so its text is cut short; wait for "completed".
    if not p.get("status"):
        return False
    return True


# How often a waiting send re-reads history. A history read is one small
# unary call; at 4 s a finished reply sat unshown for up to 4 s.
POLL = 1
ACK_POLL = 0.1   # delivery-ack history checks: one cheap round trip each on a warm connection


def _accepts_track(gw):
    import inspect
    try:
        return "track" in inspect.signature(gw._open).parameters
    except (TypeError, ValueError):
        return False


def open_chat_stream(gw, body):
    # The reply is followed separately. Discard the stream frames in the mux.
    if _accepts_track(gw):
        return gw._open("chat.stream", body=body, track=False)
    return gw._open("chat.stream", body=body)


def deliver(gw, cfg, text, thread=None, ack_timeout=30, mark=None, *, strict_baseline=False):
    """Send TEXT on gw and wait for the delivery ack; returns (user_seq, stream_id).

    user_seq is None when no ack arrived within ack_timeout. Keep gw open
    until the turn is over: closing it early can drop the chat.stream request.
    """
    params = {"items": [{"type": "text", "text": text}],
              "node_id": cfg["node_id"], "capabilities": {}}
    if thread:
        params["session_id"] = thread
    # chat.history without session_id reads the main chat; with it, the
    # thread. Either way the scope matches where the reply will land.
    scope = {"session_id": thread} if thread else {}
    baseline = 0
    try:
        h = gw.call_json("chat.history", body={"limit": 1, **scope})
        evs = h.get("chat_events", [])
        if evs:
            baseline = max(e.get("seq") or 0 for e in evs)
    except (GatewayError, TimeoutError):
        if strict_baseline:
            raise
    mark = mark or (lambda name: None)
    mark("baseline")
    stream_sid = open_chat_stream(gw, params)
    mark("posted")
    # Wait for delivery: our message.user must show up in history with a
    # seq. Closing the connection before that can drop the message.
    from .wait import user_ack
    user_seq, ack_deadline = None, time.monotonic() + ack_timeout
    while user_seq is None and time.monotonic() < ack_deadline:
        try:
            h = gw.call_json("chat.history", body={"limit": 50, **scope})
            user_seq = user_ack(h.get("chat_events", []), baseline, text)
        except (GatewayError, TimeoutError):
            pass
        if user_seq is None:
            # A busy turn can take far longer than 30 s to surface the
            # interjection in history; poll gently while waiting it out.
            waited = ack_timeout - (ack_deadline - time.monotonic())
            time.sleep(min(POLL, ACK_POLL) if waited < 30 else 2)
    return user_seq, stream_sid

# With --download, how long the thread must stay quiet after the reply before
# send collects files. Generated media arrives as separate events well after
# the text (an image took ~20 s), so a short fixed sleep missed it.
SETTLE = 15


def cmd_send(args):
    cfg = load_config()
    gw = connect(cfg)
    scope = {"session_id": args.thread} if args.thread else {}
    try:
        user_seq, stream_sid = deliver(gw, cfg, args.text, args.thread, args.ack_timeout,
                                       strict_baseline=True)
    except BaseException:
        gw.close()
        raise
    # The sending connection stays open until we are done waiting, so the
    # chat.stream request is never torn down mid-turn.
    try:
        _send_finish(args, cfg, scope, user_seq, stream_sid, gw)
    finally:
        gw.close()


def _download_after_reply(cfg, scope, user_seq, directory, deadline):
    """Collect media that arrives after the text, within the caller's wait budget."""
    gw = connect(cfg)
    last_seq = user_seq
    quiet_since = time.monotonic()
    found = {}
    try:
        while True:
            history = gw.call_json("chat.history", body={"limit": 30, **scope})
            now = time.monotonic()
            for event in history.get("chat_events", []):
                seq = event.get("seq") or 0
                if seq > user_seq:
                    for resource in event_resources(event):
                        found.setdefault(resource["path"], resource)
                if seq > last_seq:
                    last_seq, quiet_since = seq, now
            quiet = now - quiet_since >= SETTLE
            if quiet or now >= deadline:
                break
            time.sleep(min(POLL, deadline - now, SETTLE - (now - quiet_since)))
        result = {"downloads": save_resources(gw, list(found.values()), directory)}
        if not quiet:
            result["download_note"] = ("chat was still active; check `muse-cli history --download` "
                                       "for any later files")
        return result
    finally:
        gw.close()


def _send_finish(args, cfg, scope, user_seq, stream_sid, gw=None):
    result = {"sent": True, "delivered": user_seq is not None, "user_seq": user_seq,
              "stream": stream_sid}
    if user_seq is None:
        result["note"] = f"no delivery ack within {args.ack_timeout}s; check `muse-cli history`"
        out(result)
        sys.exit(5)
    wait_s = 24 * 3600 if args.until_done else args.wait
    if not wait_s:
        out(result)
        return
    deadline = time.monotonic() + wait_s
    # Follow the turn on the connection that sent it (multiplexed): no new
    # connect + Noise handshake per subscription or history read.
    # The heartbeat replaces it if it dies silently, like `wait`'s own.
    own = conn = None
    if gw is not None and hasattr(gw, "lease"):
        own = _wait_connection(cfg)
        own.adopt(gw)
        own.start_heartbeat()
        conn = own.connect
    try:
        code, res = run_wait(cfg, args.thread, user_seq, wait_s, require_running=True,
                             auto_approve=args.auto_approve, connector=conn,
                             auto_allow_once=getattr(args, "auto_allow_once", None))
    finally:
        if own is not None:
            own.stop_heartbeat()
            if own.shared is not gw:
                own.reset()       # a replacement connection; cmd_send closes gw
    result.update(outcome=res["outcome"], status=res["status"], final_text=res["final_text"],
                  replies=res["replies"])
    for k in ("approvals", "auto_approved", "auto_approve_errors", "widgets", "question",
              "needs_input_reason"):
        if k in res:
            result[k] = res[k]
    if res["replies"]:
        r = res["replies"][-1]
        result["reply"] = {"seq": r["seq"], "role": "message.assistant",
                           "message_id": r["message_id"], "text": r["text"]}
    if args.download and res["replies"]:
        try:
            result.update(_download_after_reply(cfg, scope, user_seq, args.download, deadline))
        except (AuthError, GatewayError, TimeoutError) as e:
            result["download_error"] = str(e)
    if res["outcome"] == "timeout":
        result["note"] = f"turn not finished within {wait_s}s; run `muse-cli wait --after-seq {user_seq}`"
    if getattr(args, "plain_text", False):
        print(f"user_seq={user_seq}")
        _print_wait(res, False)
    else:
        out(result)
    sys.exit(code)


def decide_approval(gw, approval_id, decision):
    """The one call behind `approve`, `deny`, `approve --all` and auto-approve."""
    return gw.call_json("egress.approval.decide", path_params={"approval_id": approval_id},
                        body={"decision": decision})


def make_auto_approver(cfg, approved, errors, connector=None, allow_once=False):
    """Approver for Waiter: allow_always each new approval on its own connection
    (the subscription's reader owns the other one). When allow_once is on,
    an approval with no forever option is decided with allow_once instead
    of being left for a human. Logs to stderr, records successes in
    `approved` and failures in `errors`; returns handled ids. A skipped
    approval is warned about once per approver, but stays undecided."""
    from .wait import choose_auto_decision

    warned = set()

    def approve(items):
        done = []
        try:
            gw = (connector or connect)(cfg)
        except Exception as e:  # noqa: BLE001 - surface, then stop with exit 4
            for a in items:
                errors.append({"approval_id": a["approval_id"], "error": str(e)})
            return done
        try:
            for a in items:
                aid = a["approval_id"]
                decision = choose_auto_decision(a, True, allow_once)
                row = {"approval_id": aid, "title": a.get("title"), "kind": a.get("kind"),
                       "scope": a.get("scope"), "decision": decision}
                if decision is None:
                    if aid not in warned:
                        warned.add(aid)
                        errors.append({**row, "decision": None,
                                       "error": f"no forever option (offers {a.get('options')})"})
                        print(f"auto-approve SKIPPED {aid}: Muse offers no forever option "
                              f"{a.get('options')} [{a.get('kind')} {a.get('scope')}] "
                              f"{a.get('title')}", file=sys.stderr, flush=True)
                    continue
                try:
                    decide_approval(gw, aid, decision)
                except (GatewayError, TimeoutError) as e:
                    errors.append({**row, "error": str(e)})
                    print(f"auto-approve FAILED {aid}: {e}", file=sys.stderr, flush=True)
                    continue
                approved.append(row)
                done.append(aid)
                print(f"auto-approved {aid} ({decision}): {row['title']} "
                      f"[{row['kind']} {row['scope']}]", file=sys.stderr, flush=True)
        finally:
            gw.close()
        return done
    return approve


RECHECK_AFTER = 20      # watchdog: seconds without scoped progress before re-checking
WATCHDOG = RECHECK_AFTER
STATE_CHECK_BUDGET = 8  # one server state check may take at most this long (subscribe)
RECONNECT_BUDGET = 30   # one shared deadline for a storm of failed resubscribes
HISTORY_LIMITS = (200, 500, 1000)  # history window growth when has_more truncates
ONLINE_GRACE = 3        # Muse said "online" (idle) but no turn end followed within this
RESUB_PAUSE = 1.0       # pause before re-subscribing after a stream ended
FINAL_READ_FLOOR = 5    # floored budget for the final history read, independent
# of the (possibly expired) caller deadline; counted in the hang bound
LAG_WINDOW = 2.0        # after a `done` terminal with an empty final read,
# keep polling history this long for a just-landed reply
LAG_POLL = 0.25         # interval between lag-window history reads


CHECK_EVERY = 60        # safety net: re-read the turn state from the server this often


def task_state_info(gw, thread=None, timeout=STATE_CHECK_BUDGET, prefer_last=False):
    """The first scoped task.status event the server replays on
    chat.subscribe, with its full payload (root id, subagent count), or
    None. With prefer_last, the LAST scoped event instead: a replay can
    carry running then completed, and the freshest status is the current
    one. Callers that need the vocabulary decision use
    task_status_info on the event; task_state() keeps the string form."""
    from .wait import task_status_info
    found = []

    def on_record(line):
        try:
            ev = json.loads(line)
        except (ValueError, TypeError):
            return False
        if task_status_info(ev, thread) is not None:
            found.append(ev)
            return not prefer_last
        return False
    body = {"capabilities": ["chat_cancel", "delta_stream"]}
    if thread:
        body["session_id"] = thread
    gw.subscribe_raw("chat.subscribe", body=body, max_records=50, idle_timeout=timeout,
                     overall_timeout=timeout, on_record=on_record)
    if not found:
        return None
    return found[-1] if prefer_last else found[0]


def task_state(gw, thread=None, timeout=6):
    """Muse's current task status for the main chat or THREAD, as the server
    replays it on chat.subscribe (e.g. "running", "completed"), or None."""
    ev = task_state_info(gw, thread, timeout=timeout)
    if ev is None:
        return None
    from .wait import task_status_info
    info = task_status_info(ev, thread)
    return info["status"] if info else None


def _wait_connection(cfg, log=None):
    """The warm, heartbeat-checked connection a CLI wait runs on. Only an
    outage longer than a minute is reported on stderr (once), then its end.

    connect_timeout=30 caps each wait-path connect at 30 s (the shared
    60 s default would let one connect eat the whole hang bound)."""
    import logging
    from .conn import Muse
    log = log or logging.getLogger("muse_cli.wait")
    return Muse(cfg=cfg, log=log, connect_timeout=30,
                on_down=lambda err, secs: log.warning(
                    "wait: can't reach Muse for %.0fs (%s); still retrying", secs, err),
                on_up=lambda secs: log.warning("wait: reconnected to Muse after %.0fs", secs))


def run_wait(cfg, thread=None, after_seq=None, timeout=600, require_running=False,
             on_event=None, auto_approve=None, connector=None, approver=None,
             should_stop=None, recheck=None, recheck_after=None, log=None,
             auto_allow_once=None, check_every=None):
    """See _run_wait. Without a connector (the CLI), the wait runs on its own
    warm connection with a heartbeat (conn.Muse): a connection that dies
    silently is detected, replaced, and the subscription resumed."""
    import logging
    log = log or logging.getLogger("muse_cli.wait")
    own = None
    if connector is None:
        own = _wait_connection(cfg, log)
        own.start_heartbeat()
        connector = own.connect
    try:
        return _run_wait(cfg, thread, after_seq, timeout, require_running, on_event, auto_approve,
                         connector, approver, should_stop, recheck, recheck_after, log,
                         auto_allow_once, check_every)
    finally:
        if own is not None:
            own.close()


def _run_wait(cfg, thread=None, after_seq=None, timeout=600, require_running=False,
              on_event=None, auto_approve=None, connector=None, approver=None,
              should_stop=None, recheck=None, recheck_after=None, log=None,
              auto_allow_once=None, check_every=None):
    """See _run_wait_inner. Any unexpected failure inside the wait is
    reported as a timeout (exit 124), never a traceback exit 1: the
    exit-code contract is 0/2/4/124. AuthError is not unexpected: it is
    re-raised so the caller (main() -> exit 2, the Telegram turn caller
    -> "login expired, send /login") sees it; swallowing it as 124 would
    send every "124 -> retry" agent into an infinite loop on expired
    cookies. KeyboardInterrupt/SystemExit are BaseExceptions, so the
    `except Exception` below never catches them."""
    import logging
    from .wait import EXIT_TIMEOUT
    log = log or logging.getLogger("muse_cli.wait")
    try:
        return _run_wait_inner(cfg, thread, after_seq, timeout, require_running, on_event,
                               auto_approve, connector, approver, should_stop, recheck,
                               recheck_after, log, auto_allow_once, check_every)
    except AuthError:
        raise
    except Exception as e:  # noqa: BLE001 - the contract is exit codes, not tracebacks
        log.warning("wait: unexpected error (%s: %s); reporting timeout", type(e).__name__, e)
        return EXIT_TIMEOUT, {"outcome": "timeout", "status": None, "after_seq": after_seq,
                              "final_text": None, "replies": [],
                              "note": "wait failed internally; run `muse-cli wait` again"}


def _run_wait_inner(cfg, thread=None, after_seq=None, timeout=600, require_running=False,
                    on_event=None, auto_approve=None, connector=None, approver=None,
                    should_stop=None, recheck=None, recheck_after=None, log=None,
                    auto_allow_once=None, check_every=None):
    """Subscribe until the turn ends, a human is needed, or timeout.

    auto_approve: True/False per call, None to use MUSE_AUTO_APPROVE or the
    config (`muse-cli auto-approve`). When on, pending approvals are approved
    with allow_always and the wait goes on; questions still end it.
    auto_allow_once: True/False per call, None to use MUSE_AUTO_ALLOW_ONCE
    or the config (only when the built-in approver is used). When on (and
    auto-approve is on), an approval with no forever option is approved
    with allow_once instead of exiting 4. A caller-supplied approver is
    not affected by this value or by the env var.
    connector: callable(cfg) -> gateway (default `connect`). approver: replaces
    the built-in auto-approver when auto-approve is on. should_stop: callable
    polled every couple of seconds; True ends the wait early (outcome timeout).

    Turn-end detection never trusts one subscription alone:
    - a terminal status replayed before our turn was seen running is checked
      against chat.history (a reply after after_seq means the turn already
      ran and ended, e.g. a fast answer that finished before we subscribed);
      only `completed`/`interrupted` are proven terminal values, other
      strings need the same history proof (see muse_cli.wait);
    - when no SCOPED record arrives for recheck_after seconds (watchdog,
      20 s), or the stream ends, or recheck() returns True, the
      subscription is reopened on a fresh connection: the server replays
      the current task.status, so the state is re-read from the server
      instead of waiting forever. sessions.updated/tasks.updated and
      other-thread records are not progress and never reset the watchdog;
    - a dropped connection (detected by the connector's heartbeat) is
      replaced and the subscription reopened the same way, so a turn that
      ended during the gap is reported at once with its replies. A storm
      of failed resubscribes lasting RECONNECT_BUDGET (30 s) triggers one
      bounded state check instead of storming until the timeout;
    - every check_every seconds (CHECK_EVERY) the turn state is also read
      on a separate short subscription (8 s budget), plus chat.history
      when needed, while the main stream stays open: a missed turn end
      is caught even when the stream looks alive. A hung check never
      suppresses the next cadence check.

    All duration enforcement uses the monotonic clock. Returns
    (exit_code, result). The final replies are re-read from chat.history
    on a fresh connection (the subscription's reader thread still owns
    the old one).
    """
    from .wait import (Waiter, replies_after, exit_code, outcome_of, needs_input_reason,
                       question_of, in_scope, FAILED)
    import logging
    import threading
    log = log or logging.getLogger("muse_cli.wait")
    check_every = CHECK_EVERY if check_every is None else check_every
    scope = {"session_id": thread} if thread else {}
    enabled, _src = auto_approve_setting(cfg, auto_approve)
    # An explicitly supplied allow_once value is used as-is, without
    # evaluating MUSE_AUTO_ALLOW_ONCE (a bot turn supplies its resolved
    # state toggle here; a bad env value must not kill the turn). The env
    # is evaluated only when the built-in approver will actually be used
    # and no explicit value was supplied. A caller-supplied approver
    # embodies its own allow_once policy, so the env is not evaluated
    # for it either.
    if auto_allow_once is not None:
        once_enabled = bool(auto_allow_once)
    elif approver is None:
        once_enabled, _once_src = auto_allow_once_setting(cfg, auto_allow_once)
    else:
        once_enabled = False
    approved, approve_errors = [], []
    conn = connector or connect
    recheck_after = RECHECK_AFTER if recheck_after is None else recheck_after
    deadline = time.monotonic() + timeout
    if enabled:
        approver = approver or make_auto_approver(cfg, approved, approve_errors, connector=conn,
                                                  allow_once=once_enabled)
    else:
        approver = None

    def history_replies(limit=None, floor=0.1, cap=None):
        """Replies after after_seq, capped at the newest seq read.

        The window grows (200/500/1000) while the server says has_more
        and the oldest event is still newer than after_seq: a truncated
        window must not hide a reply that landed before it. FLOOR is the
        minimum budget for one read: the final read passes
        FINAL_READ_FLOOR so an expired caller deadline cannot collapse
        its timeout to 0.1 s (which the gateway reports as 'no response'
        even when it is healthy). CAP bounds the budget (lag-window
        polls)."""
        for lim in HISTORY_LIMITS:
            if limit is not None:
                lim = limit
            g = conn(cfg)
            try:
                budget = max(floor, deadline - time.monotonic())
                if cap is not None:
                    budget = min(budget, max(cap, 0.1))
                kw = {"body": {"limit": lim, **scope},
                      "timeout": budget}
                if hasattr(g, "_retry"):  # SharedConn: retries respect the deadline
                    kw["_deadline"] = time.monotonic() + budget
                resp = g.call_json("chat.history", **kw)
                evs = resp.get("chat_events", []) or []
            finally:
                g.close()
            upto = max((e.get("seq") or 0 for e in evs if isinstance(e, dict)), default=None)
            out = replies_after(evs, after_seq, upto=upto)
            if limit is not None or not resp.get("has_more") or not evs:
                return out
            oldest = min((e.get("seq") or 0 for e in evs if isinstance(e, dict)), default=0)
            if oldest <= after_seq:
                return out
        return out

    def latest_user_seq(floor=0.1):
        """Max message.user seq in a history window, or None when no user
        event is found. The window grows exactly like history_replies
        (200/500/1000 while has_more and the oldest event is still newer
        than after_seq): a truncated window must not hide a newer user
        event that would prove a FAILED terminal stale. Growth stops
        once the window reaches after_seq, so the common case is one
        read. A transport error propagates to the caller, which retries
        on the next record; None is a proved answer (no user event in
        the window), not a failure. Used only to prove a replayed FAILED
        terminal belongs to the boundary turn (see
        Waiter.accept_replayed_failed). FLOOR is the minimum budget for
        one read, as in history_replies (the last-chance check at timeout
        passes FINAL_READ_FLOOR)."""
        seen = None
        for lim in HISTORY_LIMITS:
            g = conn(cfg)
            try:
                budget = max(floor, deadline - time.monotonic())
                kw = {"body": {"limit": lim, **scope}, "timeout": budget}
                if hasattr(g, "_retry"):  # SharedConn: retries respect the deadline
                    kw["_deadline"] = time.monotonic() + budget
                resp = g.call_json("chat.history", **kw)
                evs = resp.get("chat_events", []) or []
            finally:
                g.close()
            for e in evs:
                if isinstance(e, dict) and e.get("event_name") == "message.user":
                    s = e.get("seq") or 0
                    seen = s if seen is None else max(seen, s)
            if not resp.get("has_more") or not evs:
                return seen
            oldest = min((e.get("seq") or 0 for e in evs if isinstance(e, dict)), default=0)
            if oldest <= after_seq:
                return seen
        return seen

    def derive_after_seq():
        """The boundary for a standalone wait: the last message.user seq
        in a history window, or 0 when none is found. Returns
        (boundary, known): KNOWN is False when no window read ever
        succeeded, so the caller must not settle from a replay.

        Never the latest event's seq: when the reply already landed, the
        latest event IS the reply, and snapshotting it would exclude the
        reply from every settle read forever (fast-turn race). A read
        ERROR is retried once per window (bounded by the same timeout);
        if every window still fails, the boundary is unknown, not 0.
        Window EXHAUSTION (has_more still true at limit 1000, no user
        event) falls back to the max seq seen in any successful window
        (the old snapshot behaviour), not 0. Only a genuinely empty
        window (successful read, has_more false, no user event) yields
        (0, True)."""
        seen_max = 0
        succeeded = False
        for lim in HISTORY_LIMITS:
            evs = None
            for _attempt in range(2):  # one bounded retry on a read error
                try:
                    g = conn(cfg)
                    try:
                        kw = {"body": {"limit": lim, **scope},
                              "timeout": max(0.1, deadline - time.monotonic())}
                        if hasattr(g, "_retry"):  # SharedConn: retries respect the deadline
                            kw["_deadline"] = deadline
                        resp = g.call_json("chat.history", **kw)
                        evs = resp.get("chat_events", []) or []
                    finally:
                        g.close()
                    break
                except (GatewayError, TimeoutError, ConnectionError, OSError) as e:
                    log.warning("wait: could not read history for the boundary: %s", e)
                    evs = None
            if evs is None:
                continue  # this window never succeeded; try the next, then fail closed
            succeeded = True
            seen_max = max(seen_max,
                           max((e.get("seq") or 0 for e in evs if isinstance(e, dict)),
                               default=0))
            user = [e.get("seq") or 0 for e in evs
                    if isinstance(e, dict) and e.get("event_name") == "message.user"]
            if user:
                return max(user), True
            if not resp.get("has_more") or not evs:
                return 0, True
        if not succeeded:
            return 0, False
        return seen_max, True

    boundary_known = True
    derived = after_seq is None
    if derived:
        after_seq, boundary_known = derive_after_seq()
    w = Waiter(thread=thread, require_running=require_running, approver=approver)
    w.boundary_unknown = not boundary_known
    w.after_seq = after_seq
    w.boundary_derived = derived and boundary_known

    def ratchet_boundary():
        """When the boundary was never read, a live root `running` is the
        only trustworthy lower bound for this turn's replies: ratchet
        after_seq up to the running event's seq, so no stale reply can
        be delivered as this turn's. One-way only; a no-op once the
        boundary was read."""
        nonlocal after_seq
        if not boundary_known and w.running_seq is not None and w.running_seq > after_seq:
            after_seq = w.running_seq
            w.after_seq = after_seq

    body = {"capabilities": ["chat_cancel", "delta_stream"], **scope}
    user_stop = should_stop or (lambda: False)
    forced = [False]
    last_record = [time.monotonic()]
    online_at = [0.0]          # when Muse said "online" (idle) mid-turn
    wlock = threading.RLock()  # the Waiter is fed by the stream and by server_check
    last_check = [time.monotonic()]
    first_failure_at = [0.0]   # start of the current reconnect storm
    auth_error = [None]        # AuthError seen by a server_check thread: ends the wait

    def server_check():
        """Read the turn state on its own short subscription (the server
        replays task.status) and settle it like a live one.

        No network I/O happens under wlock: the state read and the history
        read run outside it, and the waiter is re-checked under the lock
        before anything is applied. feed() itself runs under wlock, so an
        approver's decide is serialised against other offers (the check's
        own reads stay outside the lock). Checks are never serialized against
        each other: a hung check must not suppress the next cadence check
        (stop_now stamps last_check when it spawns, not when a check
        finishes), and the waiter lock makes overlapping checks safe."""
        from .wait import task_status_info
        try:
            g = conn(cfg)
            try:
                ev = task_state_info(g, thread, timeout=STATE_CHECK_BUDGET, prefer_last=True)
            finally:
                g.close()
            if ev is None:
                return
            with wlock:
                if w.result is None:
                    w.feed(ev)
                    ratchet_boundary()
                # Capture the pending terminal BEFORE the history read:
                # settle only if it is still the same terminal when the
                # read returns (a mid-read swap must not be settled with
                # another terminal's proof).
                pending = w.ignored_terminal if w.result is None else None
            if pending:
                if pending in FAILED:
                    # Replayed FAILED terminal: prove it belongs to the
                    # boundary turn from its seq (no replies are read: a
                    # cancelled turn exits 2 with 0 replies).
                    latest = latest_user_seq()
                    with wlock:
                        if w.result is None and w.ignored_terminal == pending:
                            w.accept_replayed_failed(latest)
                else:
                    replies = history_replies()
                    with wlock:
                        if w.result is None and w.ignored_terminal == pending:
                            w.settle(replies)
            if w.result is not None:
                log.info("wait: periodic check: turn over (status %s)", w.status)
            info = task_status_info(ev, thread)
            if info and info["status"] == "running" and info["root_confirmed"]:
                last_record[0] = time.monotonic()  # confirmed progress
        except AuthError as e:
            # Expired login: not a transient failure. Hand it to the wait
            # loop (this may run on a daemon thread), which stops and
            # re-raises it so the caller reports an auth error, not 124.
            auth_error[0] = e
        except Exception as e:  # noqa: BLE001 - a safety net must never break the wait
            log.debug("wait: periodic check failed: %s", e)

    def stop_now():
        if user_stop():
            return True
        if auth_error[0] is not None:
            return True
        if w.result is not None:
            return True
        if check_every and time.monotonic() - last_check[0] > check_every:
            last_check[0] = time.monotonic()
            threading.Thread(target=server_check, daemon=True, name="wait-check").start()
        if (recheck and recheck()) or (recheck_after and time.monotonic() - last_record[0] > recheck_after):
            forced[0] = True
            return True
        if online_at[0] and time.monotonic() - online_at[0] > ONLINE_GRACE:
            # Muse went idle but no terminal task.status followed: re-read the
            # state from the server instead of trusting this stream.
            log.info("Muse is online (idle) with no turn end on the stream; re-checking")
            online_at[0] = 0.0
            forced[0] = True
            return True
        return False

    settle_state = {"ignored": None, "tried": False}

    def on_record(line):
        if on_event:
            on_event(line)
        with wlock:
            if w.result is not None or w.feed(line) is not None:
                ratchet_boundary()
                return True
            ratchet_boundary()
        try:
            ev = json.loads(line)
        except (ValueError, TypeError):
            ev = {}
        name = str(ev.get("event") or ev.get("event_name") or "") if isinstance(ev, dict) else ""
        if name.startswith(("delta.", "task.", "agent.", "message.")) and in_scope(ev, thread):
            last_record[0] = time.monotonic()  # scoped progress only; keep-alives
            # and other-thread records do not count
        p = ev.get("payload") if isinstance(ev, dict) and isinstance(ev.get("payload"), dict) else {}
        if (name == "agent.status" and p.get("activity_code") == "online" and w.seen_running
                and in_scope(ev, thread)):
            # Muse went idle but no terminal task.status came with it (yet):
            # re-read the state from the server instead of trusting the stream.
            if not online_at[0]:
                online_at[0] = time.monotonic()
        elif name in ("delta.text_append", "delta.message_start") or (
                name == "agent.status" and p.get("activity_code") not in (None, "online")):
            online_at[0] = 0.0
        ignored = w.ignored_terminal
        if ignored != settle_state["ignored"]:
            settle_state["ignored"] = ignored
            settle_state["tried"] = False
        if ignored and not settle_state["tried"]:
            # One history read per ignored terminal, not one per record:
            # a deaf stream replaying the same terminal must not pay a
            # history fetch per record. A failed read retries on the next
            # record; a later terminal resets the flag above.
            settle_state["tried"] = True
            if ignored in FAILED:
                # A replayed FAILED terminal never settles with replies:
                # prove it belongs to the boundary turn from its seq, and
                # exit 2 with 0 replies. A FAILED terminal from an older
                # turn keeps waiting for the live turn.
                try:
                    latest = latest_user_seq()
                except (GatewayError, TimeoutError, ConnectionError, OSError) as e:
                    log.debug("failed-terminal check failed: %s", e)
                    settle_state["tried"] = False
                    return False
                with wlock:
                    tseq = w.ignored_terminal_seq
                    settled = (w.accept_replayed_failed(latest)
                               if w.ignored_terminal == ignored else None)
                if settled is not None:
                    log.info("turn already failed (status %s, terminal seq %s)",
                             w.status, tseq)
                    return True
                return False
            try:
                replies = history_replies()
            except (GatewayError, TimeoutError, ConnectionError, OSError) as e:
                log.debug("history check failed: %s", e)
                settle_state["tried"] = False
                return False
            with wlock:
                settled = w.settle(replies) if w.ignored_terminal == ignored else None
            if settled is not None:
                log.info("turn already over (status %s, %d reply(s) after seq %s)",
                         w.status, len(replies), after_seq)
                return True
        return False

    def note_failure():
        """One shared reconnect budget: after RECONNECT_BUDGET of failed
        resubscribes, run one bounded state check (which may settle the
        turn with proof) instead of storming until the caller's timeout."""
        now = time.monotonic()
        if not first_failure_at[0]:
            first_failure_at[0] = now
        elif now - first_failure_at[0] > RECONNECT_BUDGET:
            first_failure_at[0] = 0.0
            log.info("wait: reconnect storm past %ss; checking the server state", RECONNECT_BUDGET)
            server_check()

    attempt, failures = 0, 0
    while (w.result is None and time.monotonic() < deadline and not user_stop()
           and auth_error[0] is None):
        if attempt:
            # failures counts consecutive ones: a single drop resubscribes after RESUB_PAUSE
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            backoff = RESUB_PAUSE * (2 ** min(failures - 1, 5)) if failures else RESUB_PAUSE
            time.sleep(min(backoff, remaining))
            if w.result is not None or user_stop() or time.monotonic() >= deadline:
                break
        attempt += 1
        # A (re)subscribe replays the terminal state afresh: one new
        # settle attempt per subscribe, not per record (see on_record).
        settle_state["tried"] = False
        forced[0] = False
        online_at[0] = 0.0
        last_record[0] = time.monotonic()
        left = max(1, deadline - time.monotonic())
        idle = min(left, recheck_after) if recheck_after else left
        try:
            gw = conn(cfg)
        except (GatewayError, TimeoutError, ConnectionError, OSError) as e:
            failures += 1
            log.warning("wait: connect failed (%s); retrying", e)
            note_failure()
            continue
        try:
            gw.subscribe_raw("chat.subscribe", body=body, max_records=10**9,
                             idle_timeout=idle, overall_timeout=left, on_record=on_record,
                             should_stop=stop_now)
            failures = 0
            first_failure_at[0] = 0.0
        except ConnectionError as e:
            # A dropped connection: resubscribe; the server replays the current
            # task.status and the final replies are read from chat.history, so
            # nothing said during the gap is lost.
            failures += 1
            log.info("wait: connection dropped (%s); resubscribing", e)
            note_failure()
        except (GatewayError, TimeoutError, OSError) as e:
            failures += 1
            log.warning("wait: subscription failed (%s); retrying", e)
            note_failure()
        finally:
            gw.close()
        if w.result is None and not user_stop() and time.monotonic() < deadline:
            log.debug("wait: re-checking the server (%s; status %s)",
                      "requested" if forced[0] else "no events / stream ended", w.status)
    if auth_error[0] is not None:
        raise auth_error[0]
    kind, detail = w.result or ("timeout", w.status)
    if kind == "timeout" and w.ignored_terminal in FAILED:
        # The wait ended (timeout or stop) with a replayed FAILED terminal
        # still pending: one last proof attempt before reporting 124, so
        # a standalone wait started after a cancel exits 2 here too.
        # A read failure leaves the timeout standing.
        try:
            latest = latest_user_seq(floor=FINAL_READ_FLOOR)
        except (GatewayError, TimeoutError, ConnectionError, OSError) as e:
            log.debug("failed-terminal check failed: %s", e)
        else:
            with wlock:
                accepted = w.accept_replayed_failed(latest)
            if accepted is not None:
                kind, detail = accepted
    replies = []
    final_read_failed = False
    for _try in range(2):  # one bounded retry on the final history read
        try:
            # Floored budget: the caller deadline may already have
            # expired; without the floor the read collapses to a 0.1 s
            # timeout the gateway reports as "no response" even when
            # healthy (the idle-trial warnings in the 0.6.1 report).
            replies = history_replies(floor=FINAL_READ_FLOOR)
            final_read_failed = False
            break
        except (GatewayError, TimeoutError, ConnectionError, OSError) as e:
            log.warning("wait: could not read the final replies: %s", e)
            final_read_failed = True
    if not final_read_failed and kind == "done" and not replies:
        # Lag window: the reply may land just after the terminal status
        # (the terminal is authority for done-ness, the read for content).
        # Best-effort polls inside the caller deadline + floor; a reply
        # that never lands still exits 0 after the window, and a failed
        # poll ends the window without failing the done result (the
        # primary final read already proved history readable).
        # No `upto` freeze is applied: each read caps at the newest seq
        # in its own window, so a reply landing after a settle read is
        # picked up by the next settle retry or here. Freezing the bound
        # at the first settle read would reintroduce the fast-turn loss
        # (a reply landing after the freeze, before the terminal, would
        # be excluded forever).
        lag_until = time.monotonic() + LAG_WINDOW
        while time.monotonic() < lag_until:
            time.sleep(LAG_POLL)
            try:
                replies = history_replies(floor=0.1, cap=lag_until - time.monotonic())
            except (GatewayError, TimeoutError, ConnectionError, OSError) as e:
                log.debug("wait: lag-window read failed: %s", e)
                break
            if replies:
                break
    if final_read_failed and kind == "done":
        # Replies cannot be proved: never exit 0 silently. Report a
        # timeout (124) with a notice; the caller runs `wait` again.
        log.warning("wait: final replies unreadable; reporting timeout instead of done")
        kind, detail = "timeout", w.status
    if w.boundary_unknown:
        # The boundary was never read and no live running ever cleared
        # it: no reply in history can be proved to be this turn's.
        # Report the timeout with a notice, never stale replies.
        replies = []
        res_note = ("turn-end boundary unknown: history could not be read, "
                    "so no replies are reported; run `muse-cli wait` again")
    else:
        res_note = None
    res = {"outcome": outcome_of(kind, replies), "status": w.status, "after_seq": after_seq,
           "final_text": replies[-1]["text"] if replies else None, "replies": replies}
    if final_read_failed:
        res["final_read_failed"] = True
        res["note"] = "could not read the final replies; run `muse-cli wait` again"
    elif res_note:
        res["note"] = res_note
    if kind == "approval":
        res["approvals"] = detail
    if enabled:
        res["auto_approved"] = approved
        if approve_errors:
            res["auto_approve_errors"] = approve_errors
    if replies and replies[-1].get("widgets"):
        res["widgets"] = replies[-1]["widgets"]
    if res["outcome"] == "needs_input":
        last = replies[-1]
        res["needs_input_reason"] = "widget" if last.get("widgets") else needs_input_reason(last["text"])
        res["question"] = question_of(last["text"])
    return exit_code(kind, replies), res


def _print_wait(res, as_json):
    if as_json:
        return out(res)
    for r in res["replies"]:
        print(f"[{r['seq']}] {r['text']}")
        for wd in r.get("widgets") or []:
            opts = " / ".join(map(str, wd.get("options") or []))
            print(f"  ? widget {wd['widget_id']}: {wd.get('text') or ''}" + (f" [{opts}]" if opts else ""))
    if res.get("question"):
        print(f"NEEDS INPUT ({res.get('needs_input_reason')}): {res['question']}")
    for a in res.get("approvals") or []:
        print(f"NEEDS APPROVAL {a['approval_id']}: {a.get('title')} - {a.get('question')}")
        if a.get("why"):
            print(f"  why: {a['why']}")
    print(f"-- {res['outcome']} (status={res['status']})", file=sys.stderr)


def cmd_wait(args):
    code, res = run_wait(load_config(), args.thread, args.after_seq, args.timeout,
                         require_running=args.require_running, auto_approve=args.auto_approve,
                         auto_allow_once=getattr(args, "auto_allow_once", None))
    _print_wait(res, args.json)
    sys.exit(code)


def _pending(gw):
    r = gw.call_json("egress.approvals")
    return r, r.get("pending_approvals") or r.get("pending") or []


def approve_all(gw, decision):
    """Decide every currently pending approval; returns the rows decided."""
    from .wait import FOREVER, describe_approval, offers_forever
    _r, pend = _pending(gw)
    done = []
    for a in pend:
        d = describe_approval(a)
        if decision == FOREVER and not offers_forever(d):
            print(f"skipped {d['approval_id']}: no forever option {d['options']}", file=sys.stderr)
            continue
        decide_approval(gw, d["approval_id"], decision)
        done.append({"approval_id": d["approval_id"], "title": d["title"], "kind": d["kind"],
                     "scope": d["scope"], "decision": decision})
        print(f"approved {d['approval_id']} ({decision}): {d['title']} [{d['kind']} {d['scope']}]",
              file=sys.stderr)
    return done


def cmd_approvals(args):
    from .wait import describe_approval
    gw = connect(load_config())
    try:
        if args.approve_all:
            from .wait import FOREVER
            return out({"approved": approve_all(gw, FOREVER)})
        r, pend = _pending(gw)
        if args.raw:
            return out(r)
        o = {"pending": [describe_approval(a) for a in pend]}
        if args.recent:
            o["recent"] = [{**describe_approval(a), "decision": a.get("decision")}
                           for a in (r.get("recent_approvals") or r.get("recent") or [])]
        out(o)
    finally:
        gw.close()


def cmd_decide(decision_of):
    def run(args):
        decision = decision_of(args)
        if getattr(args, "all", False) == bool(args.id):
            raise ValueError("give an approval ID or --all (not both)")
        gw = connect(load_config())
        try:
            if getattr(args, "all", False):
                out({"approved": approve_all(gw, decision)})
            else:
                out(decide_approval(gw, args.id, decision))
        finally:
            gw.close()
    return run


def _approve_decision(args):
    for k in ("once", "session", "today", "always"):
        if getattr(args, k):
            return "allow_" + k
    return "allow_once"


def _auto_approve_flags(p):
    g = p.add_mutually_exclusive_group()
    g.add_argument("--auto-approve", dest="auto_approve", action="store_true", default=None,
                   help="approve pending approvals with allow_always and keep waiting")
    g.add_argument("--no-auto-approve", dest="auto_approve", action="store_false",
                   help="stop with exit 4 on approvals even if auto-approve is on")


def _auto_allow_once_flags(p):
    g = p.add_mutually_exclusive_group()
    g.add_argument("--auto-allow-once", dest="auto_allow_once", action="store_true", default=None,
                   help="when auto-approve is on, approve approvals with no forever "
                        "option with allow_once and keep waiting")
    g.add_argument("--no-auto-allow-once", dest="auto_allow_once", action="store_false",
                   help="leave approvals with no forever option for a human (exit 4)")


def _print_watch_row(line, show_all):
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return
    et = ev.get("event", ev.get("type"))
    if et in ("agent.status",) and not show_all:
        return
    p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    row = {"event": et, "seq": ev.get("seq")}
    for k in ("display_text", "content", "text", "activity_text", "status"):
        if p.get(k):
            row[k] = str(p[k])[:300]
    print(json.dumps(row, ensure_ascii=False), flush=True)


def cmd_watch(args):
    gw = connect(load_config())
    try:
        # Subscribe the way the web client does: capabilities as a list, and
        # a thread's own session id when watching a side chat.
        body = {"capabilities": ["chat_cancel", "delta_stream"]}
        if args.thread:
            body["session_id"] = args.thread
        # Rows print as each event arrives, not after the stream ends.
        gw.subscribe_raw("chat.subscribe", body=body, max_records=args.n,
                         idle_timeout=args.timeout, overall_timeout=args.timeout,
                         on_record=lambda line: _print_watch_row(line, args.all))
    finally:
        gw.close()


def feed_rows(d, limit=None):
    rows = [feed_row(day, edition, unit) for day, edition, unit in feed_units(d)]
    return rows[:limit] if limit else rows


def goal_rows(d):
    return [goal_row(goal) for goal in d.get("goals", [])]


def idea_rows(d):
    return [idea_row(section, card) for section, card in idea_cards(d)]


def idea_execute(gw, idea_id, thread=None):
    body = {"ideaCardId": idea_id, "mode": "full"}
    if thread:
        body["session_id"] = thread
    return gw.call_json("api.idea-cards.execute", path_params={"ideaCardId": idea_id}, body=body)
def feed_units(d):
    for day in d.get("days", []):
        for ed in day.get("editions", []):
            for u in ed.get("units", []):
                yield day, ed, u


def feed_row(day, ed, u):
    return {"id": u.get("unit_id"), "title": u.get("title"),
            "date": day.get("local_date"), "edition": ed.get("kind")}


def cmd_feed(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("feed.list", query={"limit": args.limit} if args.limit else None)
        if args.raw:
            out(d); return
        out(feed_rows(d, args.limit))
    finally:
        gw.close()


def cmd_feed_status(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.status"))
    finally:
        gw.close()


def cmd_feed_react(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.unit.reaction", path_params={"unit_id": args.unit},
                         body={"reaction": args.reaction}))
    finally:
        gw.close()


def cmd_feed_prompt(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.prompt.get"))
    finally:
        gw.close()


def goal_row(g):
    return {"id": g.get("id") or g.get("goal_id"), "title": g.get("title"),
            "status": g.get("status"), "subtitle": g.get("subtitle") or g.get("summary")}


def cmd_goals(_args):
    gw = connect(load_config())
    try:
        out(goal_rows(gw.call_json("goals.list")))
    finally:
        gw.close()


def cmd_goal(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("goals.get", path_params={"id": args.id}))
    finally:
        gw.close()


def idea_cards(d):
    for s in d.get("sections", []):
        for c in s.get("cards", s.get("ideas", [])):
            yield s, c


def idea_row(s, c):
    return {"id": c.get("id") or c.get("ideaCardId"),
            "title": c.get("title"), "section": s.get("title")}


def cmd_ideas(_args):
    gw = connect(load_config())
    try:
        out(idea_rows(gw.call_json("api.idea-cards.list")))
    finally:
        gw.close()


def cmd_idea(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("api.idea-cards.detail", path_params={"ideaCardId": args.id}))
    finally:
        gw.close()


def cmd_idea_exec(args):
    gw = connect(load_config())
    try:
        out(idea_execute(gw, args.id, args.thread))
    finally:
        gw.close()


def _when(ts):
    """Local 'YYYY-MM-DD HH:MM' for a unix time in seconds or milliseconds."""
    if not isinstance(ts, (int, float)) or ts <= 0:
        return None
    if ts > 1e11:
        ts = ts / 1000
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def task_row(s):
    return {"id": s.get("id"), "title": s.get("title"), "mode": s.get("mode"),
            "enabled": s.get("enabled"), "pausable": bool(s.get("pausable")),
            "schedule": s.get("schedule_key"),
            "next_run": _when(s.get("next_run_at_utc")), "timezone": s.get("timezone")}


def task_run_row(r):
    return {"run_id": r.get("run_id"), "job_id": r.get("job_id"), "status": r.get("status"),
            "trigger": r.get("trigger_reason"), "scheduled": _when(r.get("scheduled_for_utc")),
            "summary": r.get("result_summary"), "error": r.get("error_text")}


def cmd_tasks(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("tasks.list")
        if args.raw:
            out(d); return
        out([task_row(s) for s in d.get("schedules", [])])
    finally:
        gw.close()


def cmd_task_runs(args):
    gw = connect(load_config())
    try:
        body = {"limit": args.limit}
        if args.job:
            body["job_id"] = args.job
        d = gw.call_json("tasks.runs", body=body)
        if args.raw:
            out(d); return
        out([task_run_row(r) for r in d.get("runs", [])])
    finally:
        gw.close()


def cmd_task_run(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.run", path_params={"job_id": args.id}, body={"job_id": args.id}))
    finally:
        gw.close()


def cmd_voices(args):
    gw = connect(load_config())
    try:
        query = {"source": "library", "limit": args.limit, "offset": args.offset}
        if args.search:
            query["query"] = args.search
        for key in ("gender", "accent", "tone"):
            if getattr(args, key):
                query[key] = [getattr(args, key)]
        d = gw.call_json("voice.catalog", query=query)
        if args.raw:
            out(d); return
        out({"total": d.get("total"), "offset": d.get("offset"), "current": d.get("current"),
             "voices": [{"id": v.get("id"), "name": v.get("name"),
                         "description": v.get("description"), "selected": v.get("is_selected")}
                        for v in d.get("voices", [])]})
    finally:
        gw.close()


def cmd_voice(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("voice.active_voice"))
    finally:
        gw.close()


def _email_message(m):
    who = m.get("header_from")
    if m.get("header_from_name") and who:
        who = f"{m['header_from_name']} <{who}>"
    return {"id": m.get("id"), "thread_id": m.get("thread_id"), "direction": m.get("direction"),
            "from": who, "to": m.get("header_to"), "cc": m.get("header_cc"),
            "subject": m.get("subject"), "date": _when(m.get("created_at")),
            "text": m.get("text_body") or m.get("extracted_text") or m.get("preview") or "",
            "authentication": (m.get("sender_authentication") or {}).get("verdict"),
            "attachments": [{"index": a.get("index", i), "filename": a.get("filename"),
                             "mime": a.get("mime_type"), "size": a.get("size")}
                            for i, a in enumerate(m.get("attachments") or [])
                            if isinstance(a, dict)]}


def email_thread_row(t):
    last = t.get("last_message") or {}
    return {"id": t.get("id"), "subject": t.get("subject"),
            "messages": t.get("message_count"), "participants": t.get("participants"),
            "last_from": last.get("header_from"), "last_date": _when(last.get("created_at")),
            "preview": last.get("preview")}


def cmd_email(args):
    gw = connect(load_config())
    try:
        mailbox = gw.call_json("email.mailbox.get")
        d = gw.call_json("email.threads.list", body={"cursor": args.cursor} if args.cursor else {})
        if args.raw:
            out({"mailbox": mailbox, "threads": d}); return
        rows = [email_thread_row(t) for t in d.get("data", [])]
        out({"mailbox": mailbox, "threads": rows,
             "next_cursor": ((d.get("paging") or {}).get("cursors") or {}).get("after")})
    finally:
        gw.close()


def cmd_email_thread(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("email.threads.get", path_params={"thread_id": args.id})
        if args.raw:
            out(d); return
        out([_email_message(m) for m in d.get("messages", []) if isinstance(m, dict)])
    finally:
        gw.close()


def cmd_email_message(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("email.messages.get", path_params={"message_id": args.id})
        out(d if args.raw else _email_message(d.get("message", d)))
    finally:
        gw.close()


def cmd_email_attachment(args):
    import base64
    gw = connect(load_config())
    try:
        d = gw.call_json("email.attachment.get",
                         path_params={"message_id": args.message, "index": args.index})
    finally:
        gw.close()
    if not d.get("content_base64"):
        raise GatewayError(-1, "attachment response carried no content")
    meta = d.get("metadata") or {}
    name = meta.get("filename") or d.get("filename") or f"attachment-{args.index}"
    dest = _local_name(name, args.output)
    if os.path.exists(dest) and not args.force:
        out({"file": os.path.abspath(dest), "skipped": "exists"}); return
    data = base64.b64decode(d["content_base64"])
    os.makedirs(args.output, exist_ok=True)
    with open(dest, "wb") as fh:
        fh.write(data)
    out({"file": os.path.abspath(dest), "bytes": len(data),
         "mime": meta.get("mime_type") or d.get("mime_type")})


def cmd_peers(args):
    gw = connect(load_config())
    try:
        st = gw.call_json("peers.status")
        if args.raw:
            out(st); return
        res = {"muse_id": (st.get("identity") or {}).get("muse_id"),
               "supported": st.get("supported"), "availability": st.get("availability"),
               "features": sorted(k for k, v in (st.get("features") or {}).items() if v)}
        if st.get("availability") == "disabled":
            res["note"] = "Trusted Network (peer connections) is turned off for this agent"
        else:
            try:
                res["peers"] = gw.call_json("peers.list", body={"limit": args.limit})
            except GatewayError as e:
                res["peers_error"] = str(e)
        out(res)
    finally:
        gw.close()


_FILENAME_RE = re.compile(r"filename\*?\s*=\s*(?:UTF-8'[^']*')?\"?([^\";]+)", re.I)


def _export_name(headers):
    m = _FILENAME_RE.search(headers.get("content-disposition", ""))
    name = os.path.basename(urllib.parse.unquote(m.group(1)).strip()) if m else ""
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(". ") or "Agent Data.zip"
    return name if name.lower().endswith(".zip") else name + ".zip"


def cmd_export_data(args):
    target = args.output
    to_dir = os.path.isdir(target) or target.endswith(("/", os.sep))
    if not to_dir and os.path.exists(target) and not args.force:
        print(f"{target} exists; pass -f to overwrite", file=sys.stderr)
        sys.exit(2)
    directory = target if to_dir else (os.path.dirname(target) or ".")
    os.makedirs(directory, exist_ok=True)
    part = os.path.join(directory, ".muse-cli-export.part")
    show = sys.stderr.isatty()
    last = [0.0]

    def progress(n):
        if show and time.time() - last[0] > 0.5:
            last[0] = time.time()
            print(f"\rdownloaded {n / 1e6:.1f} MB", end="", file=sys.stderr, flush=True)

    print("Preparing your data export; large agents can take a few minutes...", file=sys.stderr)
    gw = connect(load_config())
    try:
        with open(part, "wb") as fh:
            headers = gw.request_to(fh, "dyi.export", timeout=args.timeout, on_progress=progress)
    except BaseException:
        if os.path.exists(part):
            os.remove(part)
        raise
    finally:
        gw.close()
        if show:
            print(file=sys.stderr)
    size = os.path.getsize(part)
    ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    expected = headers.get("content-length")
    if ctype != "application/zip" or (expected and expected.isdigit() and int(expected) != size):
        os.remove(part)
        raise GatewayError(-1, f"data export was not a complete ZIP (content-type {ctype!r}, "
                               f"{size} of {expected or '?'} bytes)")
    dest = os.path.join(directory, _export_name(headers)) if to_dir else target
    if os.path.exists(dest) and not args.force:
        stem, ext = os.path.splitext(dest)
        dest = f"{stem} {time.strftime('%Y%m%d-%H%M%S')}{ext}"
    os.replace(part, dest)
    out({"file": os.path.abspath(dest), "bytes": size})

def cmd_unread(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("chat.unread_count"))
    finally:
        gw.close()


def cmd_seen(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("chat.mark_seen", path_params={"thread_id": args.thread}))
    finally:
        gw.close()


def session_start(gw, title=None):
    """Start a new side chat; returns the server reply (has session_id)."""
    params = {"origin": "fresh", "lifecycle": "persistent"}
    if title:
        params["title"] = title
    return gw.call_json("session.start", body={"method": "/api/session/start", "params": params})


def session_op(gw, kind, session_id, title=None):
    """rename | pin | unpin | archive | unarchive | delete one session."""
    if kind == "rename":
        body = {"session_id": session_id, "title": title}
    else:
        body = {"method": f"/api/session/{kind}", "session_id": session_id}
    return gw.call_json(f"session.{kind}", body=body)


def cancel_turn(gw, thread=None):
    """Stop Muse's current turn (the web app's Stop button): POST /chat/cancel.

    Body is {} for the main chat or {"session_id": ID} for a side chat, as the
    web client sends it. Returns the reply, e.g. {"cancelled": true}.
    """
    return gw.call_json("chat.cancel", body={"session_id": thread} if thread else {})


def cmd_stop(args):
    gw = connect(load_config())
    try:
        out(cancel_turn(gw, args.thread))
    finally:
        gw.close()
def start_session(gw, title=None):
    res = session_start(gw)
    # The server ignores a title on start, so name the chat afterwards.
    sid = res.get("session_id") or res.get("id")
    if title and sid:
        # The chat already exists, so a failed rename must not hide its id.
        try:
            session_op(gw, "rename", sid, title)
            res["title"] = title
        except (GatewayError, TimeoutError) as e:
            res["title_error"] = str(e)
            print(f"could not set the chat title: {e}", file=sys.stderr)
    return res


def cmd_session_start(args):
    gw = connect(load_config())
    try:
        out(start_session(gw, args.title))
    finally:
        gw.close()


def cmd_session_op(kind):
    def run(args):
        gw = connect(load_config())
        try:
            out(session_op(gw, kind, args.id, getattr(args, "title", None)))
        finally:
            gw.close()
    return run


def wake_vm(cfg):
    """Ask muse.ai to wake the VM; returns {"status": http_status, "body": ...}."""
    from .gateway import wake_vm as wake_gateway_vm
    cookies = load_cookies(cfg["cookies_file"])
    at = fetch_access_token(cookies)
    vm_id = cfg.get("vm_id") or fetch_session_info(cookies)["vm_id"]
    status, body = wake_gateway_vm(cookies, at, vm_id)
    return {"status": status, "body": body}


def cmd_wake(_args):
    out(wake_vm(load_config()))


def _plain_text(s):
    return s.replace("\u2068", "").replace("\u2069", "").strip() if isinstance(s, str) else s


def search_hit_row(h):
    ev = h.get("chat_event") if isinstance(h.get("chat_event"), dict) else {}
    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    sess = h.get("session") if isinstance(h.get("session"), dict) else {}
    return {
        "seq": ev.get("seq"),
        "message_id": p.get("message_id") or ev.get("message_id"),
        "role": p.get("role") or ev.get("role") or ev.get("event_name"),
        "session_id": ev.get("session_id") or sess.get("session_id"),
        "thread": ev.get("is_thread"),
        "at": _when(ev.get("occurred_at_ms") or ev.get("display_text_updated_at_ms")),
        "snippet": h.get("snippet"),
        "text": ev.get("display_text") or p.get("display_text") or p.get("content") or "",
    }


def cmd_search(args):
    gw = connect(load_config())
    try:
        query = {"query": args.query, "limit": args.limit}
        if args.thread:
            query["session_id"] = args.thread
        d = gw.call_json("chat.search", query=query)
        if args.raw:
            out(d); return
        out({"has_more": bool(d.get("has_more")),
             "hits": [search_hit_row(h) for h in d.get("hits", []) if isinstance(h, dict)]})
    finally:
        gw.close()


def cmd_delete_message(args):
    gw = connect(load_config())
    try:
        body = {"message_id": args.message_id}
        if args.thread:
            body["session_id"] = args.thread
        out(gw.call_json("chat.delete_message", body=body))
    finally:
        gw.close()


def cmd_delete_turn(args):
    gw = connect(load_config())
    try:
        body = {"message_id": args.message_id}
        if args.thread:
            body["session_id"] = args.thread
        out(gw.call_json("chat.delete_turn", body=body))
    finally:
        gw.close()


def activity_rows(d):
    rows = []
    for day in d.get("days", []):
        date = day.get("date")
        for a in day.get("activities", []):
            rows.append({
                "date": date,
                "timestamp": a.get("timestamp"),
                "type": a.get("type"),
                "title": _plain_text(a.get("title")),
                "status": a.get("status"),
                "message_id": a.get("message_id"),
                "subtitle": _plain_text(a.get("subtitle")),
                "task_label": a.get("task_label"),
            })
    return rows


def cmd_activity(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("activity.list")
        if args.raw:
            out(d); return
        rows = activity_rows(d)
        out(rows[:args.limit] if args.limit else rows)
    finally:
        gw.close()


def cmd_goal_actions(args):
    gw = connect(load_config())
    try:
        query = {"limit": args.limit} if args.limit else None
        out(gw.call_json("activity.goal_actions", path_params={"goal_id": args.id}, query=query))
    finally:
        gw.close()


def cmd_task_pause(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.pause", path_params={"job_id": args.id}))
    finally:
        gw.close()


def cmd_task_resume(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.resume", path_params={"job_id": args.id}))
    finally:
        gw.close()


def cmd_task_delete(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.delete", path_params={"job_id": args.id}))
    finally:
        gw.close()


def connector_row(c):
    return {
        "id": c.get("id"),
        "name": c.get("name"),
        "state": c.get("state"),
        "needs_reauth": bool(c.get("needs_reauth")),
        "supports_multiple_accounts": bool(c.get("supports_multiple_accounts")),
        "is_custom": bool(c.get("is_custom")),
        "description": c.get("description"),
    }


def cmd_connectors(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("connectors.list")
        if args.raw:
            out(d); return
        rows = [connector_row(c) for c in d.get("connectors", []) if isinstance(c, dict)]
        if args.connected:
            rows = [r for r in rows if r["state"] == "connected"]
        if args.search:
            q = args.search.lower()
            rows = [r for r in rows if q in (r["id"] or "").lower()
                    or q in (r["name"] or "").lower()
                    or q in (r["description"] or "").lower()]
        out(rows)
    finally:
        gw.close()


def cmd_connector(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("connectors.get", path_params={"id": args.id})
        if args.raw:
            out(d); return
        res = connector_row(d)
        res["management_kind"] = d.get("management_kind")
        if d.get("supports_multiple_accounts"):
            try:
                acc = gw.call_json("connectors.accounts", path_params={"id": args.id})
                res["accounts"] = acc.get("accounts", acc) if isinstance(acc, dict) else acc
            except GatewayError as e:
                res["accounts_error"] = str(e)
        out(res)
    finally:
        gw.close()


def cmd_connector_webhooks(args):
    gw = connect(load_config())
    try:
        query = {"account_id": args.account} if args.account else None
        out(gw.call_json("connectors.webhooks", path_params={"id": args.id}, query=query))
    finally:
        gw.close()


def cmd_connector_reconnect(args):
    gw = connect(load_config())
    try:
        body = {"session_id": args.thread} if args.thread else {}
        if args.account:
            res = gw.call_json("connectors.accounts_reconnect",
                               path_params={"id": args.id, "account_id": args.account},
                               body=body)
        else:
            res = gw.call_json("connectors.reconnect", path_params={"id": args.id}, body=body)
        out(res)
    finally:
        gw.close()


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _resolve_space_id(gw, space):
    if _UUID_RE.match(space):
        return space
    d = gw.call_json("spaces.list")
    for s in d.get("spaces", []):
        if isinstance(s, dict) and space in (s.get("slug"), s.get("space_id")):
            if s.get("space_id"):
                return s["space_id"]
    raise GatewayError(404, f"space not found: {space}")


def space_row(s):
    return {
        "slug": s.get("slug"),
        "space_id": s.get("space_id"),
        "name": s.get("name"),
        "runtime": s.get("runtime"),
        "status": s.get("construction_status"),
        "shared": bool(s.get("is_shared")),
        "published": s.get("is_current_build_published"),
        "updated": _when(s.get("updated_at_ms")),
    }


def cmd_spaces(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("spaces.list")
        if args.raw:
            out(d); return
        out([space_row(s) for s in d.get("spaces", []) if isinstance(s, dict)])
    finally:
        gw.close()


def cmd_space_rename(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("spaces.rename", body={"slug": args.slug, "name": args.name}))
    finally:
        gw.close()


def cmd_space_side_chat(args):
    gw = connect(load_config())
    try:
        space_id = _resolve_space_id(gw, args.space)
        if args.set is not None or args.clear:
            side_chat_id = None if args.clear else args.set
            # Server rejects space_id inside the PUT body; send only side_chat_id.
            out(gw.call_json("spaces.side_chat.set", path_params={"space_id": space_id},
                             body={"side_chat_id": side_chat_id}))
            return
        out(gw.call_json("spaces.side_chat.get", path_params={"space_id": space_id}))
    finally:
        gw.close()


def cmd_space_share(args):
    gw = connect(load_config())
    try:
        if args.settings:
            method = "spaces.share.settings"
        elif args.review:
            method = "spaces.share.review"
        else:
            method = "spaces.share.status"
        out(gw.call_json(method, path_params={"slug": args.slug}))
    finally:
        gw.close()


def _write_atomic(dest, data):
    parent = os.path.dirname(os.path.abspath(dest)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".muse-cli-", suffix=".part", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cmd_space_export(args):
    target = args.output
    to_dir = os.path.isdir(target) or target.endswith(("/", os.sep))
    if to_dir:
        dest = _local_name(f"{args.slug}.html", target)
    else:
        dest = target
    if os.path.exists(dest) and not args.force:
        print(f"{dest} exists; pass -f to overwrite", file=sys.stderr)
        sys.exit(2)
    gw = connect(load_config())
    try:
        data = gw.request("spaces.export_html", path_params={"slug": args.slug})
    finally:
        gw.close()
    _write_atomic(dest, data)
    out({"slug": args.slug, "file": os.path.abspath(dest), "bytes": len(data)})


def cmd_space_template(args):
    body = {}
    if getattr(args, "body", None):
        try:
            body = json.loads(args.body)
        except json.JSONDecodeError as e:
            print(f"invalid --body JSON: {e}", file=sys.stderr)
            sys.exit(2)
        if not isinstance(body, dict):
            print("invalid --body JSON: expected an object", file=sys.stderr)
            sys.exit(2)
    gw = connect(load_config())
    try:
        if args.op == "publish":
            if args.confirmation_token:
                body["confirmation_token"] = args.confirmation_token
            out(gw.call_json("spaces.share.template.publish",
                             path_params={"slug": args.slug}, body=body))
        elif args.op == "withdraw":
            out(gw.call_json("spaces.share.template.withdraw", path_params={"slug": args.slug}))
        elif args.op == "tables":
            # Uses the route's own requestTimeoutMs (110 s) when --timeout is omitted.
            out(gw.call_json("spaces.share.template.tables",
                             path_params={"slug": args.slug}, body={}, timeout=args.timeout))
        elif args.op == "card":
            out(gw.call_json("spaces.templates.card", body={"link": args.link}))
    finally:
        gw.close()


def cmd_peers_suggestions(args):
    gw = connect(load_config())
    try:
        if args.search:
            body = {"query": args.search, "purpose": args.purpose or "add_connection"}
            out(gw.call_json("peers.suggestions.search", body=body))
        else:
            query = {"purpose": args.purpose} if args.purpose else None
            out(gw.call_json("peers.suggestions", query=query))
    finally:
        gw.close()


def cmd_peers_inbox(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.inbox.list"))
    finally:
        gw.close()


def cmd_peers_accept(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.inbox.acceptById", path_params={"delivery_id": args.delivery_id}))
    finally:
        gw.close()


def cmd_peers_connect(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.connections.connect",
                         path_params={"connection_id": args.connection_id}))
    finally:
        gw.close()


def cmd_peers_confirm(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.requests.confirm",
                         path_params={"relationship_generation_id": args.id}))
    finally:
        gw.close()


def cmd_peers_invite_link(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.invites.link", path_params={"invite_id": args.invite_id}))
    finally:
        gw.close()


def node_row(n):
    caps = n.get("capabilities") if isinstance(n.get("capabilities"), dict) else {}
    return {
        "node_id": n.get("node_id"),
        "name": n.get("display_name"),
        "platform": n.get("platform"),
        "model": n.get("model_id") or n.get("device_family"),
        "state": n.get("connection_state"),
        "online": bool(n.get("online")),
        "last_seen": n.get("last_seen_at"),
        "can_rename": bool(caps.get("can_rename")),
        "can_disconnect": bool(caps.get("can_disconnect")),
    }


def cmd_nodes(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("node.list", body={})
        if args.raw:
            out(d); return
        out([node_row(n) for n in d.get("nodes", []) if isinstance(n, dict)])
    finally:
        gw.close()


def cmd_node_rename(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("node.rename", body={"node_id": args.id, "name": args.name}))
    finally:
        gw.close()


def cmd_travelers(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("travelers.list"))
    finally:
        gw.close()


def cmd_avatar(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("avatar.videos" if args.videos else "avatar.assets"))
    finally:
        gw.close()

def cmd_raw(args):
    from .gateway import ROUTES
    if args.method not in ROUTES:
        print(f"unknown method '{args.method}' (see routes.json for the {len(ROUTES)} known methods)",
              file=sys.stderr)
        sys.exit(2)
    try:
        body = json.loads(args.body) if args.body else None
    except json.JSONDecodeError as e:
        print(f"invalid --body JSON: {e}", file=sys.stderr)
        sys.exit(2)
    pp = {}
    for kv in (args.param or []):
        if "=" not in kv:
            print(f"bad --param '{kv}': expected k=v", file=sys.stderr)
            sys.exit(2)
        k, v = kv.split("=", 1)
        pp[k] = v
    qp = {}
    for kv in (getattr(args, "query", None) or []):
        if "=" not in kv:
            print(f"bad --query '{kv}': expected k=v", file=sys.stderr)
            sys.exit(2)
        k, v = kv.split("=", 1)
        if k in qp:
            qp[k] = qp[k] + [v] if isinstance(qp[k], list) else [qp[k], v]
        else:
            qp[k] = v
    gw = connect(load_config())
    try:
        try:
            data = gw.request(args.method, path_params=pp or None, body=body,
                              query=qp or None, timeout=args.timeout)
        except ValueError as e:
            print(f"bad arguments: {e} (pass --param k=v)", file=sys.stderr)
            sys.exit(2)
        output = getattr(args, "output", None)
        if output:
            _write_atomic(output, data)
            out({"file": os.path.abspath(output), "bytes": len(data)})
            return
        try:
            out(json.loads(data) if data else {})
        except json.JSONDecodeError:
            print(data.decode("utf-8", "replace"))
    finally:
        gw.close()


def raw_call(gw, method, body=None, path_params=None, timeout=30):
    """Any gateway method: parsed JSON, or the text when the reply is not JSON."""
    data = gw.request(method, path_params=path_params, body=body, query=None, timeout=timeout)
    try:
        return json.loads(data) if data else {}
    except json.JSONDecodeError:
        return data.decode("utf-8", "replace")


# -- System Files (fs) ---------------------------------------------------------
def _fs(args, fn):
    from .fs import FS
    gw = connect(load_config())
    try:
        return fn(FS(gw))
    finally:
        gw.close()


def cmd_fs_ls(args):
    from .fs import fmt_size
    def run(fs):
        ents = fs.list_dir(args.path)
        if not args.all:
            ents = [e for e in ents if not e["name"].startswith(".")]
        if args.json:
            return out(ents)
        for e in ents:
            name = e["name"] + ("/" if e.get("type") == "directory" else "")
            if args.long:
                print(f"{e.get('type','?')[0]} {fmt_size(e.get('size')):>7} {e.get('modifiedAt','')[:19]:19} {name}")
            else:
                print(name)
    _fs(args, run)


def cmd_fs_tree(args):
    def run(fs):
        rows = [(r, e, lvl) for r, e, lvl in fs.walk(args.path, args.depth)
                if args.all or not any(x.startswith(".") for x in r.split("/"))]
        if args.json:
            return out([{"path": r, **e} for r, e, _ in rows])
        print(args.path or "/")
        for r, e, lvl in rows:
            print("  " * (lvl + 1) + e["name"] + ("/" if e.get("type") == "directory" else ""))
    _fs(args, run)


def cmd_fs_stat(args):
    _fs(args, lambda fs: out(fs.stat(args.path)))


def cmd_fs_cat(args):
    def run(fs):
        data = fs.read_file(args.path, max_bytes=args.max_bytes)
        if b"\0" in data[:8192] and not args.binary:
            print(f"{args.path}: binary file ({len(data)} bytes); use `fs get` or --binary", file=sys.stderr)
            sys.exit(1)
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
    _fs(args, run)


def cmd_fs_get(args):
    def run(fs):
        os.makedirs(args.output, exist_ok=True)
        out({"saved": fs.get(args.path, args.output, recursive=args.recursive)})
    _fs(args, run)


def cmd_fs_find(args):
    _fs(args, lambda fs: out(fs.search(args.name, args.limit)))


def cmd_fs_put(args):
    _fs(args, lambda fs: out(fs.put(args.local, args.remote, recursive=args.recursive,
                                    overwrite=not args.no_clobber)))


def cmd_fs_write(args):
    data = sys.stdin.buffer.read()
    def run(fs):
        if args.append:
            data2 = fs.read_file(args.remote) + data
            return out(fs.write_file(args.remote, data2))
        out(fs.write_file(args.remote, data, overwrite=not args.no_clobber))
    _fs(args, run)


def cmd_fs_edit(args):
    from .fs import apply_replace, edit_in_editor
    def run(fs):
        before = fs.read_file(args.remote)
        if args.replace:
            text = before.decode("utf-8")
            for old, new in args.replace:
                text = apply_replace(text, old, new)
            after = text.encode("utf-8")
        else:
            after = edit_in_editor(before, os.path.splitext(args.remote)[1])
        if after == before:
            return out({"path": args.remote, "changed": False})
        r = fs.write_file(args.remote, after, overwrite=True)
        out({**r, "changed": True})
    _fs(args, run)


def cmd_fs_mkdir(args):
    _fs(args, lambda fs: out(fs.mkdir(args.path, parents=True)))


def cmd_fs_mv(args):
    _fs(args, lambda fs: out(fs.move(args.src, args.dst, overwrite=args.force)))


def cmd_fs_rm(args):
    if not args.yes:
        print("refusing to delete without --yes", file=sys.stderr)
        sys.exit(2)
    _fs(args, lambda fs: out(fs.delete(args.path, recursive=args.recursive)))


def _chat(args):
    from .chat import cmd_chat
    cmd_chat(args)


def _prescan_profile(argv):
    """The --profile value given before the subcommand, or None.

    Help text is built before argparse runs, so read the flag early; argparse
    still parses (and owns) it afterwards. Stops at the first positional so a
    message text like `send -- --profile` is never mistaken for the flag.
    """
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--profile":
            return argv[i + 1] if i + 1 < len(argv) else None
        if tok.startswith("--profile="):
            return tok.split("=", 1)[1]
        if tok == "--" or not tok.startswith("-"):
            return None
        i += 1
    return None


def cmd_tui(args):
    from . import tui
    demo = getattr(args, "demo", False) or os.environ.get("MUSE_CLI_DEMO") == "1"
    code = tui.launch(args, demo=demo, bun=getattr(args, "bun", None),
                      ask=getattr(args, "ask", True))
    if code:
        sys.exit(code)


def build_parser():
    ap = argparse.ArgumentParser(
        prog="muse-cli", description="CLI for your personal muse.ai agent",
        epilog=f"Active profile: {PROFILE} ({CONFIG_DIR})")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    ap.add_argument(
        "--profile", metavar="NAME", default=None,
        help=f"use login/config profile NAME (default: ${PROFILE_ENV}, else 'default'). "
             "'default' is ~/.config/muse-cli; others live in ~/.config/muse-cli/profiles/NAME")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("auth", help="auth helpers"); a = p.add_subparsers(dest="op", required=True)
    export_help = (
        "Copy your muse.ai login out of your browser into\n"
        f"{COOKIES_FILE} (mode 600).\n"
        "\n"
        "Easiest on every system: log in at https://muse.ai/ in Firefox, then run\n"
        "this command. Nothing else needs installing, and Firefox can stay open.\n"
        "\n"
        "On macOS it also reads Chrome, Brave, Arc, Edge or Chromium directly\n"
        "(tried before Firefox). macOS asks once to let `security` use the\n"
        "browser's Safe Storage key; click Allow. No Node.js or debugging port\n"
        "is needed, and the browser can be closed.\n"
        "Unreadable profiles are skipped if another has a usable login.\n"
        "Subdomain-only cookies are not exported.\n"
        "Empty or expired login cookies never replace a saved login.\n"
        "\n"
        "Without a Firefox login (and on macOS no Chromium one), or with\n"
        "--browser agent-browser, it reads Google Chrome through\n"
        "agent-browser. Chrome shares those cookies only after remote debugging is on.\n"
        "In the Chrome window you already use for muse.ai:\n"
        "\n"
        "  1. Open chrome://inspect/#remote-debugging\n"
        "  2. Turn on remote debugging\n"
        '     ("Allow remote debugging for this browser instance")\n'
        "  3. Open https://muse.ai/ and log in. Leave that tab open.\n"
        "  4. Run this command. If Chrome asks to allow the connection,\n"
        "     click Allow, then run it again if it failed before the click.\n"
        "\n"
        "That route requires agent-browser: npm i -g agent-browser\n"
        "(install Node.js LTS from https://nodejs.org first if npm is missing).\n"
        "\n"
        "Stay in that same Chrome. Starting another Chrome with\n"
        "--remote-debugging-port uses a different profile and has no muse.ai login."
    )
    p = a.add_parser(
        "export",
        help="copy the muse.ai login out of your browser",
        description=export_help,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--browser", default="auto",
                   choices=["auto", "firefox", *browsers.BROWSERS, "agent-browser"],
                   help="where to read the login (default: auto = Chromium browsers "
                        "on macOS, then Firefox, then agent-browser)")
    p.set_defaults(fn=cmd_auth_export)
    q = a.add_parser("list", help="list profiles, the active one (*), and which have cookies (offline)",
                     description="List the default profile and every ~/.config/muse-cli/profiles/NAME. "
                                 "Read-only: no network, nothing is created.")
    q.add_argument("--json", action="store_true", help="print as JSON")
    q.set_defaults(fn=cmd_auth_list)

    sub.add_parser("chat", help="plain line-by-line chat (the default with no command "
                   "when the full-screen app can't run)").set_defaults(fn=_chat)
    p = sub.add_parser("tui", help="full-screen app (OpenTUI); `chat` is the plain version",
                       description="Full-screen app built on OpenTUI. Needs Bun 1.3.14 or later "
                                   "(offers to install it). Bare `muse-cli` opens it on a terminal "
                                   "when Bun is there; set MUSE_CLI_UI=plain to keep the plain chat. "
                                   "If it cannot connect, press R to retry or L to read your browser login.")
    p.add_argument("--demo", action="store_true",
                   help="made-up data for screenshots; never touches muse.ai")
    p.set_defaults(fn=cmd_tui)
    sub.add_parser("status", help="VM, session count, unread, identity").set_defaults(fn=cmd_status)
    p = sub.add_parser("usage", help="plan usage: weekly limit %% used, reset date, bonus tokens")
    p.add_argument("--json", action="store_true", help="print the summary as JSON")
    p.add_argument("--raw", action="store_true", help="print the server's full subscription object")
    p.set_defaults(fn=cmd_usage)
    p = sub.add_parser("invite", help="your invite code, uses left, rewards earned (read-only)")
    p.add_argument("--json", action="store_true", help="print the summary as JSON")
    p.add_argument("--raw", action="store_true", help="print the server's full invite object")
    p.add_argument("--create", action="store_true",
                   help="create your code first if you have none (a write; no-op if one exists)")
    p.set_defaults(fn=cmd_invite)
    p = sub.add_parser("redeem", help="redeem a friend's invite code (within 48h of joining)")
    p.add_argument("code"); p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_redeem)
    p = sub.add_parser("threads", help="list chats and side chats")
    p.add_argument("--all", dest="archived", action="store_true", help="include archived")
    p.set_defaults(fn=cmd_threads)
    p = sub.add_parser("history", help="read chat messages")
    p.add_argument("--thread", default=None); p.add_argument("--limit", type=int, default=10)
    p.add_argument("--raw", action="store_true")
    p.add_argument("--download", metavar="DIR", default=None,
                   help="also save files (images/videos) from these messages into DIR")
    p.set_defaults(fn=cmd_history)
    p = sub.add_parser("send", help="send the agent a message")
    p.add_argument("text"); p.add_argument("--thread", default=None)
    p.add_argument("--wait", type=int, default=90,
                   help="max seconds to wait for the turn to finish (0 = only wait for delivery)")
    p.add_argument("--until-done", action="store_true", help="wait with no practical time limit")
    p.add_argument("--text", dest="plain_text", action="store_true",
                   help="print the final reply as plain text instead of JSON")
    p.add_argument("--ack-timeout", type=int, default=30, help="seconds to wait for the delivery ack")
    p.add_argument("--download", metavar="DIR", default=None,
                   help="save files the reply produced into DIR (needs --wait)")
    _auto_approve_flags(p)
    _auto_allow_once_flags(p)
    p.set_defaults(fn=cmd_send)
    p = sub.add_parser("wait", help="block until the agent's turn ends (0 ok, 2 failed, 4 needs human, 124 timeout)")
    p.add_argument("--thread", default=None); p.add_argument("--after-seq", type=int, default=None)
    p.add_argument("--timeout", type=int, default=600); p.add_argument("--json", action="store_true")
    p.add_argument("--require-running", action="store_true",
                   help="ignore an already-finished status until a new run starts")
    _auto_approve_flags(p)
    _auto_allow_once_flags(p)
    p.set_defaults(fn=cmd_wait)
    p = sub.add_parser("approvals", help="list pending approvals (network access etc.)")
    p.add_argument("--recent", action="store_true"); p.add_argument("--raw", action="store_true")
    p.add_argument("--approve-all", action="store_true",
                   help="approve every pending approval with allow_always")
    p.set_defaults(fn=cmd_approvals)
    p = sub.add_parser("approve", help="approve a pending request (or --all)")
    p.add_argument("id", nargs="?", default=None)
    p.add_argument("--all", action="store_true", help="approve every pending approval")
    g = p.add_mutually_exclusive_group()
    for k in ("once", "session", "today", "always"):
        g.add_argument(f"--{k}", action="store_true", help=f"allow_{k}")
    p.set_defaults(fn=cmd_decide(_approve_decision))
    p = sub.add_parser("auto-approve",
                       help="let wait/send approve every approval with allow_always (on|off|status); "
                            "once on|off controls the allow_once fallback")
    p.add_argument("state", nargs="?", default="status",
                   choices=["on", "always", "off", "status", "once"])
    p.add_argument("once_state", nargs="?", default=None, choices=["on", "off", "status"])
    p.set_defaults(fn=cmd_auto_approve)
    p = sub.add_parser("deny", help="deny a pending request"); p.add_argument("id")
    p.add_argument("--always", action="store_true", help="deny_always")
    p.set_defaults(fn=cmd_decide(lambda a: "deny_always" if a.always else "deny"))
    p = sub.add_parser("files", help="list files (images/videos) in recent messages")
    p.add_argument("--thread", default=None); p.add_argument("--limit", type=int, default=20)
    p.set_defaults(fn=cmd_files)
    p = sub.add_parser("download", help="download a file the agent produced")
    p.add_argument("ref", help="sandbox:// path, media URL, message id, or history seq")
    p.add_argument("-o", "--output", default=".", help="directory to save into (default .)")
    p.add_argument("--thread", default=None, help="side chat to search for a message id/seq")
    p.add_argument("--limit", type=int, default=50, help="messages to search for a message id/seq")
    p.add_argument("-f", "--force", action="store_true", help="overwrite existing files")
    p.set_defaults(fn=cmd_download)
    p = sub.add_parser("watch", help="tail live agent events")
    p.add_argument("--timeout", type=int, default=60); p.add_argument("--n", type=int, default=50)
    p.add_argument("--all", action="store_true"); p.add_argument("--thread", default=None)
    p.set_defaults(fn=cmd_watch)
    p = sub.add_parser("feed", help="list feed units")
    p.add_argument("--limit", type=int, default=None); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_feed)
    sub.add_parser("feed-status", help="feed refresh status").set_defaults(fn=cmd_feed_status)
    p = sub.add_parser("feed-react", help="react to a feed unit")
    p.add_argument("unit"); p.add_argument("reaction", nargs="?", default="love",
                   choices=["like", "love", "dislike"], help="default: love")
    p.set_defaults(fn=cmd_feed_react)
    sub.add_parser("feed-prompt", help="show feed prompt").set_defaults(fn=cmd_feed_prompt)
    sub.add_parser("goals", help="list goals").set_defaults(fn=cmd_goals)
    p = sub.add_parser("goal", help="show one goal"); p.add_argument("id"); p.set_defaults(fn=cmd_goal)
    sub.add_parser("ideas", help="list idea cards").set_defaults(fn=cmd_ideas)
    p = sub.add_parser("idea", help="show one idea"); p.add_argument("id"); p.set_defaults(fn=cmd_idea)
    p = sub.add_parser("idea-exec", help="execute an idea (agent acts on it)")
    p.add_argument("id")
    p.add_argument("--thread", default=None,
                   help="side chat to run it in (the server may ignore this and use the main chat)")
    p.set_defaults(fn=cmd_idea_exec)
    p = sub.add_parser("tasks", help="list scheduled tasks (reminders, recurring jobs)")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_tasks)
    p = sub.add_parser("task-runs", help="recent runs of scheduled tasks")
    p.add_argument("--job", default=None, help="only runs of this task id")
    p.add_argument("--limit", type=int, default=10); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_task_runs)
    p = sub.add_parser("task-run", help="run a scheduled task now (agent does the work)")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_run)
    p = sub.add_parser("voices", help="browse the voice catalog")
    p.add_argument("--search", default=None, help="free-text search (name, accent, tone)")
    p.add_argument("--gender", default=None, choices=["F", "M", "N"])
    p.add_argument("--accent", default=None, help="e.g. American, British, Indian")
    p.add_argument("--tone", default=None, help="e.g. Warm, Friendly, Calm")
    p.add_argument("--limit", type=int, default=50); p.add_argument("--offset", type=int, default=0)
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_voices)
    sub.add_parser("voice", help="show the agent's current voice").set_defaults(fn=cmd_voice)
    p = sub.add_parser("email", help="the agent's Muse Mail inbox: mailbox and threads")
    p.add_argument("--cursor", default=None, help="next_cursor from a previous page")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_email)
    p = sub.add_parser("email-thread", help="read one Muse Mail thread")
    p.add_argument("id"); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_email_thread)
    p = sub.add_parser("email-message", help="read one Muse Mail message")
    p.add_argument("id"); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_email_message)
    p = sub.add_parser("email-attachment", help="save a Muse Mail attachment")
    p.add_argument("message", help="message id"); p.add_argument("index", type=int,
                   help="attachment index from email-thread / email-message")
    p.add_argument("-o", "--output", default=".", help="directory to save into (default .)")
    p.add_argument("-f", "--force", action="store_true", help="overwrite an existing file")
    p.set_defaults(fn=cmd_email_attachment)
    p = sub.add_parser("peers", help="Trusted Network status and connected Muse agents")
    p.add_argument("--limit", type=int, default=50); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_peers)
    p = sub.add_parser("export-data", help="download all your agent's data as a ZIP")
    p.add_argument("-o", "--output", default=".",
                   help="directory (file name comes from the server) or .zip path (default .)")
    p.add_argument("-f", "--force", action="store_true", help="overwrite an existing file")
    p.add_argument("--timeout", type=int, default=None,
                   help="seconds to wait (default: the web app's limit, 65 minutes)")
    p.set_defaults(fn=cmd_export_data)
    sub.add_parser("unread", help="unread counts").set_defaults(fn=cmd_unread)
    p = sub.add_parser("seen", help="mark a thread seen"); p.add_argument("thread")
    p.set_defaults(fn=cmd_seen)
    p = sub.add_parser("session-start", help="start a new side chat")
    p.add_argument("--title", default=None); p.set_defaults(fn=cmd_session_start)
    for kind, help_text in [("rename", "rename a session"), ("pin", "pin a session"),
                            ("unpin", "unpin a session"), ("archive", "archive a session"),
                            ("unarchive", "unarchive a session"), ("delete", "delete a session")]:
        p = sub.add_parser(f"session-{kind}", help=help_text)
        p.add_argument("id")
        if kind == "rename":
            p.add_argument("title")
        p.set_defaults(fn=cmd_session_op(kind))
    sub.add_parser("wake", help="request a VM wake").set_defaults(fn=cmd_wake)
    p = sub.add_parser("stop", help="stop Muse's current turn (like the app's Stop button)")
    p.add_argument("--thread", default=None, help="side chat session id (default: main chat)")
    p.set_defaults(fn=cmd_stop)
    from .telegram import add_telegram_parser
    add_telegram_parser(sub)
    p = sub.add_parser("fs", help="browse/read/write Muse's System Files (agent home)")
    f = p.add_subparsers(dest="op", required=True)
    q = f.add_parser("ls", help="list a folder (default: System Files root)")
    q.add_argument("path", nargs="?", default=""); q.add_argument("-l", "--long", action="store_true")
    q.add_argument("-a", "--all", action="store_true", help="include dotfiles")
    q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_fs_ls)
    q = f.add_parser("tree", help="recursive listing")
    q.add_argument("path", nargs="?", default=""); q.add_argument("--depth", type=int, default=2)
    q.add_argument("-a", "--all", action="store_true"); q.add_argument("--json", action="store_true")
    q.set_defaults(fn=cmd_fs_tree)
    q = f.add_parser("stat", help="file/folder metadata"); q.add_argument("path"); q.set_defaults(fn=cmd_fs_stat)
    q = f.add_parser("cat", help="print a file"); q.add_argument("path")
    q.add_argument("--max-bytes", type=int, default=None); q.add_argument("--binary", action="store_true")
    q.set_defaults(fn=cmd_fs_cat)
    q = f.add_parser("get", help="download a file (or folder with -r)"); q.add_argument("path")
    q.add_argument("-o", "--output", default="."); q.add_argument("-r", "--recursive", action="store_true")
    q.set_defaults(fn=cmd_fs_get)
    q = f.add_parser("find", help="search by name substring"); q.add_argument("name")
    q.add_argument("--limit", type=int, default=None); q.set_defaults(fn=cmd_fs_find)
    q = f.add_parser("put", help="upload a local file (or folder with -r)")
    q.add_argument("local"); q.add_argument("remote"); q.add_argument("-r", "--recursive", action="store_true")
    q.add_argument("-n", "--no-clobber", action="store_true"); q.set_defaults(fn=cmd_fs_put)
    q = f.add_parser("write", help="write stdin to a remote file"); q.add_argument("remote")
    q.add_argument("--append", action="store_true"); q.add_argument("-n", "--no-clobber", action="store_true")
    q.set_defaults(fn=cmd_fs_write)
    q = f.add_parser("edit", help="edit a remote file in $EDITOR or with --replace OLD NEW")
    q.add_argument("remote"); q.add_argument("--replace", nargs=2, action="append", metavar=("OLD", "NEW"))
    q.set_defaults(fn=cmd_fs_edit)
    q = f.add_parser("mkdir", help="create a folder (with parents)"); q.add_argument("path"); q.set_defaults(fn=cmd_fs_mkdir)
    q = f.add_parser("mv", help="move/rename"); q.add_argument("src"); q.add_argument("dst")
    q.add_argument("-f", "--force", action="store_true", help="overwrite destination"); q.set_defaults(fn=cmd_fs_mv)
    q = f.add_parser("rm", help="delete (requires --yes)"); q.add_argument("path")
    q.add_argument("-r", "--recursive", action="store_true"); q.add_argument("--yes", action="store_true")
    q.set_defaults(fn=cmd_fs_rm)
    p = sub.add_parser("update", help="upgrade this install and its agent skill to the latest release")
    p.add_argument("--skill", action="store_true",
                   help="only install or refresh the agent skill (no package upgrade)")
    p.set_defaults(fn=cmd_update)
    p = sub.add_parser("search", help="search messages across chats")
    p.add_argument("query", help="search query")
    p.add_argument("--thread", default=None, help="limit search to one side chat")
    p.add_argument("--limit", type=int, default=20); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_search)
    p = sub.add_parser("delete-message", help="delete one message from a chat")
    p.add_argument("message_id", help="message id from `history`")
    p.add_argument("--thread", default=None, help="side chat id (omit for main chat)")
    p.set_defaults(fn=cmd_delete_message)
    p = sub.add_parser("delete-turn", help="delete a conversation turn by message id")
    p.add_argument("message_id", help="message id from `history`")
    p.add_argument("--thread", default=None, help="side chat id (omit for main chat)")
    p.set_defaults(fn=cmd_delete_turn)
    p = sub.add_parser("activity", help="list recent agent activity")
    p.add_argument("--limit", type=int, default=20); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_activity)
    p = sub.add_parser("goal-actions", help="list recorded activity actions for a goal")
    p.add_argument("id", help="goal id from `goals`")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(fn=cmd_goal_actions)
    p = sub.add_parser("task-pause", help="pause a scheduled task")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_pause)
    p = sub.add_parser("task-resume", help="resume a paused scheduled task")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_resume)
    p = sub.add_parser("task-delete", help="delete a scheduled task")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_delete)
    p = sub.add_parser("connectors", help="list integrations and connection states")
    p.add_argument("--connected", action="store_true", help="only connected integrations")
    p.add_argument("--search", default=None, help="filter by id, name, or description")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_connectors)
    p = sub.add_parser("connector", help="show one connector (and its accounts if multi-account)")
    p.add_argument("id", help="connector id from `connectors`")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_connector)
    p = sub.add_parser("connector-webhooks", help="show webhook sources for a connector")
    p.add_argument("id", help="connector id from `connectors`")
    p.add_argument("--account", default=None, help="account id for multi-account connectors")
    p.set_defaults(fn=cmd_connector_webhooks)
    p = sub.add_parser("connector-reconnect", help="get a reconnect URL for a connector or account")
    p.add_argument("id", help="connector id from `connectors`")
    p.add_argument("--account", default=None, help="account id for multi-account connectors")
    p.add_argument("--thread", default=None, help="optional chat session id")
    p.set_defaults(fn=cmd_connector_reconnect)
    p = sub.add_parser("spaces", help="list your Muse Spaces")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_spaces)
    p = sub.add_parser("space-rename", help="rename a Space")
    p.add_argument("slug", help="space slug from `spaces`")
    p.add_argument("name", help="new display name")
    p.set_defaults(fn=cmd_space_rename)
    p = sub.add_parser("space-side-chat", help="get or set the side chat linked to a Space")
    p.add_argument("space", help="space UUID or slug from `spaces`")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--set", metavar="SESSION_ID", default=None, help="link this side chat id")
    g.add_argument("--clear", action="store_true", help="unlink the side chat")
    p.set_defaults(fn=cmd_space_side_chat)
    p = sub.add_parser("space-share", help="show sharing status, settings, or safety review for a Space")
    p.add_argument("slug", help="space slug from `spaces`")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--settings", action="store_true", help="show share settings and disclosure")
    g.add_argument("--review", action="store_true", help="show safety review")
    p.set_defaults(fn=cmd_space_share)
    p = sub.add_parser("space-export", help="download a Space as standalone HTML")
    p.add_argument("slug", help="space slug from `spaces`")
    p.add_argument("-o", "--output", default=".", help="directory (end with / to create) or .html file path (default .)")
    p.add_argument("-f", "--force", action="store_true", help="overwrite an existing file")
    p.set_defaults(fn=cmd_space_export)
    p = sub.add_parser("space-template", help="publish, withdraw, inspect tables, or preview card for Space templates")
    st = p.add_subparsers(dest="op", required=True)
    sp = st.add_parser("publish", help="publish a Space as a template")
    sp.add_argument("slug", help="space slug from `spaces`")
    sp.add_argument("--confirmation-token", default=None, help="optional confirmation token")
    sp.add_argument("--body", default=None, help="extra JSON object body fields")
    sp.set_defaults(fn=cmd_space_template)
    sp = st.add_parser("withdraw", help="unpublish a shared Space template")
    sp.add_argument("slug", help="space slug from `spaces`")
    sp.set_defaults(fn=cmd_space_template)
    sp = st.add_parser("tables", help="prepare or inspect tables for a Space template (110 s default timeout)")
    sp.add_argument("slug", help="space slug from `spaces`")
    sp.add_argument("--timeout", type=int, default=None, help="seconds to wait (default: 110)")
    sp.set_defaults(fn=cmd_space_template)
    sp = st.add_parser("card", help="preview a template gallery card from its link")
    sp.add_argument("link", help="template share URL")
    sp.set_defaults(fn=cmd_space_template)
    p = sub.add_parser("peers-suggestions", help="list or search Trusted Network peer suggestions")
    p.add_argument("--purpose", default=None, help="optional suggestion purpose (default: add_connection on search)")
    p.add_argument("--search", default=None, help="search people by query")
    p.set_defaults(fn=cmd_peers_suggestions)
    sub.add_parser("peers-inbox", help="list pending Trusted Network invitations").set_defaults(fn=cmd_peers_inbox)
    p = sub.add_parser("peers-accept", help="accept a Trusted Network inbox invitation by delivery id")
    p.add_argument("delivery_id", help="delivery id from `peers-inbox`")
    p.set_defaults(fn=cmd_peers_accept)
    p = sub.add_parser("peers-connect", help="connect with a peer connection id")
    p.add_argument("connection_id", help="connection id")
    p.set_defaults(fn=cmd_peers_connect)
    p = sub.add_parser("peers-confirm", help="confirm a pending peer relationship request")
    p.add_argument("id", help="relationship_generation_id")
    p.set_defaults(fn=cmd_peers_confirm)
    p = sub.add_parser("peers-invite-link", help="fetch the share link for a peer invite")
    p.add_argument("invite_id", help="invite id")
    p.set_defaults(fn=cmd_peers_invite_link)
    p = sub.add_parser("nodes", help="list paired devices (nodes)")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_nodes)
    p = sub.add_parser("node-rename", help="rename a paired device (node)")
    p.add_argument("id", help="node id from `nodes`")
    p.add_argument("name", help="new display name")
    p.set_defaults(fn=cmd_node_rename)
    sub.add_parser("travelers", help="list saved traveler profiles").set_defaults(fn=cmd_travelers)
    p = sub.add_parser("avatar", help="show the agent's avatar assets or videos")
    p.add_argument("--videos", action="store_true", help="list avatar videos instead of assets")
    p.set_defaults(fn=cmd_avatar)
    p = sub.add_parser("raw", help="call any gateway method (escape hatch)")
    p.add_argument("method"); p.add_argument("--body", default=None)
    p.add_argument("--param", action="append", default=[], help="path param k=v (repeatable)")
    p.add_argument("--query", action="append", default=[], help="query param k=v (repeatable)")
    p.add_argument("-o", "--output", default=None, help="save raw response bytes to FILE")
    p.add_argument("--timeout", type=int, default=None,
                   help="seconds to wait (default: the method's own limit, else 30)")
    p.set_defaults(fn=cmd_raw)
    return ap


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    profile_error = None
    try:
        activate_profile(resolve_profile(_prescan_profile(argv)))
    except ValueError as e:
        profile_error = str(e)
        activate_profile(DEFAULT_PROFILE)

    ap = build_parser()
    args = ap.parse_args(argv)
    if profile_error:
        ap.error(profile_error)
    try:
        activate_profile(resolve_profile(args.profile))
    except ValueError as e:
        ap.error(str(e))
    if args.cmd is None:
        from . import tui
        bun = tui.should_open()
        if bun:
            args.cmd, args.fn, args.bun, args.ask = "tui", cmd_tui, bun, False
        else:
            args.cmd, args.fn = "chat", _chat
    # A piped command prints JSON. The notice stays off unless both streams
    # are a terminal, and `update` is already doing the upgrade.
    demo = args.cmd == "tui" and (getattr(args, "demo", False)
                                   or os.environ.get("MUSE_CLI_DEMO") == "1")
    notice = None if args.cmd == "update" or demo else start_update_check()
    if args.cmd == "tui":
        args.update_check = notice
    try:
        try:
            args.fn(args)
            # Flush here: with a block-buffered pipe, a closed reader only
            # surfaces at flush time, which would otherwise be after this handler.
            sys.stdout.flush()
        except AuthError as e:
            print(f"auth error: {e}", file=sys.stderr)
            sys.exit(2)
        except GatewayError as e:
            print(f"gateway error: {e}", file=sys.stderr)
            sys.exit(3)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            sys.exit(2)
        except TimeoutError as e:
            print(f"timeout: {e}", file=sys.stderr)
            sys.exit(4)
        except BrokenPipeError:
            # The reader (`head`, `jq -e`) closed early. Point stdout at devnull
            # so the interpreter's exit-time flush does not raise again.
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            sys.exit(141)
        except KeyboardInterrupt:
            print(file=sys.stderr)
            sys.exit(130)
    finally:
        finish_update_check(notice)


if __name__ == "__main__":
    main()
