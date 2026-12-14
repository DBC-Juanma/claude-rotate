import datetime as dt
import importlib.util
import io
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("claude_rotate", Path(__file__).resolve().parents[1] / "claude_rotate.py")
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)

NOW = 1_800_000_000.0


class Panes:
    """Fake terminals: a literal send fills the input box, Enter submits it, any other keys clear it."""

    def __init__(self):
        self.box = {}
        self.submitted = []
        self.stuck = set()

    def send(self, p, keys, literal=False):
        if literal:
            self.box[p.pane] = keys[0]
        elif keys == ["Enter"] and p.pane in self.stuck:
            return
        elif keys == ["Enter"] and self.box.get(p.pane):
            self.submitted.append((p.pane, self.box.pop(p.pane)))
        else:
            self.box[p.pane] = ""

    def capture(self, p):
        return f"❯ {self.box.get(p.pane, '')}"


def oauth(tag):
    return {"accessToken": f"acc-{tag}", "refreshToken": f"ref-{tag}", "expiresAt": int((NOW + 3600) * 1000)}


def write_turns(cd, sid, *entries):
    with open(cd / "projects" / "p" / f"{sid}.jsonl", "a") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def session(cd, pid, sid):
    info = {"pid": pid, "sessionId": sid, "kind": "interactive", "status": "idle", "statusUpdatedAt": NOW * 1000}
    (cd / "sessions" / f"{pid}.json").write_text(json.dumps(info))
    write_turns(cd, sid, {"type": "user", "message": {"role": "user", "content": "work"}})


LIMIT_ERROR = {"type": "assistant", "isApiErrorMessage": True, "apiError": cr.LIMIT_ERROR, "uuid": "u1",
               "timestamp": dt.datetime.fromtimestamp(NOW - 30, dt.timezone.utc).isoformat(),
               "quotaLimits": {"resetsAt": NOW + 3600},
               "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "usage limit reached"}]}}
REPLY = {"type": "assistant", "message": {"role": "assistant", "content": "done", "stop_reason": "end_turn"}}


def account(tag: str) -> dict:
    return {"emailAddress": f"{tag}@x.com", "accountUuid": f"uuid-{tag}", "organizationUuid": "org-1"}


@pytest.fixture
def world(tmp_path):
    root, cd = tmp_path / "rc", tmp_path / "cd"
    (cd / "projects" / "p").mkdir(parents=True)
    (cd / "sessions").mkdir()
    (cd / ".credentials.json").write_text(json.dumps({"claudeAiOauth": oauth("a")}))
    (cd / ".claude.json").write_text(json.dumps({"oauthAccount": account("a")}))
    panes = Panes()
    procs = [cr.Proc(1, str(cd), "%1", None), cr.Proc(2, str(cd), "%2", None)]
    ctx = cr.Ctx(root=root, now=lambda: NOW, sleep=lambda s: None, list_procs=lambda: procs, tmux_send=panes.send,
                 tmux_capture=panes.capture, out=io.StringIO(), token_email=lambda tok: None,
                 claude_login=lambda d, e: None, usage_reset=lambda tok: NOW + 3600, refresh_oauth=lambda o, ms: o)
    for email, tag in (("a@x.com", "a"), ("b@x.com", "b")):
        cr.save_slot(ctx, {"email": email, "claudeAiOauth": oauth(tag), "oauthAccount": account(tag)})
    cr.save_config(ctx, {"config_dirs": [str(cd)], "order": ["a@x.com", "b@x.com"]})
    return ctx, cd, panes


def test_limit_stopped_session_is_told_to_continue_once_and_active_session_gets_nothing(world):
    ctx, cd, panes = world
    session(cd, 1, "s1")
    session(cd, 2, "s2")
    r = cr.Rotator(ctx)
    r.tick()
    write_turns(cd, "s1", LIMIT_ERROR)
    write_turns(cd, "s2", REPLY)

    r.tick()

    assert cr.current_email(str(cd)) == "b@x.com"
    assert panes.submitted == [("%1", cr.CONTINUE_TEXT)]
    assert "woke config_dir=" in ctx.out.getvalue()

    r.tick()
    r.wake(str(cd))

    assert panes.submitted == [("%1", cr.CONTINUE_TEXT)]


def test_continue_that_does_not_submit_is_typed_again_on_the_next_tick(world):
    ctx, cd, panes = world
    session(cd, 1, "s1")
    r = cr.Rotator(ctx)
    r.tick()
    write_turns(cd, "s1", LIMIT_ERROR)
    panes.stuck.add("%1")

    r.tick()

    assert panes.submitted == []
    assert "type_failed pane=%1" in ctx.out.getvalue()

    panes.stuck.clear()
    r.tick()

    assert panes.submitted == [("%1", cr.CONTINUE_TEXT)]


def test_continue_text_makes_no_compaction_claim():
    assert cr.CONTINUE_TEXT.startswith("Account rotated (claude-rotate). The rotation is not a new task and needs no status report. ")
    assert "compact" not in cr.CONTINUE_TEXT.lower()


def test_pending_file_of_the_old_version_loads(world):
    ctx, cd, _ = world
    key = str(cd / "projects" / "p" / "s1.jsonl")
    held = {"boot": cr.boot_id(), "compact_due": {str(cd): [2]}, "continue_due": {str(cd): {"1": [key, 0, NOW]}},
            "noted": {str(cd): {key: NOW + 3600}}, "old_bridge": {"1": "bridge-old"}}
    (ctx.root / cr.PENDING_FILE).write_text(json.dumps(held))

    r = cr.Rotator(ctx)

    assert r.noted == {str(cd): {key: NOW + 3600}}
    assert r.old_bridge == {1: "bridge-old"}
    assert r.pending() == {"boot": cr.boot_id(), "noted": {str(cd): {key: NOW + 3600}}, "old_bridge": {"1": "bridge-old"}}
    assert "pending_restored noted=1" in ctx.out.getvalue()
