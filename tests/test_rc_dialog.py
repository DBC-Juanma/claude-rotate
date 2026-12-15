import importlib.util
import io
import json
from pathlib import Path

_spec = importlib.util.spec_from_file_location("claude_rotate", Path(__file__).resolve().parents[1] / "claude_rotate.py")
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)

NOW = 1_800_000_000.0
PANE = "%1"
RULE = "─" * 40
CONNECTED_DIALOG = """ ▐▛███▛█   Claude Code v2.1.347
▝▜██████▀  Fable 5.2 with high effort · Claude Team
 ▝▝   ▝▝   ~/projects/claude-rotate · /rc
▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
  Remote Control
  This session is available in the Claude mobile app and at https://claude.ai/code/session_019pZHbMSY54ZzDmNZk4he5i.
    Disconnect this session
    Show QR code   Scan with your phone to open this session
  ❯ Continue
  ↑/↓ to navigate · enter to select · esc to close"""


def box(typed):
    return f"● done\n{RULE}\n{('❯ ' + typed).rstrip()}\n{RULE}\n  ● RC ~/project"


class ConnectedPane:
    """Fake terminal of a session whose bridge is up while its registry entry does not show it: /remote-control opens
    the dialog of a connected session, which stays until Escape."""

    def __init__(self):
        self.typed = ""
        self.dialog = False
        self.commands = []
        self.escapes = 0

    def send(self, p, keys, literal=False):
        if literal:
            self.typed += keys[0]
        elif keys == ["Enter"] and self.typed:
            self.commands.append(self.typed)
            self.typed, self.dialog = "", True
        elif keys == ["Escape"]:
            self.escapes += 1
            self.dialog = False

    def capture(self, p):
        return CONNECTED_DIALOG if self.dialog else box(self.typed)


class DeafPane:
    """Fake terminal of a session that takes /remote-control and never gets a bridge."""

    def __init__(self):
        self.typed = ""
        self.commands = []

    def send(self, p, keys, literal=False):
        if literal:
            self.typed += keys[0]
        elif keys == ["Enter"] and self.typed:
            self.commands.append(self.typed)
            self.typed = ""

    def capture(self, p):
        return box(self.typed)


def rotator(tmp_path, pane, clock):
    root, cd = tmp_path / "rc", tmp_path / "cd"
    (cd / "sessions").mkdir(parents=True)
    (cd / "settings.json").write_text(json.dumps({"remoteControlAtStartup": True}))
    info = {"pid": 1, "sessionId": "s1", "kind": "interactive", "status": "idle", "name": "Demo", "nameSource": "auto"}
    (cd / "sessions" / "1.json").write_text(json.dumps(info))
    procs = [cr.Proc(1, str(cd), PANE, None)]
    ctx = cr.Ctx(root=root, now=lambda: clock[0], sleep=lambda s: None, list_procs=lambda: procs, tmux_send=pane.send,
                 tmux_capture=pane.capture, out=io.StringIO(), token_email=lambda tok: None,
                 claude_login=lambda d, e: None, usage_reset=lambda tok: NOW + 3600, refresh_oauth=lambda o, ms: o)
    return cr.Rotator(ctx), str(cd)


def looks(r, cd, clock, times):
    for _ in range(times):
        clock[0] += 3600
        r.reconnect(cd)


def test_dialog_of_a_connected_session_in_claude_code_2_1_347_is_recognised():
    assert cr.rc_dialog_open(CONNECTED_DIALOG) is True
    assert cr.rc_dialog_connected(CONNECTED_DIALOG) is True
    assert cr.rc_dialog_open(box("")) is False


def test_session_that_answers_with_the_connected_dialog_gets_it_closed_and_is_not_typed_into_again(tmp_path):
    pane, clock = ConnectedPane(), [NOW]
    r, cd = rotator(tmp_path, pane, clock)
    r.reconnect(cd)

    looks(r, cd, clock, 6)

    assert pane.commands == ["/remote-control Demo"]
    assert pane.escapes == 1
    assert pane.dialog is False
    assert f"rc_already_on config_dir={cd} pane={PANE} dialog=connected" in r.ctx.out.getvalue()


def test_session_found_connected_is_asked_again_once_after_the_next_switch(tmp_path):
    pane, clock = ConnectedPane(), [NOW]
    r, cd = rotator(tmp_path, pane, clock)
    r.reconnect(cd)
    looks(r, cd, clock, 3)
    st = cr.load_state(r.ctx)
    st["switched_at"][cd] = clock[0]
    cr.save_state(r.ctx, st)

    looks(r, cd, clock, 6)

    assert pane.commands == ["/remote-control Demo"] * 2
    assert pane.escapes == 2


def test_session_whose_bridge_never_shows_gets_three_sends_per_switch_and_no_more(tmp_path):
    pane, clock = DeafPane(), [NOW]
    r, cd = rotator(tmp_path, pane, clock)
    r.reconnect(cd)

    looks(r, cd, clock, 10)

    assert pane.commands == ["/remote-control Demo"] * 3
    assert r.ctx.out.getvalue().count(f"rc_last_try config_dir={cd} pane={PANE}") == 1

    st = cr.load_state(r.ctx)
    st["switched_at"][cd] = clock[0]
    cr.save_state(r.ctx, st)
    looks(r, cd, clock, 10)

    assert pane.commands == ["/remote-control Demo"] * 6


def test_claude_started_under_the_claude_of_a_pane_is_not_a_session_of_that_pane():
    outer = cr.Proc(266894, "/cd", "orca:a", None, "orca")
    nested = cr.Proc(1042479, "/cd", "orca:a", None, "orca")
    other = cr.Proc(277837, "/cd", "orca:b", None, "orca")
    from_another_pane = cr.Proc(500, "/cd", "orca:c", None, "orca")
    parents = {266894: [900, 2235, 1], 1042479: [1042470, 266894, 900, 2235, 1], 277837: [901, 2235, 1], 500: [277837, 901, 2235, 1]}

    procs = cr.outer_panes([outer, nested, other, from_another_pane], parents.get)

    assert procs == [outer, nested._replace(pane=None), other, from_another_pane]
