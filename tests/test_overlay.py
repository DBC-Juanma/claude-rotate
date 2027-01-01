import json
import time
from pathlib import Path

import pytest

import claude_rotate_overlay as ov

STAT_A = """cpu  36860425 22335631 13683302 855221171 11254357 0 280695 0 0 0
cpu0 939348 638535 462076 26782520 480181 0 115075 0 0 0
"""
STAT_B = """cpu  36863425 22335631 13684102 855223571 11254557 0 280695 0 0 0
cpu0 939448 638535 462096 26782620 480191 0 115075 0 0 0
"""
MEMINFO = """MemTotal:       31957756 kB
MemFree:          812340 kB
MemAvailable:    4587508 kB
Buffers:          102400 kB
SwapCached:      1203344 kB
SwapTotal:      29359600 kB
SwapFree:       11944560 kB
"""
DISKSTATS = """   7       0 loop0 1043 0 30408 512 0 0 0 0 0 1044 512 0 0 0 0 0 0
 259       0 nvme0n1 253597605 116862699 5653886755 160092432 137742442 133610860 3837309755 422099052 0 21699465 587211486 1245144 0 641007584 4236771 1646924 783229
 259       2 nvme0n1p2 253590000 116860000 5653000000 160090000 137740000 133610000 3837000000 422090000 0 21690000 587210000 0 0 0 0 0 0
 252       0 dm-0 370000000 0 5652000000 190000000 271000000 0 3836000000 900000000 0 21000000 1090000000 0 0 0 0 0 0
 251       0 zram0 41000000 0 328000000 300000 52000000 0 416000000 900000 0 600000 1200000 0 0 0 0 0 0
"""
PRESSURE_CPU = """some avg10=9.32 avg60=6.79 avg300=6.10 total=2997789744
full avg10=0.00 avg60=0.00 avg300=0.00 total=0
"""
NOW = 1797350000.0
RESET_5H = NOW + 3 * 3600
REFUSED = "HTTP 403 oauth_not_allowed_for_organization: OAuth authentication is currently not allowed for this organization."
SCREEN = (0, 0, 2560, 1440)
MARK = {tone: ov.Cell("  ", tone, icon="anthropic") for tone in ("fg", "mute", "warn", "bad")}
ACCOUNTS = {
    "now": NOW,
    "refreshing": False,
    "accounts": [
        {"email": "a@x.com", "state": "failed", "limited_until": None,
         "limits": [{"kind": "session", "percent": 0, "resets_at": NOW - 60}, {"kind": "weekly_all", "percent": 100, "resets_at": NOW + 30000}],
         "failed": {"since": NOW - 3600, "reason": REFUSED, "login": False, "retry": NOW + 1200}, "token_expires": NOW + 3000, "read_at": NOW - 4000},
        {"email": "b@x.com", "state": "active", "limited_until": None, "failed": None, "token_expires": NOW + 7200, "read_at": NOW - 190,
         "limits": [{"kind": "session", "percent": 40, "resets_at": RESET_5H},
                    {"kind": "weekly_all", "percent": 55, "resets_at": NOW + 4 * 86400},
                    {"kind": "weekly_scoped", "percent": 27, "resets_at": NOW + 4 * 86400}]},
        {"email": "c@x.com", "state": "limited", "limited_until": NOW + 7200, "failed": None, "token_expires": NOW + 5400,
         "read_at": NOW - 1325,
         "limits": [{"kind": "session", "percent": 100, "resets_at": NOW + 7200},
                    {"kind": "weekly_all", "percent": 16, "resets_at": NOW + 2 * 86400}]},
        {"email": "d@x.com", "state": "limited", "limited_until": NOW + 3600, "failed": None, "token_expires": None, "read_at": None,
         "limits": [{"kind": "session", "percent": 34, "resets_at": None},
                    {"kind": "weekly_all", "percent": 100, "resets_at": NOW + 3600}]},
    ],
    "dirs": [{"dir": "/home/u/.claude", "email": "b@x.com", "sessions": [
        {"pid": 1, "pane": "orca:term_1", "title": "one", "status": "busy"},
        {"pid": 2, "pane": "orca:term_2", "title": "two", "status": "idle"},
        {"pid": 3, "pane": "orca:term_3", "title": "three", "status": "shell"},
        {"pid": 4, "pane": "orca:term_4", "title": "four", "status": "waiting"},
        {"pid": 5, "pane": "orca:term_5", "title": "five", "status": "idle"},
        {"pid": 6, "pane": None, "title": None, "status": None},
    ]}],
}


@pytest.fixture(autouse=True)
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def accounts(**changes):
    doc = {**ACCOUNTS, "accounts": [dict(a) for a in ACCOUNTS["accounts"]]}
    for email, fields in changes.items():
        next(a for a in doc["accounts"] if a["email"] == f"{email}@x.com").update(fields)
    return doc


def sample(**changes):
    base = dict(cpu=59, cpu_stall=9.32, memory=ov.memory(MEMINFO), memory_stall=0.4, gpu=ov.gpu("1, 945, 16303, 38"),
                io_stall=2.6, read_rate=12_400_000.0, write_rate=47_900_000.0, load=(10.81, 11.12, 13.32), cpu_temp=67,
                top_cpu=None, top_ram=None)
    return ov.Sample(**{**base, **changes})


def test_cpu_use_is_the_busy_share_between_two_readings():
    a, b = ov.cpu_times(STAT_A), ov.cpu_times(STAT_B)
    assert a == ov.Cpu(busy=73160053, total=939635581)
    assert ov.cpu_percent(a, b) == 59


def test_memory_in_use_is_what_is_not_available():
    assert ov.memory(MEMINFO) == ov.Memory(ram_used=27370248, ram_total=31957756, swap_used=17415040, swap_total=29359600)


def test_disk_traffic_counts_whole_disks_only():
    assert ov.disk_bytes(DISKSTATS) == ov.Disk(read=5653886755 * 512, written=3837309755 * 512)


def test_pressure_is_the_share_of_the_last_ten_seconds_something_waited():
    assert ov.pressure(PRESSURE_CPU) == 9.32


def test_gpu_line():
    assert ov.gpu("1, 945, 16303, 38\n") == ov.Gpu(percent=1, memory_used=945, memory_total=16303, temperature=38)


def texts(rows):
    return [row if isinstance(row, ov.Rule) else "".join(c.text for c in row) for row in rows]


def test_rotation_keeps_every_usable_account_in_order_and_the_failed_ones_with_their_last_reading():
    assert ov.rotation(ACCOUNTS) == ov.Rotation(
        accounts=(ov.Account("b", "active", 40, RESET_5H, 55, NOW + 4 * 86400, 27, NOW + 7200, NOW - 190),
                  ov.Account("c", "limited", 100, NOW + 7200, 16, NOW + 2 * 86400, None, NOW + 5400, NOW - 1325),
                  ov.Account("d", "limited", 34, None, 100, NOW + 3600, None, None, None)),
        stopped_until=None,
        failed=(ov.Failed(ov.Account("a", "failed", 0, NOW - 60, 100, NOW + 30000, None, NOW + 3000, NOW - 4000), REFUSED, NOW + 1200),),
        sessions=(ov.Session("one", "busy"), ov.Session("two", "idle"), ov.Session("three", "shell"),
                  ov.Session("four", "waiting"), ov.Session("five", "idle"), ov.Session(None, None)))


def test_rotation_with_every_account_limited_says_until_when_nothing_serves():
    got = ov.rotation(accounts(b={"limited_until": NOW + 9000}))
    assert (got.accounts[0].state, got.stopped_until) == ("stopped", NOW + 3600)


def test_rotation_with_nobody_logged_in_and_an_account_free_is_not_stopped():
    got = ov.rotation(accounts(b={"state": "available"}))
    assert (got.accounts[0].state, got.stopped_until) == ("available", None)


def test_panel_has_the_machine_a_rule_the_active_account_and_then_every_other_by_when_its_quota_renews():
    rows = ov.panel(sample(), ov.rotation(ACCOUNTS), NOW)
    assert texts(rows) == [
        "CPU 59 RAM 86 SWP 59 GPU  1 IO  3",
        ov.Rule(((6, "5h"), (18, "week"))),
        "  ● b  40% 18:53   55% sa 15:53",
        "  ○ d  34% –      100% 16:53",
        "  ○ c 100% 17:53   16% th 15:53",
        "  × a   0% –      100% 00:13",
    ]
    assert rows[0] == (ov.Cell("CPU", "mute"), ov.Cell(" 59", "fg", 59), ov.Cell(" RAM", "mute"), ov.Cell(" 86", "warn", 86),
                       ov.Cell(" SWP", "mute"), ov.Cell(" 59", "fg", 59), ov.Cell(" GPU", "mute"), ov.Cell("  1", "fg", 1),
                       ov.Cell(" IO", "mute"), ov.Cell("  3", "fg", 3))
    assert rows[2] == (MARK["fg"], ov.Cell("● ", "ok"), ov.Cell("b ", "fg"), ov.Cell(" 40%", "fg", 40), ov.Cell(" 18:53  ", "mute"),
                       ov.Cell(" 55%", "fg", 55), ov.Cell(" sa 15:53", "mute"))
    assert rows[4][:4] == (MARK["mute"], ov.Cell("○ ", "mute"), ov.Cell("c ", "mute"), ov.Cell("100%", "bad", 100))
    assert rows[5] == (MARK["mute"], ov.Cell("× ", "bad"), ov.Cell("a ", "mute"), ov.Cell("  0%", "fg", 0), ov.Cell(" –      ", "mute"),
                       ov.Cell("100%", "bad", 100), ov.Cell(" 00:13", "mute"))


def test_panel_marks_what_is_full_and_a_memory_stall():
    row = ov.panel(sample(cpu=93, memory_stall=14.6, io_stall=38.2), None, NOW)[0]
    assert (row[1], row[3], row[9]) == (ov.Cell(" 93", "bad", 93), ov.Cell(" 86", "bad", 86), ov.Cell(" 38", "bad", 38))


def test_an_account_whose_login_expired_has_an_amber_mark_instead_of_the_failed_cross():
    doc = accounts(a={"failed": {"since": NOW - 3600, "reason": "invalid_grant", "login": True, "retry": NOW + 1200}})
    rows = ov.panel(sample(), ov.rotation(doc), NOW)
    assert rows[5][:4] == (MARK["warn"], ov.Cell("! ", "warn"), ov.Cell("a ", "warn"), ov.Cell("  0%", "fg", 0))


def test_a_failed_account_whose_quota_renews_first_comes_right_after_the_active_one():
    doc = accounts(a={"limits": [{"kind": "session", "percent": 99, "resets_at": NOW + 600},
                                 {"kind": "weekly_all", "percent": 61, "resets_at": NOW + 30000}]})
    assert [row[2].text.strip() for row in ov.panel(sample(), ov.rotation(doc), NOW)[2:]] == ["b", "a", "d", "c"]


def test_between_equal_5_hour_resets_the_sooner_weekly_reset_comes_first():
    doc = accounts(d={"limits": [{"kind": "session", "percent": 50, "resets_at": NOW + 7200},
                                 {"kind": "weekly_all", "percent": 20, "resets_at": NOW + 3 * 86400}]})
    assert [row[2].text.strip() for row in ov.panel(sample(), ov.rotation(doc), NOW)[2:]] == ["b", "c", "d", "a"]


def test_after_a_rotation_the_new_active_account_moves_to_the_top():
    doc = accounts(b={"state": "limited", "limited_until": NOW + 10800}, d={"state": "active", "limited_until": None})
    assert [row[2].text.strip() for row in ov.panel(sample(), ov.rotation(doc), NOW)[2:]] == ["d", "c", "b", "a"]


def test_panel_before_the_first_gpu_reading():
    assert ov.panel(sample(gpu=None), None, NOW)[0][7] == ov.Cell("  …", "fg")


def test_panel_gives_a_free_account_a_blue_dot_and_an_account_never_read_dashes():
    rows = ov.panel(sample(), ov.rotation(accounts(c={"state": "available", "limited_until": None, "limits": None})), NOW)
    assert rows[3] == (MARK["fg"], ov.Cell("● ", "live"), ov.Cell("c ", "fg"), ov.Cell("   –", "mute"), ov.Cell(" –      ", "mute"),
                       ov.Cell("   –", "mute"), ov.Cell(" –", "mute"))


def test_panel_with_every_account_limited():
    doc = accounts(b={"limited_until": NOW + 9000, "limits": [{"kind": "session", "percent": 100, "resets_at": NOW + 9000},
                                                              {"kind": "weekly_all", "percent": 91, "resets_at": NOW + 86400}]})
    rows = ov.panel(sample(), ov.rotation(doc), NOW)
    assert rows[2] == (MARK["bad"], ov.Cell("● ", "bad"), ov.Cell("b ", "bad"), ov.Cell("100%", "bad", 100), ov.Cell(" 18:23  ", "mute"),
                       ov.Cell(" 91%", "bad", 91), ov.Cell(" we 15:53", "mute"))
    assert texts(rows[5:]) == ["  × a   0% –      100% 00:13", "NO ACCOUNT until 16:53"]


def test_panel_when_the_watcher_does_not_answer():
    assert texts(ov.panel(sample(), None, NOW)) == ["CPU 59 RAM 86 SWP 59 GPU  1 IO  3", ov.Rule(()),
                                                    "claude-rotate not responding"]


def test_a_reset_time_already_past_shows_as_a_dash():
    assert (ov.when(NOW - 60, NOW), ov.when(None, NOW), ov.when(NOW + 86399, NOW)) == ("–", "–", "15:53")


def hwmon(root, *chips):
    for i, (name, millidegrees) in enumerate(chips):
        chip = root / "class/hwmon" / f"hwmon{i}"
        chip.mkdir(parents=True)
        (chip / "name").write_text(f"{name}\n")
        (chip / "temp1_input").write_text(f"{millidegrees}\n")
    return root


def test_meter_gives_the_use_since_the_reading_before(tmp_path):
    (tmp_path / "pressure").mkdir()
    for name, text in (("stat", STAT_A), ("diskstats", DISKSTATS), ("meminfo", MEMINFO), ("pressure/cpu", PRESSURE_CPU),
                       ("loadavg", "10.81 11.12 13.32 47/7638 4161945\n"),
                       ("pressure/memory", "some avg10=0.40 avg60=0.24 avg300=0.40 total=885546946\n"),
                       ("pressure/io", "some avg10=2.60 avg60=0.25 avg300=0.59 total=6013310100\n")):
        (tmp_path / name).write_text(text)
    ticks = iter([100.0, 102.0])
    meter = ov.Meter(tmp_path, lambda: next(ticks), hwmon(tmp_path / "sys", ("nvme", 45850), ("k10temp", 67125)))
    (tmp_path / "stat").write_text(STAT_B)
    (tmp_path / "diskstats").write_text(DISKSTATS.replace("5653886755", "5653935193").replace("3837309755", "3837496865"))
    assert meter.read(ov.gpu("1, 945, 16303, 38")) == sample(read_rate=48438 * 512 / 2, write_rate=187110 * 512 / 2)


def test_a_spot_places_the_window_from_its_screen_corner_and_keeps_it_on_screen():
    assert ov.place(ov.SPOT, (265, 150), SCREEN) == (2279, 1218)
    assert ov.place(ov.Spot("top-left", 40, 30), (265, 150), (1920, 100, 2560, 1440)) == (1960, 130)
    assert ov.place(ov.Spot("bottom-left", 40, 30), (265, 150), SCREEN) == (40, 1260)
    assert ov.place(ov.Spot("top-right", 40, 30), (265, 150), SCREEN) == (2255, 30)
    assert ov.place(ov.Spot("bottom-right", 3000, 2000), (265, 150), SCREEN) == (0, 0)
    assert ov.place(ov.Spot("top-left", 2500, 1400), (265, 150), SCREEN) == (2295, 1290)


def test_a_bigger_size_grows_away_from_the_corner_of_its_spot():
    assert ov.place(ov.SPOT, (480, 500), SCREEN) == (2560 - 16 - 480, 1440 - 72 - 500)
    assert ov.place(ov.Spot("top-left", 40, 30), (480, 500), SCREEN) == (40, 30)
    assert ov.place(ov.SPOT, (24, 24), SCREEN) == (2520, 1344)


def test_dropping_the_window_docks_it_to_the_nearest_screen_corner():
    assert ov.dock(2279, 1218, (265, 150), SCREEN) == ov.Spot("bottom-right", 16, 72)
    assert ov.dock(100, 50, (265, 150), SCREEN) == ov.Spot("top-left", 100, 50)
    assert ov.dock(100, 1000, (265, 150), SCREEN) == ov.Spot("bottom-left", 100, 290)
    assert ov.dock(2000, 50, (24, 24), SCREEN) == ov.Spot("top-right", 536, 50)
    assert ov.dock(2020, 150, (265, 150), (1920, 100, 2560, 1440)) == ov.Spot("top-left", 100, 50)
    for x, y in ((0, 0), (1147, 644), (1148, 645), (2295, 1290), (700, 900)):
        assert ov.place(ov.dock(x, y, (265, 150), SCREEN), (265, 150), SCREEN) == (x, y)


def test_a_window_is_measured_from_the_corner_asked_for_even_when_another_is_nearer():
    assert ov.spot_at("top-right", 100, 1000, (265, 150), SCREEN) == ov.Spot("top-right", 2195, 1000)
    assert ov.spot_at("bottom-left", 2279, 50, (265, 150), SCREEN) == ov.Spot("bottom-left", 2279, 1240)
    assert ov.spot_at("top-left", 2020, 150, (265, 150), (1920, 100, 2560, 1440)) == ov.Spot("top-left", 100, 50)


def test_a_click_with_a_little_jitter_is_not_a_drag():
    assert [ov.dragged((10, 10), to) for to in ((10, 10), (11, 10), (14, 10), (13, 12), (10, 4))] == [False, False, False, True, True]


def test_the_buttons_and_the_dot_change_the_size():
    assert [ov.after(mode, "toggle") for mode in ("normal", "expanded")] == ["expanded", "normal"]
    assert [ov.after(mode, "collapse") for mode in ("normal", "expanded")] == ["collapsed", "collapsed"]
    assert [ov.after(mode, None) for mode in ("collapsed", "normal", "expanded")] == ["normal", "normal", "expanded"]


def test_the_layout_is_the_default_until_one_is_saved_and_then_the_saved_one(tmp_path):
    path = tmp_path / "claude-rotate" / "overlay.json"
    assert ov.load_layout(path) == ov.Layout("normal", ov.Spot("bottom-right", 16, 72))

    ov.save_layout(path, ov.Layout("expanded", ov.Spot("top-left", 300, 40)))

    assert json.loads(path.read_text()) == {"mode": "expanded", "corner": "top-left", "x": 300, "y": 40}
    assert [f.name for f in path.parent.iterdir()] == ["overlay.json"]
    assert path.stat().st_mode & 0o777 == 0o600
    assert ov.load_layout(path) == ov.Layout("expanded", ov.Spot("top-left", 300, 40))
    ov.save_layout(path, ov.Layout("collapsed", ov.Spot("bottom-left", 0, 7)))
    assert ov.load_layout(path) == ov.Layout("collapsed", ov.Spot("bottom-left", 0, 7))


def test_a_layout_file_with_an_unknown_size_or_corner_is_an_error(tmp_path):
    path = tmp_path / "overlay.json"
    for doc in ({"mode": "huge", "corner": "top-left", "x": 1, "y": 2}, {"mode": "normal", "corner": "middle", "x": 1, "y": 2}):
        path.write_text(json.dumps(doc))
        with pytest.raises(ValueError):
            ov.load_layout(path)


def test_load_is_the_three_averages():
    assert ov.load("10.81 11.12 13.32 47/7638 4161945\n") == (10.81, 11.12, 13.32)


def test_cpu_temperature_is_found_by_the_name_of_its_chip(tmp_path):
    assert ov.cpu_temperature(hwmon(tmp_path / "a", ("nvme", 45850), ("spd5118", 39000), ("k10temp", 67125))) == 67
    assert ov.cpu_temperature(hwmon(tmp_path / "b", ("coretemp", 51000))) == 51
    assert ov.cpu_temperature(hwmon(tmp_path / "c", ("nvme", 45850))) is None


def stat_line(pid, name, utime, stime, pages):
    return (f"{pid} ({name}) S 1 {pid} {pid} 0 -1 4194304 97 0 0 0 {utime} {stime} 0 0 20 0 1 0 33566434 18567168 {pages} "
            "18446744073709551615 109248637501440 109248637521697 140721736533840 0 0 0 0 0 0 0 0 0 17 17 0 0 0\n")


def test_a_process_name_may_hold_spaces_and_parentheses():
    assert ov.process(stat_line(4242, "tmux: server", 1000, 32, 500)) == ov.Proc("tmux: server", 1032, 500)
    assert ov.process(stat_line(77, "Web Content", 5, 6, 70000)) == ov.Proc("Web Content", 11, 70000)
    assert ov.process(stat_line(78, "a (b) c)", 1, 2, 3)) == ov.Proc("a (b) c)", 3, 3)


PROCS = {1: ov.Proc("alpha", 500, 1000), 2: ov.Proc("alpha", 16, 3000), 3: ov.Proc("beta", 1032, 500), 4: ov.Proc("gamma", 7, 9000),
         5: ov.Proc("delta", 40, 100), 6: ov.Proc("epsilon", 0, 200)}


def test_processes_are_grouped_by_name_with_their_share_of_the_whole_machine_and_the_four_heaviest_kept():
    by_cpu, by_ram = ov.top(PROCS, {1: 420, 3: 1000, 4: 7, 5: 8, 6: 0}, 200 / ov.TICK, 4)

    alpha, beta = ov.Group("alpha", 2, 12.0, 4000 * ov.PAGE), ov.Group("beta", 1, 4.0, 500 * ov.PAGE)
    gamma, delta = ov.Group("gamma", 1, 0.0, 9000 * ov.PAGE), ov.Group("delta", 1, 4.0, 100 * ov.PAGE)
    epsilon = ov.Group("epsilon", 1, 0.0, 200 * ov.PAGE)
    assert by_cpu == (alpha, beta, delta, epsilon)
    assert by_ram == (gamma, alpha, beta, epsilon)


def test_the_first_pass_over_the_processes_has_no_cpu_figures():
    by_cpu, by_ram = ov.top(PROCS, None, 200 / ov.TICK, 4)

    assert by_cpu is None
    assert by_ram[:2] == (ov.Group("gamma", 1, None, 9000 * ov.PAGE), ov.Group("alpha", 2, None, 4000 * ov.PAGE))


def test_a_pid_taken_by_a_new_process_counts_all_its_ticks():
    assert ov.top({1: ov.Proc("alpha", 30, 10)}, {1: 900}, 200 / ov.TICK, 4)[0] == (ov.Group("alpha", 1, 3.75, 10 * ov.PAGE),)


def test_meter_reads_the_processes_only_when_asked_and_forgets_them_when_not(tmp_path):
    (tmp_path / "pressure").mkdir()
    for name, text in (("stat", STAT_A), ("diskstats", DISKSTATS), ("meminfo", MEMINFO), ("pressure/cpu", PRESSURE_CPU),
                       ("loadavg", "10.81 11.12 13.32 47/7638 4161945\n"),
                       ("pressure/memory", "some avg10=0.40 avg60=0.24 avg300=0.40 total=885546946\n"),
                       ("pressure/io", "some avg10=2.60 avg60=0.25 avg300=0.59 total=6013310100\n")):
        (tmp_path / name).write_text(text)
    for pid, stat in ((101, stat_line(101, "alpha", 300, 100, 1000)), (102, stat_line(102, "alpha", 10, 6, 3000)),
                      (103, stat_line(103, "tmux: server", 1000, 0, 500)), (104, None)):
        (tmp_path / str(pid)).mkdir()
        if stat:
            (tmp_path / str(pid) / "stat").write_text(stat)
    ticks = iter([100.0, 102.0, 104.0, 106.0, 108.0])
    meter = ov.Meter(tmp_path, lambda: next(ticks), hwmon(tmp_path / "sys", ("k10temp", 67125)))

    first = meter.read(None, True)
    (tmp_path / "101" / "stat").write_text(stat_line(101, "alpha", 380, 100, 1000))
    (tmp_path / "102" / "stat").unlink()
    (tmp_path / "105").mkdir()
    (tmp_path / "105" / "stat").write_text(stat_line(105, "alpha", 10, 6, 2000))
    (tmp_path / "103" / "stat").write_text(stat_line(103, "tmux: server", 1020, 12, 500))
    second = meter.read(None, True)
    third = meter.read(None)
    fourth = meter.read(None, True)

    assert (first.top_cpu, first.top_ram) == (None, (ov.Group("alpha", 2, None, 4000 * ov.PAGE),
                                                     ov.Group("tmux: server", 1, None, 500 * ov.PAGE)))
    assert second.top_cpu == (ov.Group("alpha", 2, 100 * 96 / (2 * ov.TICK), 3000 * ov.PAGE),
                              ov.Group("tmux: server", 1, 100 * 32 / (2 * ov.TICK), 500 * ov.PAGE))
    assert second.top_ram == second.top_cpu
    assert (third.top_cpu, third.top_ram) == (None, None)
    assert fourth.top_cpu is None and fourth.top_ram == tuple(g._replace(cpu=None) for g in second.top_ram)


FINE = ov.Memory(ram_used=10, ram_total=100, swap_used=0, swap_total=100)


def test_the_collapsed_dot_takes_the_worst_tone_on_the_machine_and_is_red_without_an_account_or_a_watcher():
    rot = ov.rotation(ACCOUNTS)
    assert ov.health(sample(memory=FINE), rot) == "live"
    assert ov.health(sample(), rot) == "warn"
    assert ov.health(sample(memory=FINE, io_stall=38.2), rot) == "bad"
    assert ov.health(sample(memory=FINE, memory_stall=6.0), rot) == "warn"
    assert ov.health(sample(memory=FINE, gpu=None), rot) == "live"
    assert ov.health(sample(memory=FINE), None) == "bad"
    assert ov.health(sample(memory=FINE), ov.rotation(accounts(b={"limited_until": NOW + 9000}))) == "bad"


TOP_CPU = (ov.Group("alpha", 17, 12.04, 15246882406), ov.Group("beta", 9, 4.0, 1288490188))
TOP_RAM = (ov.Group("alpha", 17, 12.04, 15246882406), ov.Group("gamma", 31, 0.3, 6549825945),
           ov.Group("a-process-with-a-long-name", 1, 0.0, 314572800))
MACHINE = [
    ov.Rule(((2, "machine"),)),
    "CPU   59%  67°C  load 10.8 11.1 13.3",
    "RAM   86%  26.1 / 30.5 GB  stall 0.4%",
    "SWP   59%  16.6 / 28.0 GB",
    "GPU    1%  38°C  0.9 / 15.9 GB",
    "IO     3%  read 12.4 MB/s  write 47.9 MB/s",
    ov.Rule(((2, "by CPU"), (36, "by RAM"))),
]


def test_the_expanded_panel_has_the_machine_the_heaviest_processes_the_accounts_and_the_sessions():
    rows = ov.panel(sample(top_cpu=TOP_CPU, top_ram=TOP_RAM), ov.rotation(ACCOUNTS), NOW, "expanded")

    assert texts(rows) == MACHINE + [
        "alpha ×17                12.0%    alpha ×17              14.2 GB",
        "beta ×9                   4.0%    gamma ×31               6.1 GB",
        "                                  a-process-with-a-lon…   0.3 GB",
        ov.Rule(((2, "accounts"), (13, "5h"), (25, "week"), (40, "model"), (48, "token"), (55, "read"))),
        "  ● b         40% 18:53   55% sa 15:53   27%    17:53   3 min",
        "  ○ d         34% –      100% 16:53        –    –           –",
        "  ○ c        100% 17:53   16% th 15:53     –    17:23  22 min",
        "  × a          0% –      100% 00:13        –    16:43     1 h",
        "  HTTP 403 oauth_not_allowed_for_organization: OAu…  retry 16:13",
        ov.Rule(((2, "sessions"),)),
        "? four",
        "● one",
        "· 2 idle · 2 other",
    ]
    assert rows[1] == (ov.Cell("CPU  ", "mute"), ov.Cell(" 59%", "fg", 59), ov.Cell("  67°C", "fg"), ov.Cell("  load ", "mute"),
                       ov.Cell("10.8 11.1 13.3", "fg"))
    assert rows[2][:2] == (ov.Cell("RAM  ", "mute"), ov.Cell(" 86%", "warn", 86))
    assert rows[11] == (MARK["fg"], ov.Cell("● ", "ok"), ov.Cell("b        ", "fg"), ov.Cell(" 40%", "fg", 40), ov.Cell(" 18:53  ", "mute"),
                        ov.Cell(" 55%", "fg", 55), ov.Cell(" sa 15:53  ", "mute"), ov.Cell(" 27%", "fg", 27),
                        ov.Cell("    17:53   3 min", "mute"))
    assert rows[14][:3] == (MARK["mute"], ov.Cell("× ", "bad"), ov.Cell("a        ", "mute"))
    assert rows[15] == (ov.Cell("  ", "mute"), ov.Cell("HTTP 403 oauth_not_allowed_for_organization: OAu…", "mute"),
                        ov.Cell("  retry 16:13", "mute"))
    assert rows[17:19] == [(ov.Cell("? ", "warn"), ov.Cell("four", "fg")), (ov.Cell("● ", "live"), ov.Cell("one", "fg"))]


def test_the_expanded_panel_marks_what_is_full_and_what_stalls():
    rows = ov.panel(sample(cpu=93, memory_stall=14.6, io_stall=38.2), None, NOW, "expanded")
    assert (rows[1][1], rows[2][1], rows[2][-1], rows[5][1]) == (ov.Cell(" 93%", "bad", 93), ov.Cell(" 86%", "bad", 86),
                                                                ov.Cell("14.6%", "bad"), ov.Cell(" 38%", "bad", 38))


def test_the_expanded_panel_before_the_processes_the_gpu_and_the_cpu_temperature_are_read_and_without_the_watcher():
    assert texts(ov.panel(sample(gpu=None, cpu_temp=None), None, NOW, "expanded")) == [
        ov.Rule(((2, "machine"),)),
        "CPU   59%  –  load 10.8 11.1 13.3",
        "RAM   86%  26.1 / 30.5 GB  stall 0.4%",
        "SWP   59%  16.6 / 28.0 GB",
        "GPU    …",
        "IO     3%  read 12.4 MB/s  write 47.9 MB/s",
        ov.Rule(((2, "by CPU"), (36, "by RAM"))),
        "…",
        ov.Rule(()),
        "claude-rotate not responding",
    ]


def test_the_expanded_panel_on_the_first_pass_over_the_processes_has_the_ram_list_only():
    rows = ov.panel(sample(top_ram=TOP_RAM[:1]), None, NOW, "expanded")
    assert texts(rows)[7:9] == ["…                                 alpha ×17              14.2 GB", ov.Rule(())]


def test_the_expanded_panel_with_every_account_limited_and_no_session():
    doc = accounts(b={"limited_until": NOW + 9000},
                   a={"failed": {"since": NOW, "reason": "invalid_grant", "login": True, "retry": None}})
    doc["dirs"] = []
    rows = ov.panel(sample(), ov.rotation(doc), NOW, "expanded")
    assert rows[-3][:3] == (MARK["warn"], ov.Cell("! ", "warn"), ov.Cell("a        ", "warn"))
    assert rows[-2:] == [(ov.Cell("  ", "mute"), ov.Cell("login expired: invalid_grant", "mute")),
                         (ov.Cell("NO ACCOUNT until 16:53", "bad"),)]


def test_no_expanded_row_is_wider_than_64_characters():
    doc = accounts(b={"email": "an-extremely-long-account@x.com"})
    doc["dirs"] = [{"dir": "/home/u/.claude", "email": "b@x.com", "sessions": [
        {"pid": 1, "pane": None, "title": "T" * 100, "status": "waiting"}, {"pid": 2, "pane": None, "title": None, "status": "busy"},
        {"pid": 3, "pane": None, "title": "three", "status": "idle"}]}]
    rows = texts(ov.panel(sample(top_cpu=TOP_CPU, top_ram=TOP_RAM), ov.rotation(doc), NOW, "expanded"))

    assert max(len(row) for row in rows if not isinstance(row, ov.Rule)) == 64
    assert rows[10] == ov.Rule(((2, "accounts"), (15, "5h"), (27, "week"), (42, "model"), (50, "token"), (57, "read")))
    assert rows[11] == "  ● an-extrem…  40% 18:53   55% sa 15:53   27%    17:53   3 min"
    assert rows[14:16] == ["  × a            0% –      100% 00:13        –    16:43     1 h",
                           "  HTTP 403 oauth_not_allowed_for_organization: OAu…  retry 16:13"]
    assert rows[17:] == ["? " + "T" * 61 + "…", "● untitled", "· 1 idle"]


def test_how_long_ago_an_account_was_read():
    assert [ov.ago(NOW - s, NOW) for s in (0, 59, 190, 3599, 3600, 100000, 200000)] == ["0 min", "0 min", "3 min", "59 min", "1 h", "27 h",
                                                                                         "2 d"]
    assert ov.ago(None, NOW) == "–"


def test_the_normal_panel_is_the_default_size():
    rot = ov.rotation(ACCOUNTS)
    assert ov.panel(sample(), rot, NOW, "normal") == ov.panel(sample(), rot, NOW)
