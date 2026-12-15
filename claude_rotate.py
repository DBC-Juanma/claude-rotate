#!/usr/bin/env python3
"""claude-rotate: rotate the Claude Code login across several accounts when one hits its usage limit."""
import argparse
import contextlib
import copy
import ctypes
import datetime as dt
import fcntl
import glob
import http.server
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, NamedTuple, Optional

DEFAULT_CONFIG_DIR = str(Path.home() / ".claude")
DEFAULT_ROOT = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "claude-rotate"
GUARD_SECONDS = 120
GUARD_STEP = 5
INFLIGHT_GRACE = 90
NOTE_GRACE = 900
WRAP_UP = "wrap_up"
TAIL_BYTES = 262144
RENEW_EVERY = 6 * 3600
PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
LIMIT_ERROR = "usage_limit_reached"
AUTH_ERROR = "authentication_failed"
REFUSED_STATUSES = (401, 403)
CONTINUE_TEXT = ("Account rotated (claude-rotate). The rotation is not a new task and "
                 "needs no status report. If this session published artifacts, republish each from its local file so it "
                 "lives on the current account and give me the new links; if it published none, say nothing about "
                 "artifacts. Then resume the work you were doing when the usage limit stopped you; that limit no longer "
                 "applies. If no work was in progress (it was finished, or it waits for my answer), reply in one line "
                 "naming what it waits for, and never call it finished while something waits for me.")
NAMED = ("user", "auto")
POLL = 0.5
TYPE_POLLS = 6
PROBE_POLLS = 3
DRAFT_SETTLE = 10
ENTER_TRIES = 4
CLEAR_KEYS = ["C-u", "BSpace"] * (ENTER_TRIES + 2) + ["C-u"]
TITLE_MAX = 80
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
PENDING_FILE = "pending.json"
RC_TEXT = "/remote-control"
RC_RETRY = 30
PROMPT_FREE = ("idle", "shell")
RC_ANYTIME = PROMPT_FREE + ("busy",)
ORCA_PREFIX = "orca:"
ORCA_TIMEOUT = 20
ORCA_KEYS = {"Enter": "\r", "Escape": "\x1b", "Up": "\x1b[A", "Down": "\x1b[B", "C-u": "\x15", "BSpace": "\x7f"}
SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
DIM_RE = re.compile(r"\x1b\[2m.*?(?=\x1b\[(?:0|22)?m|$)")
RC_BROKEN = ("requires a claude.ai subscription", "Unknown command: /remote-control")
RC_DIALOG = (("This session is available in the Claude mobile app", "Remote Control isn't connected"), ("Esc to continue", "esc to close"))
RC_SETTLE = 20
RC_DISCONNECT = "Disconnect this session"
RC_GRACE = 60
RC_TRIES_MAX = 3
RC_DIALOG_WATCH = 120
OWNER_RECHECK = 300
HAND_DISCONNECT = b"<local-command-stdout>Remote Control disconnected.</local-command-stdout>"
MENU_STEPS = 4
RESTART_COOLDOWN = 1800
EXIT_WAIT = 30
SHELLS = ("bash", "zsh", "sh", "fish", "dash")
IDLE_STOPS = ("end_turn", "stop_sequence")
PROBE_STEP = 5
LIVE_EVERY = 300
IDLE_EVERY = 1800
PROFILE_EVERY = 6 * 3600
RESET_GRACE = 60
STAGGER = 10
BACKOFF_MIN = 300
BACKOFF_MAX = 3600
READINGS_FILE = "readings.json"
STATUSLINE_CACHE = ".usage-cache.json"
CACHE_KINDS = (("five", "session"), ("week", "weekly_all"), ("fable", "weekly_scoped"))
PAGE_PORT = 8790


class Proc(NamedTuple):
    pid: int
    config_dir: str
    pane: Optional[str]
    tmux_socket: Optional[str]
    orca_cli: Optional[str] = None


def ancestors(pid: int) -> list:
    """Pids of pid's parent, its parent and so on up to init, nearest first; a process that is gone ends the list."""
    out = []
    while pid > 1:
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except OSError:
            break
        out.append(pid)
    return out


def outer_panes(procs: list, ancestors: Callable = ancestors) -> list:
    """procs, with the pane taken from each claude started under another claude of the same pane.

    A `claude -p` that a session runs inherits its terminal's variables, so it looks like a second session in that
    pane. It has no terminal: keys sent there reach the outer session.
    """
    panes = {p.pid: p.pane for p in procs}
    return [p._replace(pane=None) if p.pane and any(panes.get(a) == p.pane for a in ancestors(p.pid)) else p for p in procs]


def real_list_procs() -> list:
    """Return every running `claude` process as Proc; pane is its tmux pane, else `orca:<handle>` of its Orca terminal,
    and None for a claude started under the claude that holds the pane."""
    out = subprocess.run(["pgrep", "-x", "claude"], capture_output=True, text=True).stdout.split()
    procs = []
    for pid in out:
        try:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            continue
        env = dict(p.split("=", 1) for p in raw.decode(errors="replace").split("\0") if "=" in p)
        cd = env.get("CLAUDE_CONFIG_DIR") or DEFAULT_CONFIG_DIR
        tmux = env.get("TMUX", "")
        if env.get("TMUX_PANE"):
            procs.append(Proc(int(pid), os.path.normpath(cd), env["TMUX_PANE"], tmux.split(",")[0] or None))
        elif env.get("ORCA_TERMINAL_HANDLE") and env.get("ORCA_CLI_COMMAND"):
            pane = ORCA_PREFIX + env["ORCA_TERMINAL_HANDLE"]
            procs.append(Proc(int(pid), os.path.normpath(cd), pane, None, env["ORCA_CLI_COMMAND"]))
        else:
            procs.append(Proc(int(pid), os.path.normpath(cd), None, None))
    return outer_panes(procs)


def _orca(proc: Proc, *args) -> dict:
    """Run the Orca CLI against proc's terminal with args; returns its JSON result, {} when it fails."""
    cmd = [proc.orca_cli, "terminal", *args, "--terminal", proc.pane.removeprefix(ORCA_PREFIX), "--json"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=ORCA_TIMEOUT)
        return json.loads(r.stdout).get("result") or {}
    except (subprocess.TimeoutExpired, ValueError):
        return {}


def _tmux(proc: Proc, *args) -> str:
    cmd = ["tmux"] + (["-S", proc.tmux_socket] if proc.tmux_socket else []) + list(args)
    return subprocess.run(cmd, capture_output=True, text=True).stdout


def real_tmux_send(proc: Proc, keys: list, literal: bool = False) -> None:
    """Send keys (tmux key names, or literal text) to the proc's tmux pane or Orca terminal."""
    if proc.orca_cli:
        _orca(proc, "send", "--text", "".join(keys if literal else (ORCA_KEYS[k] for k in keys)))
        return
    _tmux(proc, "send-keys", "-t", proc.pane, *(["-l"] if literal else []), *keys)


def real_tmux_capture(proc: Proc) -> str:
    """Return the visible screen of the proc's tmux pane (with SGR codes) or Orca terminal (its input box from `draft`)."""
    if proc.orca_cli:
        terminal = _orca(proc, "read", "--screen").get("terminal", {})
        lines = list(terminal.get("tail") or [])
        boxes = [i for i, ln in enumerate(lines) if i and ln.strip().startswith("❯") and lines[i - 1].strip().startswith("─")]
        if boxes:
            lines[boxes[-1]] = ("❯ " + (terminal.get("draft") or "")).rstrip()
        return "\n".join(lines)
    return _tmux(proc, "capture-pane", "-p", "-e", "-t", proc.pane)


def claude_env(config_dir: str) -> dict:
    """Return os.environ pointed at config_dir, without auth variables that would override its OAuth login."""
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")}
    env["CLAUDE_CONFIG_DIR"] = config_dir
    return env


def real_claude_login(config_dir: str, email: Optional[str]) -> None:
    """Run the interactive `claude auth login` against config_dir. Raises if it fails."""
    subprocess.run(["claude", "auth", "login"] + (["--email", email] if email else []), env=claude_env(config_dir), check=True)


def real_token_email(access_token: str) -> Optional[str]:
    """Return the email of the account owning access_token via the OAuth profile endpoint, or None if it cannot be resolved."""
    req = urllib.request.Request(PROFILE_URL, headers={"Authorization": f"Bearer {access_token}", "anthropic-beta": "oauth-2025-04-20"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return (json.load(r).get("account") or {}).get("email")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def real_refresh_oauth(oauth: dict, now_ms: int) -> dict:
    """Refresh a claudeAiOauth with its refresh token the way Claude Code does (POST TOKEN_URL, its CLIENT_ID and the
    token's scopes) and return the new claudeAiOauth: every other key kept, accessToken, refreshToken and expiresAt
    replaced. Raises urllib.error.HTTPError when the server refuses."""
    body = json.dumps({"grant_type": "refresh_token", "refresh_token": oauth["refreshToken"], "client_id": CLIENT_ID,
                       "scope": " ".join(oauth["scopes"])}).encode()
    version = subprocess.run(["claude", "--version"], capture_output=True, text=True, check=True).stdout.split()[0]
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": f"claude-cli/{version} (external, cli)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.load(r)
    return {**oauth, "accessToken": d["access_token"], "refreshToken": d.get("refresh_token") or oauth["refreshToken"],
            "expiresAt": now_ms + int(d["expires_in"]) * 1000}


def oauth_get(url: str, access_token: str) -> dict:
    """One GET of an OAuth endpoint with access_token. Raises urllib.error.HTTPError when it refuses."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}", "anthropic-beta": "oauth-2025-04-20"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def real_read_profile(access_token: str) -> dict:
    """The OAuth profile of the account owning access_token (one request)."""
    return oauth_get(PROFILE_URL, access_token)


def real_read_usage(access_token: str) -> dict:
    """The OAuth usage of the account owning access_token (one request)."""
    return oauth_get(USAGE_URL, access_token)


def real_usage_reset(access_token: str) -> float:
    """Epoch at which the account owning access_token gets its usage back, from the OAuth usage endpoint: the latest
    resets_at of its exhausted limits (percent >= 100), or of the active limit when none reads 100. Raises if the
    endpoint cannot be read or names no reset."""
    limits = real_read_usage(access_token)["limits"]
    hit = [x for x in limits if (x.get("percent") or 0) >= 100 and x.get("resets_at")]
    hit = hit or [x for x in limits if x.get("is_active") and x.get("resets_at")]
    return max(dt.datetime.fromisoformat(x["resets_at"]).timestamp() for x in hit)


class Ctx:
    """Runtime context: state locations and injectable side effects."""

    def __init__(self, root: Path = DEFAULT_ROOT, now: Callable = time.time, sleep: Callable = time.sleep,
                 list_procs: Callable = real_list_procs,
                 tmux_send: Callable = real_tmux_send, tmux_capture: Callable = real_tmux_capture, out=None,
                 token_email: Callable = real_token_email, claude_login: Callable = real_claude_login,
                 usage_reset: Callable = real_usage_reset, refresh_oauth: Callable = real_refresh_oauth,
                 read_profile: Callable = real_read_profile, read_usage: Callable = real_read_usage):
        self.root = Path(root)
        self.now = now
        self.sleep = sleep
        self.list_procs = list_procs
        self.tmux_send = tmux_send
        self.tmux_capture = tmux_capture
        self.token_email = token_email
        self.claude_login = claude_login
        self.usage_reset = usage_reset
        self.refresh_oauth = refresh_oauth
        self.read_profile = read_profile
        self.read_usage = read_usage
        self.out = out or sys.stdout
        self._depth = 0
        self._fh = None

    @property
    def vault(self) -> Path:
        return self.root / "accounts"

    def log(self, event: str, **kv) -> None:
        ts = dt.datetime.fromtimestamp(self.now()).strftime("%Y-%m-%d %H:%M:%S")
        extra = " ".join(f"{k}={v}" for k, v in kv.items() if v is not None)
        print(f"{ts} {event} {extra}".rstrip(), file=self.out, flush=True)

    @contextlib.contextmanager
    def lock(self):
        """Exclusive, re-entrant inter-process lock."""
        if self._depth == 0:
            self.root.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.root / "lock", "w")
            fcntl.flock(self._fh, fcntl.LOCK_EX)
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1
            if self._depth == 0:
                fcntl.flock(self._fh, fcntl.LOCK_UN)
                self._fh.close()
                self._fh = None


def atomic_write_json(path: Path, obj, mode: int = 0o600) -> None:
    """Write obj as JSON to path atomically with the given mode."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def read_json(path: Path, default=None):
    """Read JSON from path; return default if missing."""
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def ensure_private_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)


def load_config(ctx: Ctx) -> dict:
    """Load config, creating it with defaults when missing."""
    path = ctx.root / "config.json"
    cfg = read_json(path)
    if cfg is None:
        ensure_private_dir(ctx.root)
        cfg = {"config_dirs": [DEFAULT_CONFIG_DIR], "order": []}
        atomic_write_json(path, cfg)
    return cfg


def save_config(ctx: Ctx, cfg: dict) -> None:
    ensure_private_dir(ctx.root)
    atomic_write_json(ctx.root / "config.json", cfg)


def load_state(ctx: Ctx) -> dict:
    st = read_json(ctx.root / "state.json", {})
    st.setdefault("limited", {})
    st.setdefault("guards", {})
    st.setdefault("switched_at", {})
    st.setdefault("dead", {})
    st.setdefault("renewed", {})
    return st


def save_state(ctx: Ctx, st: dict) -> None:
    ensure_private_dir(ctx.root)
    atomic_write_json(ctx.root / "state.json", st)


def slot_path(ctx: Ctx, email: str) -> Path:
    return ctx.vault / f"{email}.json"


def load_slot(ctx: Ctx, email: str) -> Optional[dict]:
    return read_json(slot_path(ctx, email))


def save_slot(ctx: Ctx, slot: dict) -> None:
    ensure_private_dir(ctx.vault)
    slot["updated_at"] = ctx.now()
    atomic_write_json(slot_path(ctx, slot["email"]), slot)


def list_slots(ctx: Ctx) -> list:
    if not ctx.vault.is_dir():
        return []
    return [read_json(p) for p in sorted(ctx.vault.glob("*.json"))]


def creds_path(cd: str) -> Path:
    return Path(cd) / ".credentials.json"


def live_oauth(cd: str) -> Optional[dict]:
    return (read_json(creds_path(cd), {}) or {}).get("claudeAiOauth")


def write_live_oauth(cd: str, oauth: dict) -> None:
    """Replace only claudeAiOauth in the credentials file, keeping every other key."""
    data = read_json(creds_path(cd), {}) or {}
    data["claudeAiOauth"] = oauth
    atomic_write_json(creds_path(cd), data)


def account_path(cd: str) -> Path:
    """The file holding oauthAccount: ~/.claude.json for the default ~/.claude dir, else <cd>/.claude.json."""
    return Path.home() / ".claude.json" if Path(cd) == Path(DEFAULT_CONFIG_DIR) else Path(cd) / ".claude.json"


def live_account(cd: str) -> Optional[dict]:
    return (read_json(account_path(cd), {}) or {}).get("oauthAccount")


def move_key(account: dict) -> str:
    """Claude Code's name for an account's login in approvedAccountMoves: login:<accountUuid>:<organizationUuid>."""
    return f"login:{account['accountUuid']}:{account['organizationUuid']}"


def write_live_account(ctx: "Ctx", cd: str, account: dict) -> None:
    """Replace oauthAccount in .claude.json and approve in approvedAccountMoves every move between enrolled accounts, in
    one atomic write, so a session started on one account goes on after a switch without Claude Code's "This session
    belongs to another account" dialog. Every other key is kept."""
    path = account_path(cd)
    data = read_json(path, {}) or {}
    data["oauthAccount"] = account
    logins = [move_key(s["oauthAccount"]) for s in list_slots(ctx)]
    data["approvedAccountMoves"] = {**data.get("approvedAccountMoves", {}),
                                    **{f"{a}>{b}": True for a in logins for b in logins if a != b}}
    atomic_write_json(path, data)


def current_email(cd: str) -> Optional[str]:
    acc = live_account(cd)
    return acc.get("emailAddress") if acc else None


def enroll(ctx: Ctx, cd: str) -> str:
    """Snapshot the account logged in cd into the vault after checking the token's owner; return its email."""
    with ctx.lock():
        acc, oauth = live_account(cd), live_oauth(cd)
        if not acc or not acc.get("emailAddress") or not oauth:
            raise SystemExit(f"no logged-in account found in {cd}")
        email = acc["emailAddress"]
        owner = ctx.token_email(oauth["accessToken"])
        if owner != email:
            raise SystemExit(f"the token in {cd} belongs to {owner or 'an account that could not be resolved'}, not {email}")
        save_slot(ctx, {"email": email, "claudeAiOauth": oauth, "oauthAccount": acc})
        cfg = load_config(ctx)
        if email not in cfg["order"]:
            cfg["order"].append(email)
            save_config(ctx, cfg)
        st = load_state(ctx)
        if st["dead"].pop(email, None):
            save_state(ctx, st)
        ctx.log("enroll", email=email, config_dir=cd)
        return email


def login(ctx: Ctx, email: Optional[str] = None) -> str:
    """Log in to a new account in a throwaway config dir, enroll it and delete the dir; return its email."""
    with tempfile.TemporaryDirectory(prefix="claude-rotate-login-") as tmp:
        ctx.claude_login(tmp, email)
        got = enroll(ctx, tmp)
    print(f"enrolled {got}", file=ctx.out)
    return got


def switch(ctx: Ctx, cd: str, target: str, reason: str = "use") -> None:
    """Switch cd to the target account, saving the outgoing account's live tokens first."""
    with ctx.lock():
        slot = load_slot(ctx, target)
        if slot is None:
            raise SystemExit(f"account {target} is not enrolled")
        if not usable_oauth(slot.get("claudeAiOauth")):
            _mark_dead(ctx, target, "vault slot has no usable tokens")
            raise SystemExit(f"account {target} has no usable tokens; log in again and run enroll")
        dead = load_state(ctx)["dead"].get(target)
        if dead:
            raise SystemExit(f"account {target} failed ({dead['reason']}); it is tried again on its next renewal, or log in again and run enroll")
        prev = current_email(cd)
        live = live_oauth(cd)
        if prev and prev != target and live and load_slot(ctx, prev):
            ps = load_slot(ctx, prev)
            ps["claudeAiOauth"] = live
            save_slot(ctx, ps)
        write_live_oauth(cd, slot["claudeAiOauth"])
        write_live_account(ctx, cd, slot["oauthAccount"])
        st = load_state(ctx)
        st["guards"][cd] = {"target": target, "prev": prev, "until": ctx.now() + GUARD_SECONDS}
        st["switched_at"][cd] = ctx.now()
        save_state(ctx, st)
        ctx.log("switch", reason=reason, config_dir=cd, **{"from": prev, "to": target})


def is_limited(st: dict, email: str, now: float) -> bool:
    return st["limited"].get(email, 0) > now


def is_dead(st: dict, email: str) -> bool:
    return email in st["dead"]


def next_available(ctx: Ctx, cur: Optional[str]) -> Optional[str]:
    """Round-robin: the next enrolled account after cur that is not limited."""
    cfg, st, now = load_config(ctx), load_state(ctx), ctx.now()
    order = cfg["order"]
    if not order:
        return None
    start = order.index(cur) + 1 if cur in order else 0
    for i in range(len(order)):
        cand = order[(start + i) % len(order)]
        slot = load_slot(ctx, cand)
        if cand != cur and slot and usable_oauth(slot.get("claudeAiOauth")) and not is_limited(st, cand, now) and not is_dead(st, cand):
            return cand
    return None


def live_emails(ctx: Ctx) -> set:
    """Emails currently logged in on any configured config dir."""
    return {e for e in (current_email(cd) for cd in load_config(ctx)["config_dirs"] if Path(cd).is_dir()) if e}


def usable_oauth(o) -> bool:
    return isinstance(o, dict) and bool(o.get("accessToken")) and bool(o.get("refreshToken"))


def renew(ctx: Ctx, email: str) -> str:
    """Refresh an idle account's tokens with its refresh token at the OAuth endpoint (no quota spent, so a limited
    account renews too). Returns 'ok', 'dead' (the server refused the refresh token) or 'error'.

    Holds the lock throughout so no switch can hand out the token being rotated; the slot is written right after the
    server answers, since the old refresh token stops working once it is used.
    """
    with ctx.lock():
        slot = load_slot(ctx, email)
        if slot is None or not usable_oauth(slot.get("claudeAiOauth")):
            return _mark_dead(ctx, email, "vault slot has no usable tokens")
        try:
            new = ctx.refresh_oauth(slot["claudeAiOauth"], int(ctx.now() * 1000))
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace").strip().replace("\n", " ")[:160]
            if e.code in (400, 401) and "invalid_grant" in text:
                return _mark_dead(ctx, email, text)
            ctx.log("renew_error", email=email, reason=f"HTTP {e.code} {text}")
            return "error"
        except (urllib.error.URLError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as e:
            ctx.log("renew_error", email=email, reason=f"{type(e).__name__} {e}")
            return "error"
        slot["claudeAiOauth"] = new
        save_slot(ctx, slot)
        st = load_state(ctx)
        st["renewed"][email] = ctx.now()
        st["dead"].pop(email, None)
        save_state(ctx, st)
        ctx.log("renewed", email=email, expires=fmt_ts(new["expiresAt"] / 1000))
        return "ok"


def _mark_dead(ctx: Ctx, email: str, reason: str, by: Optional[str] = None) -> str:
    """Mark email failed for reason; by names the source ("probe" for the accounts page reader) when not a login or renewal."""
    st = load_state(ctx)
    st["dead"][email] = {"since": (st["dead"].get(email) or {}).get("since", ctx.now()), "reason": reason, "checked": ctx.now(),
                         **({"by": by} if by else {})}
    save_state(ctx, st)
    ctx.log("account_dead", email=email, reason=reason, by=by)
    return "dead"


def last_try(st: dict, email: str) -> float:
    """When the account last renewed or last failed."""
    return max(st["renewed"].get(email, 0), (st["dead"].get(email) or {}).get("checked", 0))


def renew_due(ctx: Ctx, force: bool = False) -> dict:
    """Renew every idle (non-live) enrolled account that is due (all of them when force); return {email: result}.

    A failed account stays enrolled and is tried again RENEW_EVERY after it failed; a renewal that works puts it back
    in the rotation.
    """
    with ctx.lock():
        cfg, st, live = load_config(ctx), load_state(ctx), live_emails(ctx)
        due = [e for e in cfg["order"] if e not in live and load_slot(ctx, e) is not None and
               (force or ctx.now() - last_try(st, e) >= RENEW_EVERY)]
    return {e: renew(ctx, e) for e in due}


def check(ctx: Ctx) -> int:
    """Renew all idle accounts now and print one line each; exit code 1 if any is dead or errored."""
    results = renew_due(ctx, force=True)
    live = live_emails(ctx)
    for e in load_config(ctx)["order"]:
        print(f"  {e}: " + (results.get(e) or ("live (in use, not renewed)" if e in live else "skipped")), file=ctx.out)
    return 0 if all(r == "ok" for r in results.values()) else 1


class Hit(NamedTuple):
    kind: str
    text: str
    ts: Optional[float]
    uuid: Optional[str]
    resets: Optional[float] = None
    note: bool = False


def entry_ts(e: dict) -> Optional[float]:
    """Epoch of a transcript entry's ISO timestamp, or None."""
    try:
        return dt.datetime.fromisoformat(str(e["timestamp"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return None


def entry_error(line: str) -> Optional[Hit]:
    """Return a Hit when this transcript line is Claude Code's own usage-limit ('limit') error, or an error saying the login
    cannot serve Claude Code ('auth': an expired login, or a 401/403 such as an organization that disabled subscription
    access), else None.

    Read from the structured fields Claude Code writes on the entry (apiError, error, quotaLimits), never from its text.
    """
    try:
        e = json.loads(line)
    except ValueError:
        return None
    if not isinstance(e, dict) or e.get("type") != "assistant" or not e.get("isApiErrorMessage"):
        return None
    msg = e.get("message") if isinstance(e.get("message"), dict) else {}
    if msg.get("model") != "<synthetic>":
        return None
    refused = e.get("error") == AUTH_ERROR or e.get("apiErrorStatus") in REFUSED_STATUSES
    kind = "limit" if e.get("apiError") == LIMIT_ERROR else "auth" if refused else None
    if kind is None:
        return None
    content = msg.get("content")
    if isinstance(content, list):
        content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
    resets = (e.get("quotaLimits") or {}).get("resetsAt")
    return Hit(kind, str(content or ""), entry_ts(e), e.get("uuid"), float(resets) if resets else None)



def last_turn_entry(path: str) -> Optional[str]:
    """The last user or assistant line of a transcript, read from its tail."""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - TAIL_BYTES))
            lines = fh.read().split(b"\n")
    except OSError:
        return None
    for raw in reversed(lines):
        line = raw.decode(errors="replace")
        try:
            t = json.loads(line).get("type")
        except (ValueError, AttributeError):
            continue
        if t in ("user", "assistant"):
            return line
    return None


def entry_note(line: str) -> Optional[Hit]:
    """Return a limit Hit when this transcript line is Claude Code's notice that the usage limit is reached and the turn
    is ending on a grace allowance (usageLimitNote "wrap_up"), else None: its other value, "release", takes the notice
    back. Read from the entry's usageLimitNote field, never from its text."""
    try:
        e = json.loads(line)
    except ValueError:
        return None
    if not isinstance(e, dict) or e.get("type") != "user" or e.get("usageLimitNote") != WRAP_UP:
        return None
    return Hit("limit", WRAP_UP, entry_ts(e), e.get("uuid"), None, True)


def is_prompt(e: dict) -> bool:
    """Whether a transcript user entry starts a turn: not a tool result and not a note Claude Code added itself."""
    content = (e.get("message") or {}).get("content") if isinstance(e.get("message"), dict) else None
    tool = isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content)
    return not (tool or e.get("isMeta") or "toolUseResult" in e)


def closing_note(path: str) -> Optional[Hit]:
    """The usage-limit notice of a transcript's last turn, read from its tail; None when a turn started after the
    latest notice, Claude Code took it back, or the tail holds none."""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - TAIL_BYTES))
            lines = fh.read().split(b"\n")
    except OSError:
        return None
    for raw in reversed(lines):
        if b'"user"' not in raw:
            continue
        line = raw.decode(errors="replace")
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get("type") != "user":
            continue
        if e.get("usageLimitNote") or is_prompt(e):
            return entry_note(line)
    return None


def boot_id() -> str:
    """The kernel's id of this boot: process ids saved under another one name other processes."""
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def session_info(cd: str, pid: int) -> dict:
    """The live session record Claude Code keeps at <cd>/sessions/<pid>.json, or {} when absent or read half-written."""
    try:
        return read_json(Path(cd) / "sessions" / f"{pid}.json", {}) or {}
    except ValueError:
        return {}


def parent_is_shell(pid: int) -> bool:
    """Whether pid's parent is an interactive shell, so the pane survives the process exiting."""
    try:
        ppid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        return Path(f"/proc/{ppid}/comm").read_text().strip() in SHELLS
    except (OSError, ValueError, IndexError):
        return False


def rc_wanted(cd: str) -> bool:
    """Whether cd is configured to run Remote Control in every session (remoteControlAtStartup)."""
    return bool((read_json(Path(cd) / "settings.json", {}) or {}).get("remoteControlAtStartup"))


def plain(screen: str) -> str:
    """screen without SGR escape codes."""
    return SGR_RE.sub("", screen)


def prompt_empty(screen: str) -> bool:
    """Whether the input box on a captured Claude Code screen (its last ❯ line) holds no typed text; dim suggestions don't count."""
    prompts = [plain(DIM_RE.sub("", ln)).replace("\xa0", " ").strip() for ln in screen.splitlines() if plain(ln).strip().startswith("❯")]
    return bool(prompts) and prompts[-1] == "❯"


def box_text(screen: str) -> Optional[str]:
    """Text in the input box of a captured Claude Code screen: from its last ❯ line, when a ─ border runs right above
    it, down to the border below. None when the last ❯ line is not the box (a menu's cursor line)."""
    lines = plain(screen).replace("\xa0", " ").splitlines()
    starts = [i for i, ln in enumerate(lines) if ln.strip().startswith("❯")]
    if not starts or not starts[-1] or not lines[starts[-1] - 1].strip().startswith("─"):
        return None
    box = []
    for ln in lines[starts[-1]:]:
        if ln.strip().startswith("─"):
            break
        box.append(ln.strip())
    return "\n".join(box).removeprefix("❯").strip()


def rc_dialog_open(screen: str) -> bool:
    """Whether a captured screen ends in a Remote Control dialog waiting on Escape: "Esc to continue", or "esc to close"
    since Claude Code 2.1.345."""
    lines = [ln.strip() for ln in plain(screen).splitlines() if ln.strip()]
    return bool(lines) and lines[-1].endswith(RC_DIALOG[1]) and any(m in ln for ln in lines[-10:] for m in RC_DIALOG[0])


def rc_dialog_connected(screen: str) -> bool:
    """Whether a captured screen ends in the Remote Control dialog of a connected session ("This session is available")."""
    lines = [ln.strip() for ln in plain(screen).splitlines() if ln.strip()]
    return rc_dialog_open(screen) and any(RC_DIALOG[0][0] in ln for ln in lines[-10:])


def input_holds(screen: str, text: str) -> bool:
    """Whether the input box on a captured Claude Code screen (from its last ❯ line down) still holds the start of text."""
    lines = plain(screen).replace("\xa0", " ").splitlines()
    starts = [i for i, ln in enumerate(lines) if ln.strip().startswith("❯")]
    if not starts:
        return False
    box = " ".join(ln.strip() for ln in lines[starts[-1]:]).lstrip("❯ ")
    return text[1:30] in box


def is_idle(line: Optional[str]) -> bool:
    """True when a session's last turn entry is a finished assistant reply or Claude Code's own error."""
    try:
        e = json.loads(line) if line else None
    except ValueError:
        return False
    if not isinstance(e, dict) or e.get("type") != "assistant":
        return False
    msg = e.get("message") if isinstance(e.get("message"), dict) else {}
    return bool(e.get("isApiErrorMessage")) or msg.get("stop_reason") in IDLE_STOPS


def transcript_path(cd: str, sid: Optional[str]) -> Optional[str]:
    """The transcript of session sid under cd, or None."""
    found = glob.glob(os.path.join(cd, "projects", "*", f"{sid}.jsonl")) if sid else []
    return found[0] if found else None


def clean_title(title) -> Optional[str]:
    """title as a single line safe to type into a terminal: control characters and ESC removed, whitespace collapsed,
    at most TITLE_MAX characters; None when nothing is left or title is not a string."""
    if not isinstance(title, str):
        return None
    return " ".join(CONTROL_RE.sub(" ", title).split())[:TITLE_MAX].strip() or None


def session_title(cd: str, info: dict) -> Optional[str]:
    """The name a session shows: the one its user gave it, else the latest title Claude Code generated for it, else None.

    The name Claude Code derives from the directory (nameSource "derived", e.g. myproject-81) is never returned.
    """
    if info.get("nameSource") in NAMED and clean_title(info.get("name")):
        return clean_title(info["name"])
    path = transcript_path(cd, info.get("sessionId"))
    if not path:
        return None
    title = None
    with open(path, "rb") as fh:
        for raw in fh:
            if b'"ai-title"' in raw:
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("type") == "ai-title":
                    title = clean_title(e.get("aiTitle")) or title
    return title


def rc_command(cd: str, info: dict) -> str:
    """The /remote-control command for a session, carrying its title so the remote session keeps it."""
    title = session_title(cd, info)
    return f"{RC_TEXT} {title}" if title else RC_TEXT


def rc_missing(cd: str, info: dict) -> bool:
    """Whether an interactive session of cd should run Remote Control and has no bridge."""
    return rc_wanted(cd) and info.get("kind") == "interactive" and not info.get("bridgeSessionId")


def bridge_key(bridge_id: Optional[str]) -> Optional[str]:
    """The id part shared by a bridge's session_<id> (sessions/<pid>.json) and cse_<id> (transcript) names."""
    return bridge_id.split("_", 1)[-1] if bridge_id else None


def bridge_owner(cd: str, info: dict) -> Optional[str]:
    """The account uuid that registered the session's current Remote Control bridge, from the transcript's
    bridge-session entries; None when the session has no bridge or no entry names it."""
    key, path = bridge_key(info.get("bridgeSessionId")), transcript_path(cd, info.get("sessionId"))
    if not key or not path:
        return None
    owner = None
    with open(path, "rb") as fh:
        for raw in fh:
            if b'"bridge-session"' in raw:
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("type") == "bridge-session" and bridge_key(e.get("bridgeSessionId")) == key:
                    owner = e.get("ownerAccountUuid") or owner
    return owner


def menu_cursor(screen: str) -> Optional[str]:
    """The option under the cursor (the last ❯ line) of a menu on a captured screen, or None."""
    lines = [ln.strip() for ln in plain(screen).replace("\xa0", " ").splitlines() if ln.strip().startswith("❯")]
    return lines[-1][1:].strip() if lines else None


VIEW_SEPARATOR_RE = re.compile(r"^─+ (.+?) ─$")


def viewed_session(screen: str) -> Optional[str]:
    """The name of the session an agent view shows on a captured screen: the title on the separator line right above
    its input box (its last ❯ line), or None."""
    lines = [ln.strip() for ln in plain(screen).replace("\xa0", " ").splitlines()]
    starts = [i for i, ln in enumerate(lines) if ln.startswith("❯")]
    if not starts or starts[-1] == 0:
        return None
    m = VIEW_SEPARATOR_RE.match(lines[starts[-1] - 1])
    return m.group(1) if m else None


def pid_alive(pid) -> bool:
    """Whether a process with this pid exists."""
    return isinstance(pid, int) and Path(f"/proc/{pid}").exists()


def bg_jobs(cd: str, pids: set) -> list:
    """The daemon job states (<cd>/jobs/<jobId>/state.json) of the live background sessions of cd: those whose process
    is in pids or still exists (the daemon runs them under its own binary name, so pgrep -x claude misses them)."""
    jobs = []
    for f in glob.glob(os.path.join(cd, "sessions", "*.json")):
        info = read_json(Path(f), {}) or {}
        if info.get("kind") == "bg" and (info.get("pid") in pids or pid_alive(info.get("pid"))) and info.get("jobId"):
            state = read_json(Path(cd) / "jobs" / info["jobId"] / "state.json", None)
            if state:
                jobs.append({**state, "jobId": info["jobId"]})
    return jobs


def session_transcript(cd: str, pid: int) -> Optional[str]:
    """The transcript of the session a claude process is running, from <cd>/sessions/<pid>.json."""
    return transcript_path(cd, session_info(cd, pid).get("sessionId"))


class Rotator:
    """The watch loop and its per-config-dir state."""

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.offsets: dict = {}
        self.baselined: set = set()
        self.waiting: dict = {}
        self.woken: set = set()
        self.rc_sent: dict = {}
        self.rc_restarted: dict = {}
        self.auth_hits: dict = {}
        self.rc_dialogs: set = set()
        self.rc_typed: dict = {}
        self.old_bridge: dict = {}
        self.owners: dict = {}
        self.owner_checked: dict = {}
        self.rc_gone_since: dict = {}
        self.rc_connected: dict = {}
        self.rc_tries: dict = {}
        self.boxes: dict = {}
        self.stale_tried: set = set()
        self.hand_off: set = set()
        self.own_disconnects: set = set()
        self.noted: dict = {}
        self.unread: dict = {}
        self.saved = None
        self.load_pending()

    def pending(self) -> dict:
        """What the watcher still owes its sessions, as JSON: the sessions a usage-limit notice stopped and each
        session's bridge at the last switch."""
        return {
            "boot": boot_id(),
            "noted": {cd: dict(paths) for cd, paths in self.noted.items() if paths},
            "old_bridge": {str(pid): bridge for pid, bridge in self.old_bridge.items()},
        }

    def load_pending(self) -> None:
        """Take back what a previous watcher of this boot still owed, so a restart forgets no session."""
        held = read_json(self.ctx.root / PENDING_FILE, {}) or {}
        if held.get("boot") != boot_id():
            return
        self.noted = {cd: dict(paths) for cd, paths in held.get("noted", {}).items()}
        self.old_bridge = {int(pid): bridge for pid, bridge in held.get("old_bridge", {}).items()}
        self.saved = self.pending()
        if self.noted:
            self.ctx.log("pending_restored", noted=sum(map(len, self.noted.values())))

    def save_pending(self) -> None:
        """Write what is owed when it changed since the last write."""
        now = self.pending()
        if now != self.saved:
            atomic_write_json(self.ctx.root / PENDING_FILE, now)
            self.saved = now

    def type_line(self, p: Proc, text: str) -> bool:
        """Type text into p's empty input box and submit it; returns whether it was submitted.

        No Escape is sent first: it doesn't clear the box, the terminal can read it with the first letter as one Alt
        key, and it would interrupt a busy session. Enter is pressed only once the text shows in the box, since a
        session slow to draw it can drop an Enter that arrives before the text is in. Enter is pressed again, up to
        ENTER_TRIES times, while the text stays in the box (a session sometimes takes an Enter as a new line instead).
        If the text never shows, or never leaves, the box is emptied line by line (Ctrl+U, Backspace) so it is not
        left there as a draft for the user to send.
        """
        ctx = self.ctx
        if text.startswith(RC_TEXT):
            self.rc_typed[p.pane] = ctx.now()
        ctx.tmux_send(p, [text], literal=True)
        if self.wait_box(p, text, True):
            for _ in range(ENTER_TRIES):
                ctx.tmux_send(p, ["Enter"])
                if self.wait_box(p, text, False):
                    return True
        ctx.tmux_send(p, CLEAR_KEYS)
        ctx.log("type_failed", pane=p.pane, text=text[:40])
        return False

    def wait_box(self, p: Proc, text: str, holds: bool) -> bool:
        """Poll p's screen for up to TYPE_POLLS * POLL seconds until its input box holds text (holds) or no longer does."""
        for _ in range(TYPE_POLLS):
            self.ctx.sleep(POLL)
            if input_holds(self.ctx.tmux_capture(p), text) == holds:
                return True
        return False

    def box_free(self, p: Proc, screen: str, status: Optional[str]) -> bool:
        """Whether the input box on p's captured screen holds nothing its user typed.

        Orca hands back Claude Code's grey prompt suggestion as the box's text, with nothing to tell it from a draft.
        So an idle Orca session whose box text has not changed for DRAFT_SETTLE seconds gets one space: a suggestion
        gives way to it and the box reads empty, a draft stays. A Backspace takes the space out again. Text that
        changed less than DRAFT_SETTLE seconds ago gets no key (its user may be typing), and text found to be a draft
        is not tried again. A screen that can't be read after the space settles nothing: the box is looked at again.
        """
        ctx = self.ctx
        if prompt_empty(screen):
            self.boxes.pop(p.pane, None)
            return True
        text = box_text(screen)
        if not p.orca_cli or status != "idle" or not text:
            return False
        if self.boxes.get(p.pane, (None,))[0] != text:
            self.boxes[p.pane] = (text, ctx.now(), False)
            return False
        _, since, typed = self.boxes[p.pane]
        if typed or ctx.now() - since < DRAFT_SETTLE:
            return False
        ctx.tmux_send(p, [" "], literal=True)
        after = ""
        for _ in range(PROBE_POLLS):
            ctx.sleep(POLL)
            after = ctx.tmux_capture(p)
            if prompt_empty(after):
                break
        ctx.tmux_send(p, ["BSpace"])
        if prompt_empty(after):
            return True
        if box_text(after) == text:
            self.boxes[p.pane] = (text, since, True)
            ctx.log("draft_kept", pane=p.pane)
        else:
            del self.boxes[p.pane]
        return False

    def rc_ready(self, cd: str, pid: int, info: dict) -> bool:
        """Whether a session can be asked to write something for its remote viewer: Remote Control is off for cd, its
        bridge is up and is not the one it had when cd last switched (which dies a few seconds after the switch), or no
        bridge is coming: reconnect sent its last /remote-control for this switch RC_GRACE seconds ago."""
        if not rc_wanted(cd):
            return True
        if info.get("bridgeSessionId"):
            return info["bridgeSessionId"] != self.old_bridge.get(pid)
        spent = self.rc_tries.get(pid) == (load_state(self.ctx)["switched_at"].get(cd, 0), RC_TRIES_MAX)
        return spent and self.ctx.now() - self.rc_sent[pid] >= RC_GRACE

    def rc_due(self, key, switched: float) -> Optional[int]:
        """Sends of /remote-control made to key (a session's pid or a background job's id) since its config dir switched
        at `switched`, when one more is due; None when its RC_TRIES_MAX sends are spent or the wait since the last one
        (RC_RETRY, then double) is not over."""
        at, tries = self.rc_tries.get(key, (switched, 0))
        tries = tries if at == switched else 0
        last = self.rc_sent.get(key)
        if tries >= RC_TRIES_MAX or last and self.ctx.now() - last < RC_RETRY * 2 ** max(tries - 1, 0):
            return None
        return tries

    def rc_count(self, cd: str, key, pane: str, switched: float, tries: int) -> None:
        """Record one more /remote-control sent to key through pane, after `tries` earlier ones since cd switched at
        `switched`; the last one allowed is logged (rc_last_try)."""
        self.rc_sent[key] = self.ctx.now()
        self.rc_tries[key] = (switched, tries + 1)
        if tries + 1 == RC_TRIES_MAX:
            self.ctx.log("rc_last_try", config_dir=cd, pane=pane)

    def baseline(self, cd: str) -> None:
        """Skip everything already in the transcripts of cd."""
        for f in glob.glob(os.path.join(cd, "projects", "**", "*.jsonl"), recursive=True):
            try:
                self.offsets[f] = os.path.getsize(f)
            except OSError:
                pass
        self.baselined.add(cd)

    def scan_limits(self, cd: str) -> list:
        """Return limit Hits from lines appended since the last scan."""
        if cd not in self.baselined:
            self.baseline(cd)
            return []
        hits = []
        for f in glob.glob(os.path.join(cd, "projects", "**", "*.jsonl"), recursive=True):
            try:
                size = os.path.getsize(f)
            except OSError:
                continue
            off = self.offsets.get(f, 0)
            if size < off:
                off = 0
            if size == off:
                self.offsets[f] = off
                continue
            with open(f, "rb") as fh:
                fh.seek(off)
                chunk = fh.read(size - off)
            end = chunk.rfind(b"\n")
            if end < 0:
                continue
            self.offsets[f] = off + end + 1
            for raw in chunk[:end].split(b"\n"):
                if HAND_DISCONNECT in raw and b'"local_command"' in raw:
                    self.note_disconnect(f)
                    continue
                line = raw.decode(errors="replace")
                hit = entry_error(line)
                if hit is None and b'"usageLimitNote"' in raw:
                    hit = entry_note(line)
                    if hit:
                        self.noted.setdefault(cd, {})[os.path.normpath(f)] = 0
                if hit and hit.kind == "limit":
                    hits.append(hit)
                elif hit:
                    self.auth_hits.setdefault(cd, []).append(hit)
        return hits

    def note_disconnect(self, path: str) -> None:
        """Record a "Remote Control disconnected." command entry appended to the transcript at path: the session's
        user disconnected it by hand, unless disconnect_stale did."""
        if path in self.own_disconnects:
            self.own_disconnects.discard(path)
        else:
            self.hand_off.add(path)
            self.ctx.log("rc_disconnected_by_hand", transcript=path)

    def wake(self, cd: str) -> list:
        """Tell each tmux session of cd to continue (CONTINUE_TEXT) when its last turn is a usage-limit error that is
        resolved, or ended on a usage-limit notice this watcher saw and that is resolved, while cd is on a healthy
        account. Returns the panes told.

        A limit error is resolved when cd switched after it (on_limit's in-flight grace included) or when the limit it
        reports has reset; a refused login ('auth') only when cd switched after it. Each limit hit is told once. A session
        that should run Remote Control waits for its new bridge (reconnect brings it up), so the continue is the first
        thing the new remote session shows.
        """
        ctx, woken = self.ctx, []
        st = load_state(ctx)
        cur = current_email(cd)
        if not cur or is_limited(st, cur, ctx.now()) or is_dead(st, cur):
            return woken
        switched = st["switched_at"].get(cd, 0)
        noted, live = self.noted.setdefault(cd, {}), set()
        for p in ctx.list_procs():
            if os.path.normpath(p.config_dir) != os.path.normpath(cd) or not p.pane:
                continue
            path = session_transcript(cd, p.pid)
            key = os.path.normpath(path) if path else None
            live.add(key)
            if p.pane in woken:
                continue
            line = last_turn_entry(path) if path else None
            hit = entry_error(line) if line else None
            if hit is None and key in noted and is_idle(line):
                hit = closing_note(path)
                if hit is None:
                    del noted[key]
                else:
                    hit = hit._replace(resets=noted[key] or None)
            if not hit or (hit.uuid or path) in self.woken:
                continue
            grace = NOTE_GRACE if hit.note else INFLIGHT_GRACE
            if not (hit.ts is not None and hit.ts <= switched + grace or hit.resets and hit.resets <= ctx.now()):
                continue
            info = session_info(cd, p.pid)
            if not self.rc_ready(cd, p.pid, info) or not self.box_free(p, ctx.tmux_capture(p), info.get("status")):
                continue
            if not self.type_line(p, CONTINUE_TEXT):
                continue
            self.woken.add(hit.uuid or path)
            noted.pop(key, None)
            woken.append(p.pane)
        for key in [key for key in noted if key not in live]:
            del noted[key]
        if woken:
            ctx.log("woke", config_dir=cd, panes=",".join(woken))
        return woken

    def reconnect(self, cd: str) -> list:
        """Run /remote-control in each interactive tmux session of cd that has no Remote Control bridge and an empty input
        box, whether it is free or busy.

        A busy session connects at once without a dialog and keeps working; it gets no Escape before or after the
        command, since Escape would interrupt its turn. A session waiting on a permission prompt is left alone.
        Nothing is sent in the first RC_SETTLE seconds after cd switched:
        the old bridge is still switching off then, and /remote-control only opens a "Remote Control isn't connected" dialog.

        Claude Code leaves bridgeSessionId out of sessions/<pid>.json while it brings a bridge up or reattaches it (at
        startup, on its own reconnects), so a session is typed into only once its bridge has been missing for RC_GRACE
        seconds in a row. A session whose /remote-control answered with the dialog of a connected session is not typed
        into again until its bridge shows up in the registry or cd switches. A session whose user disconnected Remote Control by hand
        is left alone until it has a bridge again. A session whose bridge still does not show up is sent the command
        at most RC_TRIES_MAX times per switch of cd, each send waiting twice as long as the one before (RC_RETRY, then
        double); after the last one (`rc_last_try`) it is left alone until cd switches again.
        """
        ctx, sent, escape = self.ctx, [], set()
        if not rc_wanted(cd):
            return sent
        switched = load_state(ctx)["switched_at"].get(cd, 0)
        settling = ctx.now() - switched < RC_SETTLE
        for p in ctx.list_procs():
            if os.path.normpath(p.config_dir) != os.path.normpath(cd) or not p.pane or p.pane in sent:
                continue
            info = session_info(cd, p.pid)
            status = info.get("status")
            if info.get("kind") != "interactive":
                continue
            if info.get("bridgeSessionId"):
                self.rc_gone_since.pop(p.pid, None)
                self.rc_tries.pop(p.pid, None)
                self.rc_connected.pop(p.pid, None)
                if self.hand_off:
                    self.hand_off.discard(transcript_path(cd, info.get("sessionId")))
                continue
            gone = self.rc_gone_since.setdefault(p.pid, ctx.now())
            if settling or status not in RC_ANYTIME or ctx.now() - gone < RC_GRACE or self.rc_connected.get(p.pid) == switched:
                continue
            if self.hand_off and transcript_path(cd, info.get("sessionId")) in self.hand_off:
                continue
            last, tries = self.rc_sent.get(p.pid), self.rc_due(p.pid, switched)
            if tries is None:
                continue
            screen = ctx.tmux_capture(p)
            if not self.box_free(p, screen, status):
                continue
            if last and status in PROMPT_FREE and ctx.now() - self.rc_restarted.get(p.pane, 0) >= RESTART_COOLDOWN and parent_is_shell(p.pid) \
                    and any(m in plain(screen) for m in RC_BROKEN):
                self.restart(cd, p, info)
                continue
            if status in PROMPT_FREE:
                escape.add(p.pane)
            self.type_line(p, rc_command(cd, info))
            self.rc_count(cd, p.pid, p.pane, switched, tries)
            sent.append(p.pane)
        if sent:
            ctx.sleep(5)
            for p in ctx.list_procs():
                if p.pane not in sent:
                    continue
                screen = ctx.tmux_capture(p)
                if not rc_dialog_open(screen):
                    continue
                connected = rc_dialog_connected(screen)
                if connected:
                    self.rc_connected[p.pid] = switched
                ctx.log("rc_already_on", config_dir=cd, pane=p.pane, dialog="connected" if connected else "not-connected")
                if p.pane in escape:
                    ctx.tmux_send(p, ["Escape"])
            ctx.log("rc_reconnected", config_dir=cd, panes=",".join(sent))
        return sent

    def reconnect_bg(self, cd: str) -> list:
        """Run /remote-control for each background session of cd whose bridge is missing or belongs to another account
        than the one cd is on, typing it into the agent view (`claude agents`) that has the session open.

        A background session has no pane of its own; the daemon keeps its bridge in its job state. The command
        registers a new bridge under the current account at once, busy or not, so no Escape is sent. A session not
        open in any agent view can't be reached. A session gets at most RC_TRIES_MAX sends per switch of cd, as in
        reconnect. Returns the panes typed into.
        """
        ctx, sent = self.ctx, []
        account = (live_account(cd) or {}).get("accountUuid")
        switched = load_state(ctx)["switched_at"].get(cd, 0)
        if not rc_wanted(cd) or not account or ctx.now() - switched < RC_SETTLE:
            return sent
        procs = [p for p in ctx.list_procs() if os.path.normpath(p.config_dir) == os.path.normpath(cd)]
        jobs = bg_jobs(cd, {p.pid for p in procs})
        due = {j["name"]: j for j in jobs
               if j.get("name") and (not j.get("bridgeSessionId") or j.get("bridgeOwnerAccountUuid") != account)}
        for j in jobs:
            if due.get(j.get("name")) is not j:
                self.rc_tries.pop(j["jobId"], None)
        for p in procs:
            if not due or not p.pane or p.pane in sent or session_info(cd, p.pid):
                continue
            screen = ctx.tmux_capture(p)
            job = due.get(viewed_session(screen))
            if not job or not prompt_empty(screen):
                continue
            tries = self.rc_due(job["jobId"], switched)
            if tries is None:
                continue
            title = clean_title(job["name"])
            self.type_line(p, f"{RC_TEXT} {title}" if title else RC_TEXT)
            self.rc_count(cd, job["jobId"], p.pane, switched, tries)
            sent.append(p.pane)
            del due[job["name"]]
        if sent:
            ctx.log("rc_reconnected_bg", config_dir=cd, panes=",".join(sent))
        return sent

    def stale_bridge(self, cd: str, pid: int, info: dict) -> bool:
        """Whether the session's Remote Control bridge was registered by another account than the one cd is on now.

        Older Claude Code versions keep their bridge across an account switch, so the session stays listed under the
        old account. The owner of a bridge never changes, so a known owner is read once per bridge. An owner no
        transcript entry names is read again every OWNER_RECHECK seconds; until then a bridge the session already had
        when this daemon switched cd counts as stale, since it was registered before the switch, for one disconnect try.
        """
        key = bridge_key(info.get("bridgeSessionId"))
        account = (live_account(cd) or {}).get("accountUuid")
        if not key or not account:
            return False
        if key not in self.owners and self.ctx.now() - self.owner_checked.get(key, -OWNER_RECHECK) >= OWNER_RECHECK:
            self.owner_checked[key] = self.ctx.now()
            owner = bridge_owner(cd, info)
            if owner:
                self.owners[key] = owner
        if key in self.owners:
            return self.owners[key] != account
        return info["bridgeSessionId"] == self.old_bridge.get(pid) and (pid, key) not in self.stale_tried

    def disconnect_stale(self, cd: str) -> list:
        """Disconnect the Remote Control bridge of each free session of cd whose bridge belongs to another account, so
        reconnect registers it again under the current one.

        /remote-control on a connected session opens a menu with the cursor on Continue; the cursor is moved up to
        "Disconnect this session" and that is chosen. When the menu does not show that option it is closed with
        Escape. Returns the panes disconnected.
        """
        ctx, done = self.ctx, []
        if not rc_wanted(cd) or ctx.now() - load_state(ctx)["switched_at"].get(cd, 0) < RC_SETTLE:
            return done
        for p in ctx.list_procs():
            if os.path.normpath(p.config_dir) != os.path.normpath(cd) or not p.pane or p.pane in done:
                continue
            info = session_info(cd, p.pid)
            if info.get("kind") != "interactive" or info.get("status") not in PROMPT_FREE or not self.stale_bridge(cd, p.pid, info):
                continue
            last = self.rc_sent.get(p.pid)
            if last and ctx.now() - last < RC_RETRY or not self.box_free(p, ctx.tmux_capture(p), info.get("status")):
                continue
            self.rc_sent[p.pid] = ctx.now()
            self.stale_tried.add((p.pid, bridge_key(info["bridgeSessionId"])))
            self.type_line(p, RC_TEXT)
            for _ in range(MENU_STEPS):
                ctx.sleep(POLL)
                screen = ctx.tmux_capture(p)
                if RC_DISCONNECT not in plain(screen):
                    continue
                if menu_cursor(screen) == RC_DISCONNECT:
                    self.own_disconnects.add(transcript_path(cd, info.get("sessionId")))
                    ctx.tmux_send(p, ["Enter"])
                    done.append(p.pane)
                    break
                ctx.tmux_send(p, ["Up"])
            else:
                ctx.tmux_send(p, ["Escape"])
                ctx.log("rc_disconnect_failed", config_dir=cd, pane=p.pane)
        if done:
            ctx.log("rc_stale_disconnected", config_dir=cd, panes=",".join(done))
        return done

    def dismiss_rc_dialogs(self, cd: str) -> list:
        """Close a Remote Control dialog that is still open on the next tick: the one of a connected session, or the
        "Remote Control isn't connected" one /remote-control opens while the old bridge is still switching off.

        Either leaves the session waiting on it; Escape is its own "continue". The dialog of a connected session marks it
        so reconnect does not type into it again. Only panes the watcher typed /remote-control into in the last
        RC_DIALOG_WATCH seconds, or that showed a dialog on the last tick, are read: reading a pane starts a process
        (an Orca CLI) and nothing else opens these dialogs. Returns the panes closed.
        """
        ctx, closed, seen, kinds = self.ctx, [], set(), []
        if not rc_wanted(cd):
            return closed
        now = ctx.now()
        self.rc_typed = {pane: at for pane, at in self.rc_typed.items() if now - at < RC_DIALOG_WATCH}
        for p in ctx.list_procs():
            if os.path.normpath(p.config_dir) != os.path.normpath(cd) or not p.pane or p.pane in seen:
                continue
            if p.pane not in self.rc_typed and p.pane not in self.rc_dialogs:
                continue
            if session_info(cd, p.pid).get("kind") != "interactive":
                continue
            screen = ctx.tmux_capture(p)
            if not rc_dialog_open(screen):
                continue
            connected = rc_dialog_connected(screen)
            if connected:
                self.rc_connected[p.pid] = load_state(ctx)["switched_at"].get(cd, 0)
            seen.add(p.pane)
            if p.pane in self.rc_dialogs:
                ctx.tmux_send(p, ["Escape"])
                closed.append(p.pane)
                kinds.append("connected" if connected else "not-connected")
        self.rc_dialogs = seen - set(closed)
        if closed:
            ctx.log("rc_dialog_closed", config_dir=cd, panes=",".join(closed), dialogs=",".join(kinds))
        return closed

    def restart(self, cd: str, p: Proc, info: dict) -> None:
        """Exit an idle session whose /remote-control did not come up and resume it in the same pane, so it reloads its login."""
        ctx = self.ctx
        self.rc_restarted[p.pane] = ctx.now()
        self.type_line(p, "/exit")
        for _ in range(EXIT_WAIT):
            if not Path(f"/proc/{p.pid}").exists():
                break
            ctx.sleep(1)
        else:
            ctx.log("rc_restart_failed", config_dir=cd, pane=p.pane, reason="session did not exit")
            return
        env = "env -u CLAUDE_CONFIG_DIR" if Path(cd) == Path(DEFAULT_CONFIG_DIR) else f"env CLAUDE_CONFIG_DIR={shlex.quote(cd)}"
        cmd = f"{env} claude --resume {shlex.quote(info['sessionId'])}"
        ctx.tmux_send(p, [cmd], literal=True)
        ctx.tmux_send(p, ["Enter"])
        ctx.log("rc_restarted", config_dir=cd, pane=p.pane, session=info["sessionId"])

    def rotate(self, cd: str) -> bool:
        """Switch cd to the next available account and wake its sessions."""
        ctx = self.ctx
        with ctx.lock():
            cur = current_email(cd)
            nxt = next_available(ctx, cur)
            if nxt is None:
                st = load_state(ctx)
                until = [v for k, v in st["limited"].items() if v > ctx.now()]
                key = (cur, min(until) if until else None)
                if self.waiting.get(cd) != key:
                    self.waiting[cd] = key
                    reset = dt.datetime.fromtimestamp(min(until)).isoformat(" ", "seconds") if until else "unknown"
                    ctx.log("all_limited", config_dir=cd, earliest_reset=reset)
                return False
            self.waiting.pop(cd, None)
            switch(ctx, cd, nxt, reason="limit")
        for p in ctx.list_procs():
            if os.path.normpath(p.config_dir) != os.path.normpath(cd) or not p.pane:
                continue
            info = session_info(cd, p.pid)
            self.old_bridge[p.pid] = info.get("bridgeSessionId")
            self.rc_connected.pop(p.pid, None)
            self.rc_tries.pop(p.pid, None)
        self.baseline(cd)
        self.wake(cd)
        return True

    def on_limit(self, cd: str, hits: list) -> None:
        ctx = self.ctx
        switched = load_state(ctx)["switched_at"].get(cd, 0)
        fresh = [h for h in hits if h.ts is None or h.ts > switched + (NOTE_GRACE if h.note else INFLIGHT_GRACE)]
        if not fresh:
            ctx.log("limit_inflight_ignored", config_dir=cd, count=len(hits))
            return
        cur = current_email(cd)
        held = load_state(ctx)["limited"].get(cur, 0) if cur else 0
        until = next((h.resets for h in fresh if h.resets), None) or (held if held > ctx.now() else None)
        if until is None and cur:
            until = reading_reset(ctx, cur)
        if until is None:
            try:
                until = ctx.usage_reset(live_oauth(cd)["accessToken"])
            except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as x:
                self.unread[cd] = fresh
                ctx.log("usage_unreadable", email=cur, config_dir=cd, error=x)
                return
        with ctx.lock():
            if cur:
                st = load_state(ctx)
                st["limited"][cur] = until
                save_state(ctx, st)
        for key, held in self.noted.get(cd, {}).items():
            self.noted[cd][key] = held or until
        ctx.log("limit_hit", email=cur, config_dir=cd, until=dt.datetime.fromtimestamp(until).isoformat(" ", "seconds"))
        self.rotate(cd)

    def reconcile(self, cd: str) -> None:
        """Route changed live tokens to the vault slot of the account that really owns them, and keep cd on its account.

        Ownership is resolved through the OAuth profile endpoint, never guessed: a refresh of the current account is
        stored in its own slot; a stray write from a session still holding another account is stored in that account's
        slot and the current account's tokens are put back. Nothing is written when the owner cannot be resolved.
        """
        ctx = self.ctx
        with ctx.lock():
            st = load_state(ctx)
            g = st["guards"].get(cd)
            if g and ctx.now() > g["until"]:
                del st["guards"][cd]
                save_state(ctx, st)
                g = None
            expected = g["target"] if g else current_email(cd)
            slot = load_slot(ctx, expected) if expected else None
            if not slot:
                return
            if g and current_email(cd) != expected:
                write_live_account(ctx, cd, slot["oauthAccount"])
                ctx.log("guard_account_restored", config_dir=cd, target=expected)
            live = live_oauth(cd)
            if not usable_oauth(live) or live == slot["claudeAiOauth"]:
                return
            owner = ctx.token_email(live["accessToken"])
            if owner is None:
                ctx.log("owner_unresolved", config_dir=cd, expected=expected)
                return
            owner_slot = load_slot(ctx, owner)
            if owner_slot is None:
                ctx.log("owner_not_enrolled", config_dir=cd, owner=owner, expected=expected)
                return
            owner_slot["claudeAiOauth"] = live
            save_slot(ctx, owner_slot)
            st = load_state(ctx)
            if st["dead"].pop(owner, None):
                save_state(ctx, st)
            if owner == expected:
                ctx.log("vault_refreshed", email=owner, config_dir=cd)
                return
            write_live_oauth(cd, slot["claudeAiOauth"])
            ctx.log("guard_restored", config_dir=cd, stray_stored_for=owner, target=expected)

    def drop_dead_live(self, cd: str) -> bool:
        """Mark the live account dead and rotate off it when its login is unusable or a session reported an auth failure;
        rotate off it too when it is already marked failed (the accounts page reader saw it refused)."""
        ctx = self.ctx
        with ctx.lock():
            cur = current_email(cd)
            auth = self.auth_hits.pop(cd, [])
            switched = load_state(ctx)["switched_at"].get(cd, 0)
            fresh = [h for h in auth if h.ts is None or h.ts > switched + INFLIGHT_GRACE]
            failed = bool(cur) and is_dead(load_state(ctx), cur)
            if not cur or (usable_oauth(live_oauth(cd)) and not fresh and not failed):
                return False
            if cd in load_state(ctx)["guards"] and usable_oauth(live_oauth(cd)):
                return False
            if not failed:
                _mark_dead(ctx, cur, fresh[0].text[:160] if fresh else "live login has no usable tokens")
        return self.rotate(cd)

    def recover(self, cd: str) -> None:
        """Move a config dir off a limited account once another one is available."""
        ctx = self.ctx
        cur = current_email(cd)
        if cur and is_limited(load_state(ctx), cur, ctx.now()) and next_available(ctx, cur):
            self.rotate(cd)

    def tick(self) -> None:
        cfg = load_config(self.ctx)
        for cd in cfg["config_dirs"]:
            if not Path(cd).is_dir():
                continue
            self.reconcile(cd)
            hits = self.scan_limits(cd) + self.unread.pop(cd, [])
            if self.drop_dead_live(cd):
                continue
            if hits:
                self.on_limit(cd, hits)
            else:
                self.recover(cd)
            self.wake(cd)
            self.dismiss_rc_dialogs(cd)
            self.disconnect_stale(cd)
            self.reconnect(cd)
            self.reconnect_bg(cd)
        self.save_pending()
        renew_due(self.ctx)

    def run(self, interval: float) -> None:
        self.ctx.log("watch_start", interval=interval)
        while True:
            self.tick()
            guarded = bool(load_state(self.ctx)["guards"])
            self.ctx.sleep(min(interval, GUARD_STEP) if guarded else interval)


def fmt_ts(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).isoformat(" ", "seconds")


def status(ctx: Ctx) -> None:
    """Print current account per config dir and the state of every vault account. Never prints tokens."""
    cfg, st, now = load_config(ctx), load_state(ctx), ctx.now()
    print("config dirs:", file=ctx.out)
    for cd in cfg["config_dirs"]:
        acc = live_account(cd) or {}
        oauth = live_oauth(cd) or {}
        print(f"  {cd}: {acc.get('emailAddress', '(none)')} {oauth.get('subscriptionType') or ''}".rstrip(), file=ctx.out)
    print("accounts:", file=ctx.out)
    slots = {s["email"]: s for s in list_slots(ctx)}
    for email in list(dict.fromkeys(cfg["order"] + list(slots))):
        s = slots.get(email)
        dead = st["dead"].get(email)
        lim = (f"FAILED since {fmt_ts(dead['since'])}, tried again {fmt_ts(last_try(st, email) + RENEW_EVERY)}: "
               f"{dead['reason']}") if dead else f"limited until {fmt_ts(st['limited'][email])}" if is_limited(st, email, now) else "available"
        exp = (s or {}).get("claudeAiOauth", {}).get("expiresAt")
        exp_s = f"token expires {fmt_ts(exp / 1000)}" if exp else "token expiry unknown"
        print(f"  {email}: {lim}; {exp_s}" + ("" if s else "; NOT ENROLLED"), file=ctx.out)


def probe_token(ctx: Ctx, email: str) -> Optional[dict]:
    """The claudeAiOauth the accounts page reads email with: the live one on a watched config dir holding it, else the
    vault slot's."""
    for cd in load_config(ctx)["config_dirs"]:
        if Path(cd).is_dir() and current_email(cd) == email:
            return live_oauth(cd)
    return (load_slot(ctx, email) or {}).get("claudeAiOauth")


def refusal_text(code: int, body: bytes) -> str:
    """'HTTP <code>', then the error_code and message of an Anthropic error body when it carries them."""
    try:
        doc = json.loads(body)
    except ValueError:
        doc = None
    err = doc.get("error") if isinstance(doc, dict) else None
    err = err if isinstance(err, dict) else {}
    code_s = (err.get("details") or {}).get("error_code") if isinstance(err.get("details"), dict) else None
    head = " ".join(x for x in (f"HTTP {code}", code_s) if x)
    return (f"{head}: {err['message']}" if isinstance(err.get("message"), str) else head)[:240]


def retry_after(e: urllib.error.HTTPError) -> Optional[int]:
    """The seconds a refusal's Retry-After header asks for, or None when it gives none."""
    v = e.headers.get("Retry-After") if e.headers else None
    return int(v) if v and v.strip().isdigit() else None


def seat_of(profile) -> Optional[str]:
    org = profile.get("organization") if isinstance(profile, dict) else None
    return org.get("seat_tier") if isinstance(org, dict) else None


def limits_of(usage) -> Optional[list]:
    """The limits of a usage reading, resets_at as epoch seconds (None while the window has not started); None when
    the reading has no limits list."""
    limits = usage.get("limits") if isinstance(usage, dict) else None
    if not isinstance(limits, list):
        return None
    return [{"kind": x.get("kind"), "group": x.get("group"), "percent": x.get("percent"), "severity": x.get("severity"),
             "resets_at": dt.datetime.fromisoformat(x["resets_at"]).timestamp() if x.get("resets_at") else None,
             "is_active": x.get("is_active")} for x in limits if isinstance(x, dict)]


def load_readings(ctx: Ctx) -> dict:
    """The accounts page reader's last readings, {email: reading}, as it persisted them."""
    return read_json(ctx.root / READINGS_FILE, {})


def reading_reset(ctx: Ctx, email: str) -> Optional[float]:
    """The latest resets_at, still ahead, among the limits at >= 100 % in email's last reading; None when there is none."""
    now = ctx.now()
    return max((x["resets_at"] for x in (load_readings(ctx).get(email) or {}).get("limits") or []
                if (x.get("percent") or 0) >= 100 and x.get("resets_at") and x["resets_at"] > now), default=None)


def statusline_cache(cd: str) -> Optional[dict]:
    """The usage cache the statusline keeps in cd ({"fetched", "five", "week", "fable"}); None when it is missing,
    empty (its last read failed) or names no fetch time."""
    try:
        text = (Path(cd) / STATUSLINE_CACHE).read_text()
    except FileNotFoundError:
        return None
    doc = json.loads(text) if text.strip() else None
    return doc if isinstance(doc, dict) and doc.get("fetched") else None


def cache_limits(doc: dict, prev: Optional[list]) -> list:
    """The limits a statusline cache gives (five as session, week as weekly_all, fable as weekly_scoped), keeping the
    group of the same kind in prev."""
    out = []
    for key, kind in CACHE_KINDS:
        w = doc.get(key)
        if isinstance(w, dict):
            base = next((x for x in prev or [] if x["kind"] == kind), {"kind": kind, "group": None})
            out.append({"kind": kind, "group": base["group"], "percent": w.get("pct"), "severity": None,
                        "resets_at": w.get("reset"), "is_active": None})
    return out


def next_read(limits: Optional[list], now: float) -> float:
    """When an idle account is read next: just after its first reset still ahead, at most IDLE_EVERY from now."""
    return min([now + IDLE_EVERY] + [x["resets_at"] + RESET_GRACE for x in limits or []
                                     if x.get("resets_at") and x["resets_at"] > now])


BLANK_READING = {"seat": None, "limits": None, "read_at": None, "error": None, "error_at": None, "profile_at": None,
                 "asked_at": None, "next": 0, "retry": None, "backoff": None, "live": None}


class Prober:
    """Reads each enrolled account's seat (profile) and usage for the accounts page, only when a value can have
    changed, and feeds refusals into the rotation. It owns its Ctx: Ctx.lock is not safe to share across threads.

    The live account of a config dir takes the statusline's fresh usage cache and is read by us at most every
    LIVE_EVERY when there is none; an idle account is read when it stops being live, just after each of its resets,
    and otherwise every IDLE_EVERY; the profile on first sight, every PROFILE_EVERY and right after a 401/403. A 429 or
    a network error keeps the last reading and waits Retry-After, else BACKOFF_MIN doubling up to BACKOFF_MAX. At most
    one request goes out every STAGGER seconds.

    readings[email] (persisted in READINGS_FILE) holds the last values read (seat, limits, read_at), the last error and
    when it happened, when the profile and usage were last asked for (profile_at, asked_at), the next scheduled usage
    read (next), the earliest next request after a failure (retry), and the config dir it is live on (live).
    """

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.readings: dict = {e: {**BLANK_READING, **r} for e, r in load_readings(ctx).items()}
        self.guard = threading.Lock()
        self.asked = float("-inf")

    def snapshot(self) -> dict:
        with self.guard:
            return copy.deepcopy(self.readings)

    def reading(self, email: str) -> dict:
        return self.readings.get(email) or BLANK_READING

    def note(self, email: str, **kv) -> None:
        with self.guard:
            self.readings.setdefault(email, dict(BLANK_READING)).update(kv)
            ensure_private_dir(self.ctx.root)
            atomic_write_json(self.ctx.root / READINGS_FILE, self.readings)

    def round(self) -> None:
        """Take fresh statusline caches, then send the due requests in order, none within STAGGER of the last one."""
        ctx = self.ctx
        with ctx.lock():
            cfg, st = load_config(ctx), load_state(ctx)
            on: dict = {}
            for cd in cfg["config_dirs"]:
                email = current_email(cd) if Path(cd).is_dir() else None
                if email:
                    on.setdefault(email, cd)
            emails = list(dict.fromkeys(cfg["order"] + [s["email"] for s in list_slots(ctx)]))
        for email in emails:
            endpoint = self.due(email, on.get(email), st)
            if endpoint is None:
                continue
            if ctx.now() < self.asked + STAGGER:
                return
            self.read(email, endpoint)

    def run(self) -> None:
        while True:
            self.round()
            self.ctx.sleep(PROBE_STEP)

    def due(self, email: str, cd: Optional[str], st: dict) -> Optional[str]:
        """The endpoint ("profile" or "usage") email is due a request on, or None. cd is the config dir it is live on."""
        now, r = self.ctx.now(), self.reading(email)
        if r["live"] and not cd:
            self.note(email, live=None, next=now)
        elif cd and r["live"] != cd:
            self.note(email, live=cd)
        r = self.reading(email)
        switched = st["switched_at"].get(cd, 0) if cd else 0
        cached = bool(cd) and self.take_cache(email, cd, switched, now)
        if r["retry"] and now < r["retry"]:
            return None
        if r["profile_at"] is None or now >= r["profile_at"] + PROFILE_EVERY:
            return "profile"
        if cd:
            usage = not cached and now >= max(r["asked_at"] or 0, switched) + LIVE_EVERY
        else:
            usage = now >= r["next"]
        if usage and (st["dead"].get(email) or {}).get("by") == "probe" and r["profile_at"] < r["next"]:
            return "profile"
        return "usage" if usage else None

    def take_cache(self, email: str, cd: str, switched: float, now: float) -> bool:
        """Take cd's statusline cache as email's usage when it was fetched after the switch and within LIVE_EVERY."""
        doc = statusline_cache(cd)
        if doc is None or doc["fetched"] <= switched or now - doc["fetched"] > LIVE_EVERY:
            return False
        r = self.reading(email)
        if (r["read_at"] or 0) < doc["fetched"]:
            self.note(email, limits=cache_limits(doc, r["limits"]), read_at=doc["fetched"], error=None, error_at=None)
        return True

    def same_token(self, email: str, token: str) -> bool:
        return (probe_token(self.ctx, email) or {}).get("accessToken") == token

    def read(self, email: str, endpoint: str) -> None:
        """Ask one endpoint about one account. Never refreshes a token: an expired one is not sent. A 401/403 marks the
        account failed; a 429 or network error keeps the last values and backs off."""
        ctx = self.ctx
        with ctx.lock():
            oauth = probe_token(ctx, email) or {}
        now, token, exp = ctx.now(), oauth.get("accessToken"), oauth.get("expiresAt")
        if not token or (exp is not None and exp <= now * 1000):
            self.note(email, error="token expired" if token else "no token", error_at=now, retry=now + LIVE_EVERY)
            return
        self.asked = now
        asked = {"asked_at": now} if endpoint == "usage" else {}
        try:
            if endpoint == "profile":
                seat = seat_of(ctx.read_profile(token))
            else:
                limits = limits_of(ctx.read_usage(token))
        except urllib.error.HTTPError as e:
            self.refused(email, endpoint, token, e, now)
            return
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.back_off(email, f"{type(e).__name__} {e}"[:240], None, now, asked)
            return
        if endpoint == "profile":
            self.note(email, seat=seat, profile_at=now, error=None, error_at=None, retry=None, backoff=None)
            return
        self.note(email, limits=limits, read_at=now, next=next_read(limits, now), error=None, error_at=None, retry=None,
                  backoff=None, **asked)
        self.recover(email, token)

    def refused(self, email: str, endpoint: str, token: str, e: urllib.error.HTTPError, now: float) -> None:
        text = refusal_text(e.code, e.read())
        asked = {"asked_at": now} if endpoint == "usage" else {}
        if e.code not in REFUSED_STATUSES:
            self.back_off(email, text, retry_after(e), now, asked)
            if endpoint == "usage":
                self.recover(email, token)
            return
        later = {"next": now + IDLE_EVERY} if endpoint == "usage" else {"retry": now + IDLE_EVERY}
        self.note(email, error=text, error_at=now, profile_at=None, backoff=None, **asked, **later)
        with self.ctx.lock():
            if not is_dead(load_state(self.ctx), email) and self.same_token(email, token):
                _mark_dead(self.ctx, email, text, by="probe")

    def back_off(self, email: str, text: str, wait: Optional[int], now: float, asked: dict) -> None:
        backoff = self.reading(email)["backoff"]
        if not wait:
            backoff = BACKOFF_MIN if backoff is None else min(backoff * 2, BACKOFF_MAX)
            wait = backoff
        self.note(email, error=text, error_at=now, retry=now + wait, backoff=backoff, **asked)
        self.ctx.log("account_unreadable", email=email, reason=text, retry=fmt_ts(now + wait))

    def recover(self, email: str, token: str) -> None:
        """Put back an account this reader failed once its seat, read since the failure, is assigned and usage did not
        refuse it."""
        r = self.reading(email)
        if r["profile_at"] is None or r["seat"] == "unassigned":
            return
        with self.ctx.lock():
            st = load_state(self.ctx)
            if (st["dead"].get(email) or {}).get("by") == "probe" and self.same_token(email, token):
                st["dead"].pop(email)
                save_state(self.ctx, st)
                self.ctx.log("account_recovered", email=email)


def cached_title(cd: str, info: dict, cache: dict) -> Optional[str]:
    """session_title, read again only when the session's name or its transcript's size changed."""
    path = transcript_path(cd, info.get("sessionId"))
    key = (info.get("nameSource"), info.get("name"), path, os.path.getsize(path) if path else None)
    hit = cache.get((cd, info.get("sessionId")))
    if hit is None or hit[0] != key:
        hit = cache[(cd, info.get("sessionId"))] = (key, session_title(cd, info))
    return hit[1]


def accounts_view(ctx: Ctx, readings: dict, titles: Optional[dict] = None) -> dict:
    """What the accounts page shows, built from named fields only (never a token): every enrolled account with its
    state, seat, limits, token expiry, when it was last read and why the last try failed (read_note, never shown on a
    failed account, whose reason is its failure), and every watched config dir with its account and sessions.
    Times are epoch seconds. Takes no lock."""
    cfg, st, now = load_config(ctx), load_state(ctx), ctx.now()
    titles = {} if titles is None else titles
    dirs = [cd for cd in cfg["config_dirs"] if Path(cd).is_dir()]
    on = {cd: current_email(cd) for cd in dirs}
    slots = {s["email"]: s for s in list_slots(ctx)}
    accounts = []
    for email in dict.fromkeys(cfg["order"] + list(slots)):
        r, dead, active = readings.get(email, {}), st["dead"].get(email), [cd for cd in dirs if on[cd] == email]
        limited = is_limited(st, email, now)
        oauth = live_oauth(active[0]) if active else (slots.get(email) or {}).get("claudeAiOauth")
        exp = (oauth or {}).get("expiresAt")
        accounts.append({
            "email": email, "enrolled": email in slots, "active_on": active,
            "state": "failed" if dead else "active" if active else "limited" if limited else "available",
            "limited_until": st["limited"][email] if limited else None,
            "failed": {"since": dead["since"], "reason": dead["reason"],
                       "retry": max(r.get("next") or 0, r.get("retry") or 0) if dead.get("by") == "probe"
                       else last_try(st, email) + RENEW_EVERY} if dead else None,
            "seat": r.get("seat"), "limits": r.get("limits"), "token_expires": exp / 1000 if exp else None,
            "read_at": r.get("read_at"), "read_note": None if dead else r.get("error")})
    procs = ctx.list_procs()
    view_dirs = []
    for cd in dirs:
        sessions = []
        for p in procs:
            if os.path.normpath(p.config_dir) == os.path.normpath(cd):
                info = session_info(cd, p.pid)
                sessions.append({"pid": p.pid, "pane": p.pane, "title": cached_title(cd, info, titles), "status": info.get("status")})
        view_dirs.append({"dir": cd, "email": on[cd], "sessions": sessions})
    return {"now": now, "accounts": accounts, "dirs": view_dirs}


ACCOUNTS_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<title>Claude accounts</title><link rel="icon" href="data:,">
<style>
:root{--bg:#1e1e2e;--card:#181825;--fg:#cdd6f4;--mute:#7f849c;--line:#313244;--track:#313244;
--green:#a6e3a1;--yellow:#f9e2af;--red:#f38ba8;--peach:#fab387;--blue:#89b4fa;--mauve:#cba6f7;--teal:#94e2d5;
--mono:ui-monospace,SFMono-Regular,Menlo,monospace}
*{box-sizing:border-box}
html{background:var(--bg)}
body{margin:0;background:var(--bg);color:var(--fg);font:13px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,Ubuntu,sans-serif;-webkit-font-smoothing:antialiased}
.page{box-sizing:content-box;max-width:1240px;margin:0 auto;padding:28px 32px 48px}
.m{font-family:var(--mono);font-variant-numeric:tabular-nums}
.lbl{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--mute);font-weight:400}
header{margin-bottom:24px}
.top{display:flex;justify-content:space-between;align-items:baseline;gap:16px}
h1{margin:0;font-size:20px;font-weight:700;line-height:1.3;color:var(--mauve)}
#updated{font-size:11px;color:var(--mute);white-space:nowrap}
#updated.err{color:var(--red);white-space:normal;text-align:right}
#summary{margin:4px 0 0;color:var(--mute)}
#summary .who{color:var(--green);font-weight:700}
#summary .m{color:var(--peach)}
.thead,.row{display:grid;grid-template-columns:220px repeat(3,150px) minmax(0,1fr) 100px;column-gap:20px}
.thead{padding:0 16px 8px}
.row{padding:14px 16px;margin-bottom:8px;background:var(--card);border:1px solid var(--line);border-left:4px solid var(--line);border-radius:8px}
.row.s-active{border-left-color:var(--green);background:linear-gradient(90deg,rgba(166,227,161,.08),var(--card) 40%)}
.row.s-available{border-left-color:var(--blue)}
.row.s-limited{border-left-color:var(--peach)}
.row.s-failed{border-left-color:var(--red);background:linear-gradient(90deg,rgba(243,139,168,.08),var(--card) 40%)}
.r{text-align:right}
.acc{min-width:0}
.name{font-size:15px;font-weight:700;line-height:1.3;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--blue)}
.name span{font-weight:400;color:var(--mute)}
.state{margin-top:3px;font-size:11px;text-transform:uppercase;letter-spacing:.06em;font-weight:700;color:var(--blue)}
.state::before{content:"○ "}
.state.active{color:var(--green)}
.state.active::before{content:"● "}
.state.limited{color:var(--peach)}
.state.failed{color:var(--red)}
.state.failed::before{content:"✕ "}
.seat{font-size:11px;color:var(--mauve)}
.seat.none{color:var(--red)}
.use .lbl{display:none}
.pct{font-size:16px;font-weight:700;line-height:1.3}
.pct.ok{color:var(--green)}.pct.warm{color:var(--yellow)}.pct.hot{color:var(--red)}
.pct.nil{color:var(--mute);font-weight:400}
.bar{height:10px;margin:5px 0 4px;background:var(--track);border-radius:2px;
-webkit-mask:repeating-linear-gradient(90deg,#000 0 calc(10% - 2px),transparent calc(10% - 2px) 10%);mask:repeating-linear-gradient(90deg,#000 0 calc(10% - 2px),transparent calc(10% - 2px) 10%)}
.bar i{display:block;height:100%;width:0;background:var(--green);transition:width .3s}
.bar i.warm{background:var(--yellow)}.bar i.hot{background:var(--red)}
.rs{font-size:11px;color:var(--mute)}
.rs .cd{display:block;color:var(--teal)}
.tl{min-width:0}
.days{position:relative;height:15px;font-size:11px;color:var(--mute);line-height:15px}
.days span{position:absolute;top:0;transform:translateX(-50%)}
.track{position:relative;height:14px;border-bottom:2px solid var(--line)}
.track.serving{border-bottom-color:var(--green)}
.track.dead{border-bottom:2px dashed var(--red)}
.dt{position:absolute;bottom:-6px;width:1px;height:4px;background:var(--mute)}
.tk{position:absolute;bottom:0;width:2px;height:7px;background:var(--blue)}
.tk.w{width:3px;height:13px;background:var(--mauve)}
.band{position:absolute;left:0;bottom:0;height:7px;background:var(--peach);border-radius:2px}
.free{position:absolute;bottom:0;font-size:11px;line-height:1;color:var(--peach);font-weight:700;white-space:nowrap}
.anno{position:relative;margin-top:7px;font-size:11px;line-height:1.35;color:var(--red)}
.anno:empty{display:none}
.anno .free{position:static;display:block;text-align:right}
.read{font-size:11px;color:var(--mute);padding-top:2px}
.read.stale{color:var(--yellow)}
@media (max-width:720px){
.page{padding:20px 16px 40px}
.thead{display:none}
.row{grid-template-columns:repeat(3,minmax(0,1fr));column-gap:14px;row-gap:14px;grid-template-areas:"acc acc read" "s w ws" "tl tl tl"}
.acc{grid-area:acc}.u-session{grid-area:s}.u-weekly_all{grid-area:w}.u-weekly_scoped{grid-area:ws}.tl{grid-area:tl}.read{grid-area:read}
.use .lbl{display:block;margin-bottom:2px}
}
</style></head><body><div class="page">
<header>
<div class="top"><h1>Claude accounts</h1><span id="updated" class="m"></span></div>
<p id="summary"></p>
</header>
<div class="thead lbl"><span>Account</span><span>5 h</span><span>Weekly</span><span>Weekly scoped</span><span>Next 7 days</span><span class="r">Read</span></div>
<div id="rows"></div>
</div>
<script>
const ORDER = {active: 0, available: 1, limited: 2, failed: 3};
const KINDS = [["session", "5 h"], ["weekly_all", "Weekly"], ["weekly_scoped", "Weekly scoped"]];
const WD = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const SPAN = 7 * 86400;
const rows = new Map();
let offset = 0;
const now = () => Date.now() / 1000 + offset;
const $ = id => document.getElementById(id);
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
const p2 = n => String(n).padStart(2, "0");
const hm = d => p2(d.getHours()) + ":" + p2(d.getMinutes());
const dayTime = t => { const d = new Date(t * 1000); return WD[d.getDay()] + " " + hm(d); };
const clock = t => new Date(t * 1000).toDateString() === new Date(now() * 1000).toDateString() ? hm(new Date(t * 1000)) : dayTime(t);
function left(s) {
  s = Math.max(0, Math.floor(s));
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  if (d) return d + "d " + h + "h";
  if (h) return h + "h " + p2(m) + "m";
  return m + "m " + p2(s % 60) + "s";
}
function age(s) {
  s = Math.max(0, Math.round(s));
  return s < 90 ? s + " s" : s < 5400 ? Math.round(s / 60) + " min" : s < 172800 ? Math.round(s / 3600) + " h" : Math.round(s / 86400) + " d";
}
function split(email) { const i = email.indexOf("@"); return i < 0 ? [email, ""] : [email.slice(0, i), email.slice(i)]; }
function shortDir(d) { const p = d.split("/"); return p[1] === "home" && p.length > 2 ? "~/" + p.slice(3).join("/") : d; }
function plainReason(a) {
  const r = String(a.failed.reason || "").toLowerCase();
  if (r.includes("refresh token expired") || r.includes("invalid_grant")) return "refresh token expired: needs a new login";
  if (a.seat === "unassigned" || r.includes("oauth_not_allowed")) return "no Claude Code seat";
  if (r.includes("429")) return "rate limited by Anthropic";
  if (r.includes("401") || r.includes("403")) return "login refused: needs a new login";
  return a.failed.reason || "unknown failure";
}
const limit = (a, kind) => (a.limits || []).find(l => l.kind === kind);
function weeklyUsed(a) {
  const ps = ["weekly_all", "weekly_scoped"].map(k => limit(a, k)).filter(l => l && l.percent != null).map(l => Number(l.percent));
  return ps.length ? Math.max(...ps) : 101;
}
function sortKey(a) {
  if (a.state === "available") return weeklyUsed(a);
  if (a.state === "limited") return a.limited_until ?? Infinity;
  if (a.state === "failed") return a.failed && a.failed.retry != null ? a.failed.retry : Infinity;
  return 0;
}
function byRank(x, y) {
  return (ORDER[x.state] ?? 9) - (ORDER[y.state] ?? 9) || sortKey(x) - sortKey(y) || (x.email < y.email ? -1 : 1);
}

function row(email) {
  let c = rows.get(email);
  if (c) return c;
  c = {root: el("div", "row"), acc: el("div", "acc"), name: el("div", "name"), state: el("div", "state"), seat: el("div", "seat"),
       tl: el("div", "tl"), days: el("div", "days"), track: el("div", "track"), anno: el("div", "anno"), read: el("div", "read m r"), use: {}};
  c.acc.append(c.name, c.state, c.seat);
  c.root.append(c.acc);
  for (const [kind, label] of KINDS) {
    const u = {box: el("div", "use u-" + kind), pct: el("div", "pct m"), bar: el("div", "bar"), fill: el("i"), rs: el("div", "rs m")};
    u.bar.append(u.fill);
    u.box.append(el("div", "lbl", label), u.pct, u.bar, u.rs);
    c.root.append(u.box); c.use[kind] = u;
  }
  c.tl.append(c.days, c.track, c.anno);
  c.root.append(c.tl, c.read);
  rows.set(email, c);
  return c;
}
function fillAccount(c, a) {
  const [n, d] = split(a.email);
  c.name.replaceChildren(n, el("span", null, d)); c.name.title = a.email;
  c.state.className = "state " + a.state;
  if (a.state === "limited") {
    c.state.replaceChildren("limited until ");
    c.state.append(a.limited_until != null ? el("span", "m", dayTime(a.limited_until)) : "unknown");
  } else c.state.textContent = {active: "serving", available: "available", failed: "failed"}[a.state] || a.state;
  c.seat.className = "seat" + (a.seat === "unassigned" ? " none" : "");
  c.seat.textContent = a.seat == null ? "seat unknown" : a.seat === "unassigned" ? "no seat" : a.seat.split("_").join(" ");
}
function fillUse(u, l) {
  const p = l && l.percent != null ? Math.max(0, Number(l.percent)) : null;
  u.bar.hidden = p == null;
  const heat = p == null ? "nil" : p >= 80 ? "hot" : p >= 50 ? "warm" : "ok";
  u.pct.className = "pct m " + heat;
  u.pct.textContent = p == null ? "—" : Math.round(p) + "%";
  u.fill.className = heat;
  u.fill.style.width = Math.min(100, p || 0) + "%";
  u.rs.replaceChildren();
  if (p == null) return;
  if (l.resets_at != null) {
    const cd = el("span", "cd"); cd.dataset.until = l.resets_at;
    u.rs.append("resets " + dayTime(l.resets_at), cd);
  } else u.rs.textContent = p ? "reset unknown" : "not started";
}
function fillTimeline(c, a) {
  const t0 = now(), x = t => Math.max(0, Math.min(100, (t - t0) / SPAN * 100));
  c.days.replaceChildren(); c.track.replaceChildren(); c.anno.replaceChildren();
  c.track.className = "track" + (a.state === "active" ? " serving" : "") + (a.state === "failed" ? " dead" : "");
  const d = new Date(t0 * 1000); d.setHours(24, 0, 0, 0);
  while (d.getTime() / 1000 < t0 + SPAN) {
    const p = x(d.getTime() / 1000) + "%", lab = el("span", null, "SMTWTFS"[d.getDay()]), tick = el("i", "dt");
    lab.style.left = p; tick.style.left = p;
    c.days.append(lab); c.track.append(tick);
    d.setDate(d.getDate() + 1); d.setHours(0, 0, 0, 0);
  }
  const seen = new Set();
  for (const l of a.limits || []) {
    if (l.resets_at == null || l.resets_at <= t0 || l.resets_at >= t0 + SPAN) continue;
    const weekly = l.kind !== "session", key = (weekly ? "w" : "s") + Math.round(l.resets_at / 60);
    if (seen.has(key)) continue;
    seen.add(key);
    const tk = el("i", weekly ? "tk w" : "tk");
    tk.style.left = x(l.resets_at) + "%"; tk.title = (weekly ? "weekly" : "5 h") + " resets " + dayTime(l.resets_at);
    c.track.append(tk);
  }
  if (a.state === "limited") {
    const end = a.limited_until != null ? x(a.limited_until) : 100, band = el("i", "band");
    band.style.width = end + "%";
    c.track.append(band);
    const free = el("span", "free m", a.limited_until != null ? "free " + dayTime(a.limited_until) : "free time unknown");
    if (end <= 70) { free.style.left = "calc(" + end + "% + 6px)"; c.track.append(free); }
    else { free.style.paddingRight = (100 - end) + "%"; c.anno.append(free); }
  }
  if (a.state === "failed" && a.failed) {
    const why = el("span", null, plainReason(a)); why.title = a.failed.reason;
    c.anno.append(why, el("span", "rs m", a.failed.retry != null ? " · retry " + clock(a.failed.retry) : " · not retried on its own"));
  }
}
function fillRead(c, a) {
  c.read.className = "read m r"; c.read.title = a.read_note || "";
  delete c.read.dataset.since;
  if (a.read_at != null) c.read.dataset.since = a.read_at;
  else c.read.textContent = "not read yet";
}
function summary(v, sorted) {
  const sum = $("summary"), active = sorted.filter(a => a.state === "active");
  sum.replaceChildren();
  if (active.length) {
    const dirs = v.dirs.filter(d => active.some(a => a.email === d.email));
    sum.append("serving ");
    active.forEach((a, i) => { if (i) sum.append(", "); sum.append(el("span", "who", split(a.email)[0] + "@")); });
    if (dirs.length) sum.append(" on " + dirs.map(d => shortDir(d.dir)).join(", "));
  } else sum.append("no account is serving");
  sum.append(" · " + sorted.filter(a => a.state === "active" || a.state === "available").length + " of " + sorted.length + " can serve");
  let soon = null;
  for (const a of sorted) {
    const t = a.state === "limited" ? a.limited_until : a.state === "failed" && a.failed ? a.failed.retry : null;
    if (t != null && t > v.now && (!soon || t < soon.t)) soon = {t, a, word: a.state === "limited" ? " free " : " retry "};
  }
  if (soon) sum.append(" · " + split(soon.a.email)[0] + "@" + soon.word, el("span", "m", dayTime(soon.t)));
}
function render(v) {
  offset = v.now - Date.now() / 1000;
  const sorted = [...v.accounts].sort(byRank), box = $("rows"), seen = new Set();
  for (const a of sorted) {
    const c = row(a.email); seen.add(a.email);
    c.root.className = "row s-" + a.state;
    box.append(c.root);
    fillAccount(c, a);
    for (const [kind] of KINDS) fillUse(c.use[kind], limit(a, kind));
    fillTimeline(c, a);
    fillRead(c, a);
  }
  for (const [email, c] of rows) if (!seen.has(email)) { c.root.remove(); rows.delete(email); }
  summary(v, sorted);
  const up = $("updated"), d = new Date(v.now * 1000);
  up.className = "m"; up.textContent = "updated " + hm(d) + ":" + p2(d.getSeconds());
  tick();
}
function tick() {
  const t = now();
  for (const e of document.querySelectorAll("[data-until]")) {
    const s = Number(e.dataset.until) - t;
    e.textContent = s > 0 ? left(s) : "now";
  }
  for (const e of document.querySelectorAll("[data-since]")) {
    const s = t - Number(e.dataset.since);
    e.textContent = "read " + age(s) + " ago";
    e.classList.toggle("stale", s > 1800);
  }
}
async function load() {
  try {
    const r = await fetch("/api/accounts", {cache: "no-store"});
    if (!r.ok) throw new Error("HTTP " + r.status);
    render(await r.json());
  } catch (e) {
    const up = $("updated"); up.className = "m err";
    up.textContent = "the watcher did not answer: " + e.message;
  }
}
load(); setInterval(load, 5000); setInterval(tick, 1000);
</script></body></html>
"""


def serve_accounts(ctx: Ctx, prober: Prober, port: int) -> http.server.ThreadingHTTPServer:
    """An HTTP server on 127.0.0.1:port (not started) serving the accounts page at / and its data at /api/accounts.
    ctx is only read: request threads never take its lock."""
    titles: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/":
                body, kind = ACCOUNTS_PAGE.encode(), "text/html; charset=utf-8"
            elif self.path == "/api/accounts":
                body, kind = json.dumps(accounts_view(ctx, prober.snapshot(), titles)).encode(), "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    return http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)


def exit_on_thread_error(args) -> None:
    """A background thread that dies takes the watcher down with it, so systemd restarts the whole of it."""
    sys.__excepthook__(args.exc_type, args.exc_value, args.exc_traceback)
    os._exit(1)


def default_dir() -> str:
    return os.path.normpath(os.environ.get("CLAUDE_CONFIG_DIR") or DEFAULT_CONFIG_DIR)


def name_process(name: str) -> None:
    """Set this process's comm to `name`, which earlyoom's --prefer/--avoid patterns match instead of python3."""
    if ctypes.CDLL(None, use_errno=True).prctl(15, name.encode(), 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), f"prctl(PR_SET_NAME, {name!r}) failed")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="claude-rotate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("login")
    p.add_argument("--email", default=None)
    p = sub.add_parser("enroll")
    p.add_argument("--config-dir", default=None)
    sub.add_parser("status")
    sub.add_parser("check")
    p = sub.add_parser("use")
    p.add_argument("email")
    p.add_argument("--config-dir", default=None)
    p = sub.add_parser("watch")
    p.add_argument("--interval", type=float, default=15)
    p.add_argument("--port", type=int, default=PAGE_PORT)
    a = ap.parse_args(argv)
    ctx = Ctx()
    if a.cmd == "login":
        login(ctx, a.email)
    elif a.cmd == "enroll":
        enroll(ctx, os.path.normpath(a.config_dir or default_dir()))
    elif a.cmd == "status":
        status(ctx)
    elif a.cmd == "check":
        sys.exit(check(ctx))
    elif a.cmd == "use":
        switch(ctx, os.path.normpath(a.config_dir or default_dir()), a.email)
    elif a.cmd == "watch":
        name_process("claude-rotate")
        threading.excepthook = exit_on_thread_error
        prober = Prober(Ctx(root=ctx.root))
        server = serve_accounts(Ctx(root=ctx.root), prober, a.port)
        threading.Thread(target=prober.run, name="prober", daemon=True).start()
        threading.Thread(target=server.serve_forever, name="accounts-page", daemon=True).start()
        rotator = Rotator(ctx)
        ctx.log("accounts_page", url=f"http://127.0.0.1:{server.server_address[1]}")
        rotator.run(a.interval)


if __name__ == "__main__":
    main()
