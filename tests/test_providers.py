import json
import sys
import time

import pytest

import claude_rotate_overlay as ov
from tests.test_overlay import ACCOUNTS, FINE, NOW, accounts, sample, texts, utc  # noqa: F401

AGY_RESET = 1799027979.0
AGY = {"command": {"name": "usage", "data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0, "reset_time": "2027-01-04T01:59:39Z"},
        {"id": "gemini-5h", "window": "5h", "disabled": True, "remaining_fraction": 1}]},
    {"name": "Claude and GPT models", "buckets": [
        {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
        {"id": "3p-5h", "window": "5h", "remaining_fraction": 1}]}]}}, "status": "SUCCESS"}
WINDOWS = {"windows": [{"window": "5h", "used": 40, "resets_at": NOW + 7200},
                       {"window": "weekly", "used": 12, "resets_at": "2026-12-20T15:53:20Z"}]}


def agy(gemini, others):
    """AGY with the weekly (remaining_fraction, reset_time) of each group changed."""
    doc = json.loads(json.dumps(AGY))
    for group, (left, reset) in zip(doc["command"]["data"]["groups"], (gemini, others)):
        group["buckets"][0].update(remaining_fraction=left, reset_time=reset)
    return doc


def entry(**changes):
    return {"name": "agy", "icon": "agy", "command": ["agy", "usage", "--json"], "format": "agy", **changes}


def write(path, *entries, mode=0o600):
    path.write_text(json.dumps({"providers": list(entries)}))
    path.chmod(mode)
    return path


def unread(**changes):
    p = ov.provider(entry(**changes))
    return ov.Quota(p, ov.Account(p.name, "available", *[None] * 7), None)


def printing(doc):
    return [sys.executable, "-c", f"print({json.dumps(doc)!r})"]


def quota(name, *numbers, icon="agy", error=None):
    return ov.Quota(ov.provider(entry(name=name, icon=icon)), ov.Account(name, *numbers, None, None, NOW - 130), error)


AGY_FREE = quota("agy", "available", 0, None, 0, None)


def test_ac1_agy_shows_its_gemini_quota_used_up_although_its_other_models_have_theirs_whole():
    assert ov.agy_account("agy", AGY, NOW) == ov.Account("agy", "limited", None, None, 100, AGY_RESET, None, None, NOW)


def test_ac1_agy_is_available_while_gemini_has_quota_although_its_other_models_have_none():
    got = ov.agy_account("agy", agy((0.75, None), (0, "2027-01-05T01:59:39Z")), NOW)
    assert got == ov.Account("agy", "available", None, None, 25, None, None, None, NOW)


def test_ac1_ac2_a_provider_is_one_row_among_the_claude_accounts_by_when_it_renews_with_its_icon_first():
    later = quota("zai", "available", 30, NOW + 7800, 12, NOW + 86400, icon="/i/zai.svg")
    rows = ov.panel(sample(), ov.rotation(ACCOUNTS), NOW, quotas=(later, AGY_FREE))
    assert texts(rows[1:]) == [
        ov.Rule(((8, "5h"), (20, "week"))),
        "  ● b    40% 18:53   55% sa 15:53",
        "  ● agy   0% –        0% –",
        "  ○ d    34% –      100% 16:53",
        "  ○ c   100% 17:53   16% th 15:53",
        "  ● zai  30% 18:03   12% we 15:53",
        "  × a     0% –      100% 00:13",
    ]
    assert [row[0].icon for row in rows[2:]] == ["claude", "agy", "claude", "claude", "/i/zai.svg", "claude"]
    assert rows[3][:3] == (ov.Cell("  ", "fg", icon="agy"), ov.Cell("● ", "live"), ov.Cell("agy ", "fg"))


def test_ac1_the_expanded_row_of_a_provider_has_dashes_for_the_model_and_the_token():
    rows = ov.panel(sample(), ov.rotation(ACCOUNTS), NOW, "expanded", (AGY_FREE,))
    assert "  ● agy        0% –        0% –            –    –       2 min" in texts(rows)


def test_ac3_the_quota_format_takes_epoch_and_iso_resets_and_a_missing_window_has_no_use():
    assert ov.quota_account("zai", WINDOWS, NOW) == ov.Account(
        "zai", "available", 40, NOW + 7200, 12, 1797782000.0, None, None, NOW)
    assert ov.quota_account("zai", {"windows": [{"window": "weekly", "used": 100}]}, NOW) == ov.Account(
        "zai", "limited", None, None, 100, None, None, None, NOW)


def test_ac3_an_entry_added_changed_or_removed_is_noticed_without_a_restart(tmp_path):
    path = tmp_path / "providers.json"
    providers = ov.Providers(path)
    assert (providers.poll(NOW), providers.problem) == ([], None)

    write(path, entry(name="zai", icon="/i/zai.svg", command=printing(WINDOWS), format="quota"))
    (turn,) = providers.poll(NOW + 2)
    providers.done(ov.read_quota(turn))
    (got,) = providers.quotas.values()
    assert (got.account.name, got.account.session, got.account.weekly, got.error) == ("zai", 40, 12, None)
    assert got.provider.icon == "/i/zai.svg"
    assert providers.poll(NOW + 4) == []

    write(path, entry(name="other"))
    assert [q.account.name for q in providers.poll(NOW + 6)] == ["other"]
    assert [p.name for p in providers.quotas] == ["other"]

    path.unlink()
    assert (providers.poll(NOW + 8), providers.quotas, providers.problem) == ([], {}, None)


@pytest.mark.parametrize("command, error", [
    (["sh", "-c", "echo first >&2; echo 'login needed' >&2; exit 3"], "exit 3: login needed"),
    (["false"], "exit 1"),
    (["/nonexistent/tool"], "[Errno 2] No such file or directory: '/nonexistent/tool'"),
    (["echo", "hello"], "unexpected output, JSONDecodeError: Expecting value: line 1 column 1 (char 0)"),
    (["echo", "{}"], "unexpected output, KeyError: 'windows'"),
    (["echo", '{"windows": [{"window": "5h", "used": 140}]}'], "unexpected output, ValueError: window 5h with 140 used"),
    (["echo", '{"windows": [{"window": "5h", "used": 1, "resets_at": 1e300}]}'],
     "unexpected output, OverflowError: timestamp out of range for platform time_t"),
])
def test_ac4_a_command_that_fails_keeps_the_account_without_numbers_and_gives_the_error(command, error):
    last = unread(command=command, format="quota")
    last = last._replace(account=last.account._replace(session=40, weekly=12, weekly_resets=NOW, read_at=NOW - 300))
    got = ov.read_quota(last)
    assert got == ov.Quota(last.provider, ov.Account("agy", "failed", None, None, None, None, None, None, NOW - 300), error)


def test_ac4_a_command_that_hangs_is_stopped_with_everything_it_started(monkeypatch):
    monkeypatch.setattr(ov, "PROVIDER_TIMEOUT", 0.3)
    start = time.monotonic()
    got = ov.read_quota(unread(command=["sh", "-c", "sleep 20; echo late"], format="quota"))
    assert (got.account.state, got.error) == ("failed", "no answer in 0.3 s")
    assert time.monotonic() - start < 5


def test_ac4_a_failed_provider_is_the_last_row_with_dashes_and_expanded_shows_its_error():
    broken = quota("zai", "failed", None, None, None, None, error="exit 3: login needed")
    rot = ov.rotation(ACCOUNTS)
    rows = ov.panel(sample(), rot, NOW, quotas=(broken, AGY_FREE))
    assert texts(rows)[-1] == "  × zai    – –         – –"
    assert rows[-1][:3] == (ov.Cell("  ", "mute", icon="agy"), ov.Cell("× ", "bad"), ov.Cell("zai ", "mute"))
    assert texts(ov.panel(sample(), rot, NOW, "expanded", (broken,)))[-6:-4] == [
        "  × zai         – –         – –            –    –       2 min", "  exit 3: login needed"]


def test_ac4_a_provider_not_read_yet_comes_after_the_accounts_with_a_reading():
    assert texts(ov.panel(sample(), ov.rotation(ACCOUNTS), NOW, quotas=(unread(),)))[-1] == "  ● agy    – –         – –"


def test_ac4_the_providers_stay_when_the_watcher_does_not_answer():
    assert texts(ov.panel(sample(), None, NOW, quotas=(AGY_FREE,)))[1:] == [
        ov.Rule(((8, "5h"), (20, "week"))), "  ● agy   0% –        0% –", "claude-rotate not responding"]


def test_ac5_poll_runs_nothing_and_gives_a_provider_again_only_when_it_is_done_and_due(tmp_path):
    providers = ov.Providers(write(tmp_path / "providers.json", entry(every=10)))
    (turn,) = providers.poll(NOW)
    assert turn == unread(every=10)
    assert providers.poll(NOW + 60) == []
    providers.done(turn)
    assert providers.poll(NOW + 62) == [turn]
    providers.done(turn)
    assert (providers.poll(NOW + 70), providers.poll(NOW + 72)) == ([], [turn])


def test_ac6_a_free_provider_does_not_hide_that_no_claude_account_serves():
    rot = ov.rotation(accounts(b={"limited_until": NOW + 9000}))
    assert texts(ov.panel(sample(), rot, NOW, quotas=(AGY_FREE,)))[-1] == "NO ACCOUNT until 16:53"
    assert ov.health(sample(memory=FINE), rot) == "bad"


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620, 0o644])
def test_ac7_a_file_others_can_open_is_not_read_and_the_panel_says_so(tmp_path, mode):
    providers = ov.Providers(write(tmp_path / "providers.json", entry(), mode=mode))
    assert (providers.poll(NOW), providers.quotas) == ([], {})
    rows = ov.panel(sample(), ov.rotation(ACCOUNTS), NOW, problem=providers.problem)
    assert rows[-1] == (ov.Cell("providers.json: not private, chmod 600 it", "bad"),)
    providers.path.chmod(0o600)
    assert [q.account.name for q in providers.poll(NOW + 2)] == ["agy"]
    assert providers.problem is None


@pytest.mark.parametrize("changes, error", [
    ({"env": {"KEY": 5}}, "wrong or missing env"), ({"command": "agy usage"}, "wrong or missing command"),
    ({"every": 0}, "wrong or missing every"), ({"format": "xml"}, "wrong or missing format"), ({"evry": 5}, "unknown field evry")])
def test_a_wrong_entry_is_named_in_the_panel(tmp_path, changes, error):
    providers = ov.Providers(write(tmp_path / "providers.json", entry(**changes)))
    assert (providers.poll(NOW), providers.problem) == ([], f"providers.json: not valid, {error}")


def test_the_command_gets_the_variables_of_its_entry_and_an_error_never_shows_them():
    script = 'printf \'{"windows": [{"window": "5h", "used": %s}]}\' "$USED"'
    assert ov.read_quota(unread(command=["sh", "-c", script], env={"USED": "37"}, format="quota")).account.session == 37
    got = ov.read_quota(unread(command=["sh", "-c", 'echo "bad key $KEY" >&2; exit 1'], env={"KEY": "sk-secret"}))
    assert got.error == "exit 1: bad key ***"


def test_no_expanded_row_with_providers_is_wider_than_64_characters():
    long = quota("a-provider-with-a-long-name", "available", 100, NOW + 3 * 3600, 100, NOW + 6 * 86400)
    broken = quota("other", "failed", None, None, None, None, error="e" * 100)
    rows = texts(ov.panel(sample(), ov.rotation(ACCOUNTS), NOW, "expanded", (long, broken), "p" * 100))
    assert max(len(row) for row in rows if not isinstance(row, ov.Rule)) == 64
    assert "  ● a-provide… 100% 18:53  100% mo 15:53     –    –       2 min" in rows


def test_the_refresh_button_makes_a_provider_due_before_its_turn(tmp_path):
    path = tmp_path / "providers.json"
    path.write_text(json.dumps({"providers": [{"name": "agy", "icon": "agy", "command": ["true"], "format": "agy"}]}))
    path.chmod(0o600)
    providers = ov.Providers(path)
    providers.done(providers.poll(NOW)[0])
    assert providers.poll(NOW + 10) == []

    providers.refresh()

    assert [q.provider.name for q in providers.poll(NOW + 10)] == ["agy"]
    assert providers.poll(NOW + 12) == []


@pytest.mark.parametrize("mode", ["normal", "expanded"])
def test_a_long_account_name_is_cut_at_10_characters(mode):
    rows = ov.account_rows(None, (quota("someone.with.a.long.name", "available", 0, None, 0, None),), NOW, mode == "expanded")
    assert rows[1][2].text == "someone.w… "
