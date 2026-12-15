import importlib.util
import io
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("claude_rotate", Path(__file__).resolve().parents[1] / "claude_rotate.py")
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)

NOW = 1_800_000_000.0
PANE = "orca:t1"
RULE = "─" * 40


class OrcaPane:
    """Fake Orca terminal of an idle Claude Code session: the box shows the typed text, else the grey suggestion, and
    Orca hands back either one as the same text with trailing spaces cut."""

    def __init__(self, suggestion="", typed=""):
        self.suggestion = suggestion
        self.typed = typed
        self.sent = []
        self.submitted = []
        self.blind = False

    def send(self, p, keys, literal=False):
        self.sent.append(keys)
        if literal:
            self.typed += keys[0]
        elif keys == ["BSpace"]:
            self.typed = self.typed[:-1]
        elif keys == ["Enter"]:
            if self.typed.strip():
                self.submitted.append(self.typed)
            self.typed = ""
        else:
            self.typed = ""

    def capture(self, p):
        if self.blind and self.typed.endswith(" "):
            return ""
        return f"● done\n{RULE}\n{('❯ ' + (self.typed or self.suggestion)).rstrip()}\n{RULE}\n  ○ rc ~/project"


def rotator(tmp_path, pane, clock):
    root, cd = tmp_path / "rc", tmp_path / "cd"
    (cd / "sessions").mkdir(parents=True)
    (cd / "settings.json").write_text(json.dumps({"remoteControlAtStartup": True}))
    info = {"pid": 1, "sessionId": "s1", "kind": "interactive", "status": "idle", "name": "Demo", "nameSource": "auto"}
    (cd / "sessions" / "1.json").write_text(json.dumps(info))
    procs = [cr.Proc(1, str(cd), PANE, None, "orca")]
    ctx = cr.Ctx(root=root, now=lambda: clock[0], sleep=lambda s: None, list_procs=lambda: procs, tmux_send=pane.send,
                 tmux_capture=pane.capture, out=io.StringIO(), token_email=lambda tok: None,
                 claude_login=lambda d, e: None, usage_reset=lambda tok: NOW + 3600, refresh_oauth=lambda o, ms: o)
    return cr.Rotator(ctx), str(cd)


def looks(r, cd, clock, times):
    for _ in range(times):
        clock[0] += cr.RC_GRACE + 1
        r.reconnect(cd)


def test_orca_session_showing_a_prompt_suggestion_is_reconnected(tmp_path):
    pane, clock = OrcaPane(suggestion="sí, retírala de los dos"), [NOW]
    r, cd = rotator(tmp_path, pane, clock)
    r.reconnect(cd)

    looks(r, cd, clock, 2)

    assert pane.submitted == ["/remote-control Demo"]
    assert pane.typed == ""


def test_orca_session_holding_a_typed_draft_keeps_it_and_is_probed_once(tmp_path):
    pane, clock = OrcaPane(suggestion="sí, retírala de los dos", typed="como preparamos la demo"), [NOW]
    r, cd = rotator(tmp_path, pane, clock)
    r.reconnect(cd)

    looks(r, cd, clock, 5)

    assert pane.submitted == []
    assert pane.typed == "como preparamos la demo"
    assert pane.sent == [[" "], ["BSpace"]]


def test_orca_draft_that_changes_between_looks_gets_no_key(tmp_path):
    pane, clock = OrcaPane(typed="como"), [NOW]
    r, cd = rotator(tmp_path, pane, clock)
    r.reconnect(cd)

    for word in (" preparamos", " la", " demo"):
        looks(r, cd, clock, 1)
        pane.typed += word

    assert pane.sent == []
    assert pane.typed == "como preparamos la demo"


def test_orca_screen_unreadable_after_the_space_settles_nothing_and_the_next_look_reconnects(tmp_path):
    pane, clock = OrcaPane(suggestion="sí, retírala de los dos"), [NOW]
    pane.blind = True
    r, cd = rotator(tmp_path, pane, clock)
    r.reconnect(cd)

    looks(r, cd, clock, 2)

    assert pane.submitted == []
    assert pane.sent == [[" "], ["BSpace"]]
    assert "draft_kept" not in r.ctx.out.getvalue()

    pane.blind = False
    looks(r, cd, clock, 2)

    assert pane.submitted == ["/remote-control Demo"]


def test_orca_box_text_gets_no_key_until_it_has_stood_for_the_settle_time(tmp_path):
    pane, clock = OrcaPane(suggestion="sí, retírala de los dos"), [NOW]
    r, _ = rotator(tmp_path, pane, clock)
    p = r.ctx.list_procs()[0]

    assert r.box_free(p, pane.capture(p), "idle") is False
    clock[0] += cr.DRAFT_SETTLE - 1
    assert r.box_free(p, pane.capture(p), "idle") is False
    assert pane.sent == []

    clock[0] += 1
    assert r.box_free(p, pane.capture(p), "idle") is True
    assert pane.sent == [[" "], ["BSpace"]]


@pytest.mark.parametrize("status", ["busy", "shell", "waiting"])
def test_orca_session_that_is_not_idle_gets_no_probe(tmp_path, status):
    pane, clock = OrcaPane(typed="queued words"), [NOW]
    r, cd = rotator(tmp_path, pane, clock)
    info = json.loads((Path(cd) / "sessions" / "1.json").read_text())
    (Path(cd) / "sessions" / "1.json").write_text(json.dumps({**info, "status": status}))
    r.reconnect(cd)

    looks(r, cd, clock, 4)

    assert pane.sent == []
