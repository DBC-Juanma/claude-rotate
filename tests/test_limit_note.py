import datetime as dt
import os

import pytest
from test_wake import NOW, REPLY, cr, session, world, write_turns


def at(seconds: float) -> str:
    return dt.datetime.fromtimestamp(NOW + seconds, dt.timezone.utc).isoformat()


NOTE = {"type": "user", "isMeta": True, "usageLimitNote": "wrap_up", "uuid": "n1", "timestamp": at(1),
        "message": {"role": "user", "content": "[Usage limit reached; a short grace allowance remains]"}}
RELEASE = {"type": "user", "isMeta": True, "usageLimitNote": "release", "uuid": "n2", "timestamp": at(20),
           "message": {"role": "user", "content": "[Earlier usage-limit notes no longer apply.]"}}
SUMMARY = {"type": "user", "isCompactSummary": True, "timestamp": at(-400),
           "message": {"role": "user", "content": "This session is being continued from a previous conversation"}}
TASK = {"type": "user", "origin": {"kind": "task-notification"}, "timestamp": at(15),
        "message": {"role": "user", "content": "<task-notification>"}}
HUMAN = {"type": "user", "origin": {"kind": "human"}, "timestamp": at(15), "message": {"role": "user", "content": "go on"}}
BULKY = {"type": "attachment", "attachment": {"type": "prompt_snapshot", "systemPrompt": "x" * 1_200_000}}


@pytest.mark.parametrize("after, told", [
    ([REPLY], True),
    ([BULKY, REPLY], True),
    ([REPLY, BULKY], True),
    ([SUMMARY, REPLY], True),
    ([REPLY, TASK, REPLY], True),
    ([REPLY, TASK, RELEASE, REPLY], False),
    ([REPLY, HUMAN, REPLY], False),
], ids=["plain", "far notice", "far reply", "compacted", "task turn", "released", "user went on"])
def test_session_stopped_on_a_limit_notice_is_told_to_continue_unless_it_already_went_on(world, after, told):
    ctx, cd, panes = world
    session(cd, 1, "s1")
    r = cr.Rotator(ctx)
    r.tick()
    write_turns(cd, "s1", NOTE, *after)

    r.tick()
    r.tick()

    assert cr.current_email(str(cd)) == "b@x.com"
    assert panes.submitted == ([("%1", cr.CONTINUE_TEXT)] if told else [])


def test_lines_from_end_gives_every_line_whole_whatever_the_block_size(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    path.write_bytes(b"first\n\nsecond line\nthird\n")
    for size in range(1, 30):
        monkeypatch.setattr(cr, "TAIL_BYTES", size)
        assert list(cr.lines_from_end(str(path))) == [b"", b"third", b"second line", b"", b"first"]
    assert list(cr.lines_from_end(os.path.join(tmp_path, "none"))) == []
