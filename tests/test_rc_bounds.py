import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path

_spec = importlib.util.spec_from_file_location("claude_rotate", Path(__file__).resolve().parents[1] / "claude_rotate.py")
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)

NOW = 1_800_000_000.0
RULE = "─" * 40
LIMIT_ERROR = {"type": "assistant", "isApiErrorMessage": True, "apiError": cr.LIMIT_ERROR, "uuid": "u1",
               "timestamp": dt.datetime.fromtimestamp(NOW - 30, dt.timezone.utc).isoformat(),
               "quotaLimits": {"resetsAt": NOW + 3600},
               "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "usage limit reached"}]}}
NOT_CONNECTED_DIALOG = f"""● done
▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
  Remote Control
  Remote Control isn't connected.
  ❯ Continue
  ↑/↓ to navigate · enter to select · esc to close"""
OLD_CONNECTED_DIALOG = """● done
  This session is available in the Claude mobile app and at https://claude.ai/code/session_x.
  Esc to continue"""


class DeafPane:
    """Fake terminal that takes every submitted line and never gets a bridge; above is the line over its input box."""

    def __init__(self, above=RULE):
        self.above = above
        self.typed = ""
        self.commands = []

    def send(self, p, keys, literal=False):
        if literal:
            self.typed += keys[0]
        elif keys == ["Enter"] and self.typed:
            self.commands.append(self.typed)
            self.typed = ""

    def capture(self, p):
        return f"● done\n{self.above}\n{('❯ ' + self.typed).rstrip()}\n{RULE}\n  ○ rc ~/project"


def oauth(tag):
    return {"accessToken": f"acc-{tag}", "refreshToken": f"ref-{tag}", "expiresAt": int((NOW + 3600) * 1000)}


def account(tag):
    return {"emailAddress": f"{tag}@x.com", "accountUuid": f"uuid-{tag}", "organizationUuid": "org-1"}


def world(tmp_path, pane, clock, procs):
    root, cd = tmp_path / "rc", tmp_path / "cd"
    (cd / "projects" / "p").mkdir(parents=True)
    (cd / "sessions").mkdir()
    (cd / "settings.json").write_text(json.dumps({"remoteControlAtStartup": True}))
    (cd / ".credentials.json").write_text(json.dumps({"claudeAiOauth": oauth("a")}))
    (cd / ".claude.json").write_text(json.dumps({"oauthAccount": account("a")}))
    ctx = cr.Ctx(root=root, now=lambda: clock[0], sleep=lambda s: None, list_procs=lambda: [p._replace(config_dir=str(cd)) for p in procs],
                 tmux_send=pane.send, tmux_capture=pane.capture, out=io.StringIO(), token_email=lambda tok: None,
                 claude_login=lambda d, e: None, usage_reset=lambda tok: NOW + 3600, refresh_oauth=lambda o, ms: o)
    for tag in ("a", "b"):
        cr.save_slot(ctx, {"email": f"{tag}@x.com", "claudeAiOauth": oauth(tag), "oauthAccount": account(tag)})
    cr.save_config(ctx, {"config_dirs": [str(cd)], "order": ["a@x.com", "b@x.com"]})
    return cr.Rotator(ctx), cd


def switch_now(r, cd, clock):
    st = cr.load_state(r.ctx)
    st["switched_at"][str(cd)] = clock[0]
    cr.save_state(r.ctx, st)


def test_limit_stopped_session_is_told_to_continue_once_its_three_remote_control_sends_are_spent(tmp_path):
    pane, clock = DeafPane(), [NOW]
    r, cd = world(tmp_path, pane, clock, [cr.Proc(1, "", "%1", None)])
    info = {"pid": 1, "sessionId": "s1", "kind": "interactive", "status": "idle", "name": "Demo", "nameSource": "auto"}
    (cd / "sessions" / "1.json").write_text(json.dumps(info))
    (cd / "projects" / "p" / "s1.jsonl").write_text(json.dumps(LIMIT_ERROR) + "\n")
    switch_now(r, cd, clock)
    r.reconnect(str(cd))

    for _ in range(2):
        clock[0] += 3600
        r.reconnect(str(cd))
        r.wake(str(cd))

    assert pane.commands == ["/remote-control Demo"] * 2

    for _ in range(3):
        clock[0] += 3600
        r.reconnect(str(cd))
        r.wake(str(cd))

    assert pane.commands == ["/remote-control Demo"] * 3 + [cr.CONTINUE_TEXT]


def test_background_session_whose_bridge_never_shows_gets_three_sends_per_switch(tmp_path):
    pane, clock = DeafPane(above="────────── Night build ─"), [NOW]
    r, cd = world(tmp_path, pane, clock, [cr.Proc(5, "", "%9", None)])
    (cd / "sessions" / "77.json").write_text(json.dumps({"pid": os.getpid(), "kind": "bg", "jobId": "j1"}))
    (cd / "jobs" / "j1").mkdir(parents=True)
    (cd / "jobs" / "j1" / "state.json").write_text(json.dumps({"name": "Night build", "bridgeSessionId": None}))

    for _ in range(10):
        clock[0] += 3600
        r.reconnect_bg(str(cd))

    assert pane.commands == ["/remote-control Night build"] * 3
    assert r.ctx.out.getvalue().count("rc_last_try") == 1

    switch_now(r, cd, clock)
    for _ in range(10):
        clock[0] += 3600
        r.reconnect_bg(str(cd))

    assert pane.commands == ["/remote-control Night build"] * 6


def test_remote_control_dialogs_are_told_apart_and_a_busy_screen_quoting_them_is_not_one():
    assert cr.rc_dialog_open(NOT_CONNECTED_DIALOG) is True
    assert cr.rc_dialog_connected(NOT_CONNECTED_DIALOG) is False
    assert cr.rc_dialog_open(OLD_CONNECTED_DIALOG) is True
    assert cr.rc_dialog_connected(OLD_CONNECTED_DIALOG) is True
    busy = "● The log says: Remote Control isn't connected\n❯\n  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt"
    assert cr.rc_dialog_open(busy) is False
