import time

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
ACCOUNTS = {
    "now": NOW,
    "accounts": [
        {"email": "a@x.com", "state": "failed", "limited_until": None, "limits": [{"kind": "session", "percent": 100, "resets_at": NOW - 60}]},
        {"email": "b@x.com", "state": "active", "limited_until": None,
         "limits": [{"kind": "session", "percent": 40, "resets_at": RESET_5H},
                    {"kind": "weekly_all", "percent": 55, "resets_at": NOW + 4 * 86400},
                    {"kind": "weekly_scoped", "percent": 27, "resets_at": NOW + 4 * 86400}]},
        {"email": "c@x.com", "state": "limited", "limited_until": NOW + 7200,
         "limits": [{"kind": "session", "percent": 100, "resets_at": NOW + 7200},
                    {"kind": "weekly_all", "percent": 16, "resets_at": NOW + 2 * 86400}]},
        {"email": "d@x.com", "state": "limited", "limited_until": NOW + 3600,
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
                io_stall=2.6, read_rate=12_400_000.0, write_rate=47_900_000.0)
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


def test_rotation_keeps_every_usable_account_in_order_and_names_the_failed_ones():
    assert ov.rotation(ACCOUNTS) == ov.Rotation(
        accounts=(ov.Account("b", "active", 40, RESET_5H, 55, NOW + 4 * 86400),
                  ov.Account("c", "limited", 100, NOW + 7200, 16, NOW + 2 * 86400),
                  ov.Account("d", "limited", 34, None, 100, NOW + 3600)),
        out=("a",), stopped_until=None)


def test_rotation_with_every_account_limited_says_until_when_nothing_serves():
    got = ov.rotation(accounts(b={"limited_until": NOW + 9000}))
    assert (got.accounts[0].state, got.stopped_until) == ("stopped", NOW + 3600)


def test_rotation_with_nobody_logged_in_and_an_account_free_is_not_stopped():
    got = ov.rotation(accounts(b={"state": "available"}))
    assert (got.accounts[0].state, got.stopped_until) == ("available", None)


def test_panel_has_the_machine_a_rule_with_the_column_names_and_one_row_per_account():
    rows = ov.panel(sample(), ov.rotation(ACCOUNTS), NOW)
    assert texts(rows) == [
        "CPU 59 RAM 86 SWP 59 GPU  1 IO  3",
        ov.Rule(((4, "5h"), (16, "semana"))),
        "● b  40% 18:53   55% sá 15:53",
        "○ c 100% 17:53   16% ju 15:53",
        "○ d  34% –      100% 16:53",
        "× a",
    ]
    assert rows[0] == (ov.Cell("CPU", "mute"), ov.Cell(" 59", "fg", 59), ov.Cell(" RAM", "mute"), ov.Cell(" 86", "warn", 86),
                       ov.Cell(" SWP", "mute"), ov.Cell(" 59", "fg", 59), ov.Cell(" GPU", "mute"), ov.Cell("  1", "fg", 1),
                       ov.Cell(" IO", "mute"), ov.Cell("  3", "fg", 3))
    assert rows[2] == (ov.Cell("● ", "live"), ov.Cell("b ", "fg"), ov.Cell(" 40%", "fg", 40), ov.Cell(" 18:53  ", "mute"),
                       ov.Cell(" 55%", "fg", 55), ov.Cell(" sá 15:53", "mute"))
    assert rows[3][:3] == (ov.Cell("○ ", "mute"), ov.Cell("c ", "mute"), ov.Cell("100%", "bad", 100))
    assert rows[5] == (ov.Cell("× ", "bad"), ov.Cell("a", "mute"))


def test_panel_marks_what_is_full_and_a_memory_stall():
    row = ov.panel(sample(cpu=93, memory_stall=14.6, io_stall=38.2), None, NOW)[0]
    assert (row[1], row[3], row[9]) == (ov.Cell(" 93", "bad", 93), ov.Cell(" 86", "bad", 86), ov.Cell(" 38", "bad", 38))


def test_panel_before_the_first_gpu_reading():
    assert ov.panel(sample(gpu=None), None, NOW)[0][7] == ov.Cell("  …", "fg")


def test_panel_gives_a_free_account_a_green_dot_and_an_account_never_read_dashes():
    rows = ov.panel(sample(), ov.rotation(accounts(c={"state": "available", "limited_until": None, "limits": None})), NOW)
    assert rows[3] == (ov.Cell("● ", "ok"), ov.Cell("c ", "fg"), ov.Cell("   –", "mute"), ov.Cell(" –      ", "mute"),
                       ov.Cell("   –", "mute"), ov.Cell(" –", "mute"))


def test_panel_with_every_account_limited():
    doc = accounts(b={"limited_until": NOW + 9000, "limits": [{"kind": "session", "percent": 100, "resets_at": NOW + 9000},
                                                              {"kind": "weekly_all", "percent": 91, "resets_at": NOW + 86400}]})
    rows = ov.panel(sample(), ov.rotation(doc), NOW)
    assert rows[2] == (ov.Cell("● ", "bad"), ov.Cell("b ", "bad"), ov.Cell("100%", "bad", 100), ov.Cell(" 18:23  ", "mute"),
                       ov.Cell(" 91%", "bad", 91), ov.Cell(" mi 15:53", "mute"))
    assert rows[5:] == [(ov.Cell("SIN CUENTA hasta 16:53", "bad"),), (ov.Cell("× ", "bad"), ov.Cell("a", "mute"))]


def test_panel_when_the_watcher_does_not_answer():
    assert texts(ov.panel(sample(), None, NOW)) == ["CPU 59 RAM 86 SWP 59 GPU  1 IO  3", ov.Rule(()),
                                                    "claude-rotate no responde"]


def test_a_reset_time_already_past_shows_as_a_dash():
    assert (ov.when(NOW - 60, NOW), ov.when(None, NOW), ov.when(NOW + 86399, NOW)) == ("–", "–", "15:53")


def test_meter_gives_the_use_since_the_reading_before(tmp_path):
    (tmp_path / "pressure").mkdir()
    for name, text in (("stat", STAT_A), ("diskstats", DISKSTATS), ("meminfo", MEMINFO), ("pressure/cpu", PRESSURE_CPU),
                       ("pressure/memory", "some avg10=0.40 avg60=0.24 avg300=0.40 total=885546946\n"),
                       ("pressure/io", "some avg10=2.60 avg60=0.25 avg300=0.59 total=6013310100\n")):
        (tmp_path / name).write_text(text)
    ticks = iter([100.0, 102.0])
    meter = ov.Meter(tmp_path, lambda: next(ticks))
    (tmp_path / "stat").write_text(STAT_B)
    (tmp_path / "diskstats").write_text(DISKSTATS.replace("5653886755", "5653935193").replace("3837309755", "3837496865"))
    assert meter.read(ov.gpu("1, 945, 16303, 38")) == sample(read_rate=48438 * 512 / 2, write_rate=187110 * 512 / 2)
