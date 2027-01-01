#!/usr/bin/python3
"""claude-rotate-overlay: a panel, always on top, with this machine's load, the Claude accounts and those of other LLM
providers. It has three sizes and can be dragged anywhere on the screen."""
import argparse
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional

ACCOUNTS_URL = "http://127.0.0.1:8790/api/accounts"
LAYOUT_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "claude-rotate" / "overlay.json"
PROVIDERS_PATH = LAYOUT_PATH.with_name("providers.json")
SAMPLE_MS = 2000
ACCOUNTS_MS = 5000
ACCOUNTS_TIMEOUT_MS = 4000
DISK = re.compile(r"(nvme\d+n\d+|sd[a-z]+|vd[a-z]+|mmcblk\d+)")
SECTOR = 512
PAGE = os.sysconf("SC_PAGE_SIZE")
TICK = os.sysconf("SC_CLK_TCK")
CPU_CHIPS = ("k10temp", "coretemp", "zenpower")
USE_LEVELS = (75, 90)
MEMORY_STALL_LEVELS = (5, 10)
IO_STALL_LEVELS = (15, 30)
LEVELS = ("fg", "warn", "bad")
DAYS = ("mo", "tu", "we", "th", "fr", "sa", "su")
DOTS = {"active": ("● ", "ok", "fg"), "stopped": ("● ", "bad", "bad"), "available": ("● ", "live", "fg"),
        "limited": ("○ ", "mute", "mute"), "failed": ("× ", "bad", "mute"), "expired": ("! ", "warn", "warn")}
GPU_QUERY = ["--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits", "-l", "2"]
CORNERS = ("bottom-right", "bottom-left", "top-right", "top-left")
MODES = ("collapsed", "normal", "expanded")
DRAG = 4
TOP = 4
WIDE = 64
NAME_WIDE = (8, 10)
PROCESS_WIDE = (21, 9)
PROVIDER_EVERY = 300
PROVIDER_TIMEOUT = 30
ICONS = {
    "claude": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="m4.714 15.956 4.718-2.648.079-.23-.08-.12'
              '8h-.23l-.79-.048-2.695-.073-2.337-.097-2.265-.122-.57-.121-.535-.704.055-.353.48-.321.685.06 1.518.104 2.277.1'
              '57 1.651.098 2.447.255h.389l.054-.158-.133-.097-.103-.098-2.356-1.596-2.55-1.688-1.336-.972-.722-.491L2 6.223l'
              '-.158-1.008.656-.722.88.06.224.061.893.686 1.906 1.476 2.49 1.833.364.304.146-.104.018-.072-.164-.274-1.354-2.'
              '446-1.445-2.49-.644-1.032-.17-.619a3 3 0 0 1-.103-.729L6.287.133 6.7 0l.995.134.42.364.619 1.415L9.735 4.14l1.'
              '555 3.03.455.898.243.832.09.255h.159V9.01l.127-1.706.237-2.095.23-2.695.08-.76.376-.91.747-.492.583.28.48.685-'
              '.067.444-.286 1.851-.558 2.903-.365 1.942h.213l.243-.242.983-1.306 1.652-2.064.728-.82.85-.904.547-.431h1.032l'
              '.759 1.129-.34 1.166-1.063 1.347-.88 1.142-1.263 1.7-.79 1.36.074.11.188-.02 2.853-.606 1.542-.28 1.84-.315.83'
              '2.388.09.395-.327.807-1.967.486-2.307.462-3.436.813-.043.03.049.061 1.548.146.662.036h1.62l3.018.225.79.522.47'
              '3.638-.08.485-1.213.62-1.64-.389-3.825-.91-1.31-.329h-.183v.11l1.093 1.068 2.003 1.81 2.508 2.33.127.578-.321.'
              '455-.34-.049-2.204-1.657-.85-.747-1.925-1.62h-.127v.17l.443.649 2.343 3.521.122 1.08-.17.353-.607.213-.668-.12'
              '2-1.372-1.924-1.415-2.168-1.141-1.943-.14.08-.674 7.254-.316.37-.728.28-.607-.461-.322-.747.322-1.476.388-1.92'
              '4.316-1.53.285-1.9.17-.632-.012-.042-.14.018-1.432 1.967-2.18 2.945-1.724 1.845-.413.164-.716-.37.066-.662.401'
              '-.589 2.386-3.036 1.439-1.882.929-1.086-.006-.158h-.055L4.138 18.56l-1.13.146-.485-.456.06-.746.231-.243 1.907'
              '-1.312Z"/></svg>',
    "agy": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M21.751 22.607c1.34 1.005 3.35.335 1.508-'
           '1.508C17.73 15.74 18.904 1 12.037 1 5.17 1 6.342 15.74.815 21.1c-2.01 2.009.167 2.511 1.507 1.506 5.192-3.517 '
           '4.857-9.714 9.715-9.714 4.857 0 4.522 6.197 9.714 9.715z"/></svg>'}


class Cpu(NamedTuple):
    busy: int
    total: int


class Memory(NamedTuple):
    ram_used: int
    ram_total: int
    swap_used: int
    swap_total: int


class Disk(NamedTuple):
    read: int
    written: int


class Gpu(NamedTuple):
    percent: int
    memory_used: int
    memory_total: int
    temperature: int


class Proc(NamedTuple):
    name: str
    ticks: int
    pages: int


class Group(NamedTuple):
    name: str
    count: int
    cpu: Optional[float]
    rss: int


class Sample(NamedTuple):
    cpu: int
    cpu_stall: float
    memory: Memory
    memory_stall: float
    gpu: Optional[Gpu]
    io_stall: float
    read_rate: float
    write_rate: float
    load: tuple
    cpu_temp: Optional[int]
    top_cpu: Optional[tuple]
    top_ram: Optional[tuple]


class Account(NamedTuple):
    name: str
    state: str
    session: Optional[int]
    session_resets: Optional[float]
    weekly: Optional[int]
    weekly_resets: Optional[float]
    scoped: Optional[int]
    token_expires: Optional[float]
    read_at: Optional[float]


class Failed(NamedTuple):
    account: Account
    reason: str
    retry: Optional[float]


class Session(NamedTuple):
    title: Optional[str]
    status: Optional[str]


class Rotation(NamedTuple):
    accounts: tuple
    stopped_until: Optional[float]
    failed: tuple
    sessions: tuple
    refreshing: bool = False


class Cell(NamedTuple):
    text: str
    tone: str
    meter: Optional[int] = None
    icon: Optional[str] = None


class Rule(NamedTuple):
    labels: tuple


class Provider(NamedTuple):
    name: str
    icon: str
    command: tuple
    env: tuple
    every: float
    format: str


class Quota(NamedTuple):
    provider: Provider
    account: Account
    error: Optional[str]


class Spot(NamedTuple):
    corner: str
    x: int
    y: int


class Layout(NamedTuple):
    mode: str
    spot: Spot


SPOT = Spot("bottom-right", 16, 72)
LAYOUT = Layout("normal", SPOT)


def percent(part: float, whole: float) -> int:
    return round(100 * part / whole) if whole else 0


def cpu_times(stat: str) -> Cpu:
    """Busy and total jiffies from the first line of /proc/stat; idle and iowait are not busy."""
    user, nice, system, idle, iowait, irq, softirq, steal = (int(v) for v in stat.split("\n", 1)[0].split()[1:9])
    busy = user + nice + system + irq + softirq + steal
    return Cpu(busy, busy + idle + iowait)


def cpu_percent(prev: Cpu, cur: Cpu) -> int:
    return percent(cur.busy - prev.busy, cur.total - prev.total)


def cpu_count(stat: str) -> int:
    return len(re.findall(r"^cpu\d+ ", stat, re.M))


def memory(meminfo: str) -> Memory:
    """RAM and swap in kB from /proc/meminfo; RAM in use is what is not available."""
    kb = {name: int(rest.split()[0]) for name, rest in (line.split(":") for line in meminfo.splitlines())}
    return Memory(kb["MemTotal"] - kb["MemAvailable"], kb["MemTotal"], kb["SwapTotal"] - kb["SwapFree"], kb["SwapTotal"])


def disk_bytes(diskstats: str) -> Disk:
    """Bytes read and written since boot by the whole disks of /proc/diskstats (no partitions, loop, dm or zram)."""
    disks = [f for f in (line.split() for line in diskstats.splitlines()) if DISK.fullmatch(f[2])]
    return Disk(sum(int(f[5]) for f in disks) * SECTOR, sum(int(f[9]) for f in disks) * SECTOR)


def pressure(text: str) -> float:
    """Percent of the last 10 s in which some task waited, from a /proc/pressure file."""
    return float(re.search(r"some avg10=([\d.]+)", text).group(1))


def load(text: str) -> tuple:
    """The 1, 5 and 15 minute load averages of /proc/loadavg."""
    return tuple(float(v) for v in text.split()[:3])


def cpu_temperature(root: Path) -> Optional[int]:
    """The CPU's temperature in °C from the hwmon chip under root (/sys) named as a CPU sensor; None without one."""
    for chip in sorted((root / "class" / "hwmon").glob("hwmon*")):
        if (chip / "name").read_text().strip() in CPU_CHIPS:
            return round(int((chip / "temp1_input").read_text()) / 1000)
    return None


def gpu(line: str) -> Gpu:
    """One line of nvidia-smi's GPU_QUERY: use in percent, memory used and total in MiB, temperature in °C."""
    return Gpu(*(int(v) for v in line.split(",")))


def process(stat: str) -> Proc:
    """A /proc/<pid>/stat: the name (it may hold spaces and parentheses), user plus system ticks and resident pages."""
    fields = stat[stat.rindex(")") + 2:].split()
    return Proc(stat[stat.index("(") + 1:stat.rindex(")")], int(fields[11]) + int(fields[12]), int(fields[21]))


def top(procs: dict, before: Optional[dict], seconds: float, cpus: int) -> tuple:
    """The TOP groups of same-named processes by CPU and by resident memory, from {pid: Proc}. A group's CPU is the
    percent of the whole machine its pids spent since before ({pid: ticks} of the previous pass, seconds ago); a pid
    that is new counts all its ticks. Without a previous pass there is no CPU list and no CPU figure."""
    count, held, spent = {}, {}, {}
    for pid, p in procs.items():
        count[p.name] = count.get(p.name, 0) + 1
        held[p.name] = held.get(p.name, 0) + p.pages * PAGE
        if before is not None:
            earlier = before.get(pid, 0)
            spent[p.name] = spent.get(p.name, 0) + p.ticks - (earlier if earlier <= p.ticks else 0)
    whole = seconds * TICK * cpus
    groups = [Group(name, count[name], None if before is None else 100 * spent[name] / whole, held[name]) for name in count]
    by_ram = tuple(sorted(groups, key=lambda g: (-g.rss, g.name))[:TOP])
    return (None if before is None else tuple(sorted(groups, key=lambda g: (-g.cpu, g.name))[:TOP])), by_ram


def short(email: str) -> str:
    return email.split("@")[0]


def account(a: dict) -> Account:
    """One account of /api/accounts; a serving account whose limit is reached is "stopped", a failed one whose login
    expired is "expired"."""
    limits = {lim["kind"]: lim for lim in a["limits"] or []}
    session, weekly = limits.get("session", {}), limits.get("weekly_all", {})
    state = ("stopped" if a["state"] == "active" and a["limited_until"]
             else "expired" if a["state"] == "failed" and a["failed"]["login"] else a["state"])
    return Account(short(a["email"]), state, session.get("percent"), session.get("resets_at"), weekly.get("percent"),
                   weekly.get("resets_at"), limits.get("weekly_scoped", {}).get("percent"), a["token_expires"], a["read_at"])


def rotation(doc: dict) -> Rotation:
    """What the panel shows of the watcher's /api/accounts answer: every account that is not failed, in rotation order,
    the failed ones with their last reading, reason and next try, until when nothing serves when every account is
    limited, and the sessions of every config dir."""
    usable = [a for a in doc["accounts"] if a["state"] != "failed"]
    failed = [a for a in doc["accounts"] if a["state"] == "failed"]
    serving = any(a["state"] == "available" or a["state"] == "active" and not a["limited_until"] for a in usable)
    waits = [a["limited_until"] for a in usable if a["limited_until"]]
    return Rotation(
        accounts=tuple(account(a) for a in usable),
        stopped_until=None if serving or not waits else min(waits),
        failed=tuple(Failed(account(a), a["failed"]["reason"], a["failed"]["retry"]) for a in failed),
        sessions=tuple(Session(s["title"], s["status"]) for d in doc["dirs"] for s in d["sessions"]),
        refreshing=doc["refreshing"])


def level(value: float, levels: tuple) -> str:
    warn, bad = levels
    return "bad" if value >= bad else "warn" if value >= warn else "fg"


def clock(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def when(ts: Optional[float], now: float) -> str:
    """A reset time: the hour within a day, the weekday and hour beyond it, a dash when there is none ahead."""
    if not ts or ts <= now:
        return "–"
    return clock(ts) if ts - now < 86400 else f"{DAYS[time.localtime(ts).tm_wday]} {clock(ts)}"


def ago(ts: Optional[float], now: float) -> str:
    """How long ago ts was: minutes within the hour, hours within two days, days beyond; a dash when never."""
    if ts is None:
        return "–"
    minutes = int(now - ts) // 60
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h" if minutes < 2880 else f"{minutes // 1440} d"


def cut(text: str, wide: int) -> str:
    return text if len(text) <= wide else text[:wide - 1] + "…"


def used(value: Optional[int]) -> Cell:
    return Cell("   –", "mute") if value is None else Cell(f"{value:>3}%", level(value, USE_LEVELS), value)


def marks(sample: Sample) -> list:
    """(label, percent, tone) of CPU, RAM and swap in use, GPU use and the IO stall. RAM also turns on memory stall; the
    GPU's percent is None before its first reading."""
    m, g = sample.memory, sample.gpu
    ram, swap = percent(m.ram_used, m.ram_total), percent(m.swap_used, m.swap_total)
    return [
        ("CPU", sample.cpu, level(sample.cpu, USE_LEVELS)),
        ("RAM", ram, max(level(ram, USE_LEVELS), level(sample.memory_stall, MEMORY_STALL_LEVELS), key=LEVELS.index)),
        ("SWP", swap, level(swap, USE_LEVELS)),
        ("GPU", None if g is None else g.percent, "fg" if g is None else level(g.percent, USE_LEVELS)),
        ("IO", round(sample.io_stall), level(sample.io_stall, IO_STALL_LEVELS)),
    ]


def machine(sample: Sample) -> tuple:
    """One row: CPU, RAM and swap in use, GPU use and the IO stall, each in percent with its meter."""
    return tuple(c for i, (label, value, tone) in enumerate(marks(sample))
                 for c in (Cell((" " if i else "") + label, "mute"), Cell(f"{'…' if value is None else value:>3}", tone, value)))


def health(sample: Sample, rot: Optional[Rotation]) -> str:
    """The tone of the collapsed dot: bad without the watcher or without an account that serves, else the worst tone of
    the machine's numbers, live when none is over its level."""
    if rot is None or rot.stopped_until:
        return "bad"
    worst = max((tone for _, _, tone in marks(sample)), key=LEVELS.index)
    return "live" if worst == "fg" else worst


def machine_detail(sample: Sample) -> list:
    """One row each for CPU, RAM, swap, GPU and IO: the percent with its meter, then temperature and load, GB in use
    and the memory stall, the GPU's temperature and memory, and what the disks read and write."""
    m, g = sample.memory, sample.gpu
    cpu, ram, swap, graphics, io = (
        (Cell(label.ljust(5), "mute"), Cell("  …", tone) if value is None else Cell(f"{value:>3}%", tone, value))
        for label, value, tone in marks(sample))
    rows = [
        cpu + (Cell("  –" if sample.cpu_temp is None else f"  {sample.cpu_temp}°C", "fg"), Cell("  load ", "mute"),
               Cell(" ".join(f"{v:.1f}" for v in sample.load), "fg")),
        ram + (Cell(f"  {m.ram_used / 2**20:.1f} / {m.ram_total / 2**20:.1f} GB", "fg"), Cell("  stall ", "mute"),
               Cell(f"{sample.memory_stall:.1f}%", level(sample.memory_stall, MEMORY_STALL_LEVELS))),
        swap + (Cell(f"  {m.swap_used / 2**20:.1f} / {m.swap_total / 2**20:.1f} GB", "fg"),),
        graphics + (() if g is None else (
            Cell(f"  {g.temperature}°C  {g.memory_used / 2**10:.1f} / {g.memory_total / 2**10:.1f} GB", "fg"),)),
        io + (Cell("  read ", "mute"), Cell(f"{sample.read_rate / 1e6:.1f} MB/s", "fg"), Cell("  write ", "mute"),
              Cell(f"{sample.write_rate / 1e6:.1f} MB/s", "fg")),
    ]
    return [Rule(((2, "machine"),))] + rows


def heaviest(sample: Sample) -> list:
    """The process groups that use most CPU, beside the ones that hold most RAM; an ellipsis for a list not read yet."""
    name_wide, value_wide = PROCESS_WIDE
    rule = Rule(((2, "by CPU"), (name_wide + value_wide + 6, "by RAM")))
    if sample.top_ram is None:
        return [rule, (Cell("…", "mute"),)]

    def side(group: Optional[Group], value: str) -> tuple:
        if group is None:
            return (Cell(" " * (name_wide + value_wide), "fg"),)
        name = group.name if group.count == 1 else f"{group.name} ×{group.count}"
        return Cell(cut(name, name_wide).ljust(name_wide), "fg"), Cell(value.rjust(value_wide), "fg")

    by_cpu = () if sample.top_cpu is None else sample.top_cpu
    rows = []
    for i in range(max(len(by_cpu), len(sample.top_ram))):
        a, b = (by_cpu[i] if i < len(by_cpu) else None), (sample.top_ram[i] if i < len(sample.top_ram) else None)
        left = side(a, "" if a is None else f"{a.cpu:.1f}%")
        if sample.top_cpu is None and i == 0:
            left = (Cell("…".ljust(name_wide + value_wide), "mute"),)
        rows.append(left + (Cell("    ", "fg"),) + side(b, "" if b is None else f"{b.rss / 2**30:.1f} GB"))
    return [rule] + [strip(row) for row in rows]


def strip(row: tuple) -> tuple:
    """row without the blank cells at its end."""
    while row and not row[-1].text.strip():
        row = row[:-1]
    return row


def account_row(a: Account, icon: str, wide: int, now: float, detail: bool) -> tuple:
    """One account's row: its provider's icon, its dot and name, its 5-hour and weekly use and when each resets; with
    detail also the model's weekly use, when the token expires and how long ago the account was read."""
    dot, dot_tone, name_tone = DOTS[a.state]
    row = (Cell("  ", name_tone, icon=icon), Cell(dot, dot_tone), Cell(f"{cut(a.name, wide).ljust(wide)} ", name_tone),
           used(a.session), Cell(f" {when(a.session_resets, now).ljust(5)}  ", "mute"), used(a.weekly))
    if not detail:
        return row + (Cell(f" {when(a.weekly_resets, now)}", "mute"),)
    token = "–" if a.token_expires is None else clock(a.token_expires)
    return row + (Cell(f" {when(a.weekly_resets, now).ljust(8)}  ", "mute"), used(a.scoped),
                  Cell(f"    {token.ljust(5)}  {ago(a.read_at, now).rjust(6)}", "mute"))


def renews(a: Account, now: float) -> tuple:
    """When the account's quota renews, by both windows: the weekly reset when the week is used up, else the 5-hour
    reset, then the weekly reset; 0 for a window with no reset ahead, so a fresh window comes first."""
    ahead = lambda ts: ts if ts and ts > now else 0  # noqa: E731
    first = a.weekly_resets if (a.weekly or 0) >= 100 else a.session_resets
    return ahead(first), ahead(a.weekly_resets)


def account_rows(rot: Optional[Rotation], quotas: tuple, now: float, detail: bool) -> list:
    """The Rule naming the columns and one row per account, the Claude ones and the other providers', with its 5-hour and
    weekly use and when each resets, failed Claude ones included with their last reading (the limits belong to the
    email, with or without a licence): the active accounts first, then the rest by when their quota renews, soonest
    first, and last the providers' without a reading. With detail a row also has the model's weekly use, when the token
    expires and how long ago the account was read, and every failed account has a second row with its error and next try."""
    claude = [] if rot is None else [(a, "claude", None, None) for a in rot.accounts] + [
        (f.account, "claude", f"login expired: {f.reason}" if f.account.state == "expired" else f.reason, f.retry)
        for f in rot.failed]
    read = [q for q in quotas if q.error is None and q.account.read_at is not None]
    unread = [q for q in quotas if q not in read]
    shown = sorted(claude + [(q.account, q.provider.icon, None, None) for q in read],
                   key=lambda row: (row[0].state not in ("active", "stopped"), renews(row[0], now)))
    shown += [(q.account, q.provider.icon, q.error, None) for q in unread]
    wide = min(max((len(a.name) for a, *_ in shown), default=0), NAME_WIDE[1])
    if detail:
        wide = max(wide, NAME_WIDE[0])
    labels = ((wide + 5, "5h"), (wide + 17, "week")) if shown else ()
    if detail and labels:
        labels = ((2, "accounts"),) + labels + ((wide + 32, "model"), (wide + 40, "token"), (wide + 47, "read"))
    rows = [Rule(labels)]
    for a, icon, error, retry in shown:
        rows.append(account_row(a, icon, wide, now, detail))
        if error and detail:
            tail = f"  retry {clock(retry)}" if retry else ""
            room = WIDE - 2 - len(tail)
            reason = cut(error, room)
            rows.append((Cell("  ", "mute"),)
                        + ((Cell(reason.ljust(room), "mute"), Cell(tail, "mute")) if tail else (Cell(reason, "mute"),)))
    return rows


def session_rows(sessions: tuple) -> list:
    """The sessions waiting for the operator and the ones working, by title, then how many are idle and how many are
    in any other state; nothing without sessions."""
    if not sessions:
        return []
    rows = [Rule(((2, "sessions"),))]
    for status, dot, tone in (("waiting", "? ", "warn"), ("busy", "● ", "live")):
        rows += [(Cell(dot, tone), Cell(cut(s.title or "untitled", WIDE - 2), "fg")) for s in sessions if s.status == status]
    idle = sum(s.status == "idle" for s in sessions)
    other = sum(s.status not in ("waiting", "busy", "idle") for s in sessions)
    parts = [f"{n} {what}" for n, what in ((idle, "idle"), (other, "other")) if n]
    return rows + ([(Cell("· ", "mute"), Cell(" · ".join(parts), "mute"))] if parts else [])


def panel(sample: Sample, rot: Optional[Rotation], now: float, mode: str = "normal", quotas: tuple = (),
          problem: Optional[str] = None) -> list:
    """The panel's rows (rot is None when the watcher did not answer; quotas are the other providers' accounts and problem
    what is wrong with their file). Normal: the machine, a Rule naming the columns and one row of cells per account,
    failed ones included, with its 5-hour and weekly use and when each resets. Expanded: the machine in detail, the
    heaviest processes, the accounts in detail and the sessions."""
    detail = mode == "expanded"
    rows = machine_detail(sample) + heaviest(sample) if detail else [machine(sample)]
    rows += account_rows(rot, quotas, now, detail)
    if problem:
        rows.append((Cell(cut(problem, WIDE), "bad"),))
    if rot is None:
        return rows + [(Cell("claude-rotate not responding", "bad"),)]
    stopped = [(Cell(f"NO ACCOUNT until {clock(rot.stopped_until)}", "bad"),)] if rot.stopped_until else []
    return rows + stopped + (session_rows(rot.sessions) if detail else [])


def inside(x: int, y: int, size: tuple, screen: tuple) -> tuple:
    """(x, y) moved so that a window of size (wide, high) there lies within screen (left, top, wide, high)."""
    (wide, high), (left, top, across, down) = size, screen
    return max(left, min(x, left + across - wide)), max(top, min(y, top + down - high))


def place(spot: Spot, size: tuple, screen: tuple) -> tuple:
    """The top-left corner of a window of size (wide, high) at spot, its margins counted from a corner of screen
    (left, top, wide, high), and always within the screen."""
    (wide, high), (left, top, across, down) = size, screen
    x = left + spot.x if spot.corner.endswith("left") else left + across - spot.x - wide
    y = top + spot.y if spot.corner.startswith("top") else top + down - spot.y - high
    return inside(x, y, size, screen)


def spot_at(corner: str, x: int, y: int, size: tuple, screen: tuple) -> Spot:
    """The Spot of a window of size at (x, y) measured from corner of screen."""
    (wide, high), (left, top, across, down) = size, screen
    return Spot(corner, x - left if corner.endswith("left") else left + across - x - wide,
                y - top if corner.startswith("top") else top + down - y - high)


def dock(x: int, y: int, size: tuple, screen: tuple) -> Spot:
    """The Spot of a window of size at (x, y) from the corner of screen nearest to its centre."""
    (wide, high), (left, top, across, down) = size, screen
    east, south = x + wide / 2 >= left + across / 2, y + high / 2 >= top + down / 2
    return spot_at(f"{'bottom' if south else 'top'}-{'right' if east else 'left'}", x, y, size, screen)


def dragged(start: tuple, now: tuple) -> bool:
    """Whether the pointer went far enough from where it was pressed to mean a drag and not a click."""
    return abs(now[0] - start[0]) + abs(now[1] - start[1]) > DRAG


def after(mode: str, button: Optional[str]) -> str:
    """The size after a click on the collapse or the toggle button, or (button None) on the panel itself, which only
    opens the collapsed dot."""
    if button == "collapse":
        return "collapsed"
    if button == "toggle":
        return "expanded" if mode == "normal" else "normal"
    return "normal" if mode == "collapsed" else mode


def load_layout(path: Path) -> Layout:
    """The size and spot saved at path; the normal size at the default spot when nothing was saved yet."""
    if not path.exists():
        return LAYOUT
    doc = json.loads(path.read_text())
    return Layout(MODES[MODES.index(doc["mode"])], Spot(CORNERS[CORNERS.index(doc["corner"])], int(doc["x"]), int(doc["y"])))


def save_layout(path: Path, layout: Layout) -> None:
    """Write layout at path in one step, so a reader never sees half a file; the file is the owner's alone."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".tmp")
    partial.touch(mode=0o600)
    partial.write_text(json.dumps({"mode": layout.mode, "corner": layout.spot.corner, "x": layout.spot.x, "y": layout.spot.y}))
    os.replace(partial, path)


def plain(text: str) -> str:
    """text on one line, without control characters."""
    return "".join(c for c in " ".join(text.split()) if c.isprintable())


def provider(entry: dict) -> Provider:
    """One entry of the providers file; ValueError, which never holds a value of env, when it is not valid."""
    if not isinstance(entry, dict):
        raise ValueError("an entry is not an object")
    unknown = sorted(entry.keys() - set(Provider._fields))
    if unknown:
        raise ValueError(f"unknown field {unknown[0]}")
    name, icon, command = entry.get("name"), entry.get("icon"), entry.get("command")
    env, every, form = entry.get("env", {}), entry.get("every", PROVIDER_EVERY), entry.get("format")
    for field, valid in (("name", isinstance(name, str) and plain(name)), ("icon", isinstance(icon, str) and icon),
                         ("command", isinstance(command, list) and command and all(isinstance(c, str) for c in command)),
                         ("env", isinstance(env, dict) and all(isinstance(v, str) for v in env.values())),
                         ("every", type(every) in (int, float) and every > 0),
                         ("format", isinstance(form, str) and form in FORMATS)):
        if not valid:
            raise ValueError(f"wrong or missing {field}")
    return Provider(plain(name), icon, tuple(command), tuple(sorted(env.items())), every, form)


def load_providers(path: Path) -> tuple:
    """Every Provider of the file at path, none without a file; ValueError when others may read it or it is not valid."""
    if not path.exists():
        return ()
    with path.open() as file:
        if os.fstat(file.fileno()).st_mode & 0o077:
            raise ValueError("not private, chmod 600 it")
        try:
            doc = json.load(file)
            if not isinstance(doc, dict) or not isinstance(doc.get("providers"), list):
                raise ValueError("no list of providers")
            return tuple(provider(entry) for entry in doc["providers"])
        except ValueError as e:
            raise ValueError(f"not valid, {e}") from None


def reset_time(value) -> Optional[float]:
    """Epoch seconds from epoch seconds or ISO 8601; None for None."""
    if value is None:
        return None
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    return datetime.fromtimestamp(value, timezone.utc).timestamp()


def quota_account(name: str, doc: dict, now: float) -> Account:
    """The account called name from the "quota" format, read at now; limited when one of its windows is used up."""
    windows = {"5h": (None, None), "weekly": (None, None)}
    for w in doc["windows"]:
        value = None if w["used"] is None else round(w["used"])
        if w["window"] not in windows or value is not None and not 0 <= value <= 100:
            raise ValueError(f"window {w['window']} with {w['used']} used")
        windows[w["window"]] = value, reset_time(w.get("resets_at"))
    (session, session_resets), (weekly, weekly_resets) = windows["5h"], windows["weekly"]
    state = "limited" if 100 in (session, weekly) else "available"
    return Account(name, state, session, session_resets, weekly, weekly_resets, None, None, now)


def agy_account(name: str, doc: dict, now: float) -> Account:
    """The account called name from `agy usage --json`: its Gemini models, agy's own quota, and not the separate one
    of its Claude and GPT models. A disabled window has no use and no reset."""
    def window(b: dict) -> dict:
        if b.get("disabled"):
            return {"window": b["window"], "used": None}
        return {"window": b["window"], "used": (1 - b["remaining_fraction"]) * 100, "resets_at": b.get("reset_time")}

    gemini = [g["buckets"] for g in doc["command"]["data"]["groups"] if g["buckets"][0]["id"].startswith("gemini")][0]
    return quota_account(name, {"windows": [window(b) for b in gemini]}, now)


FORMATS = {"agy": agy_account, "quota": quota_account}


def failed_quota(last: Quota, error: str) -> Quota:
    """last as a failed account without numbers, and the error without any value of the provider's env."""
    for value in sorted((v for _, v in last.provider.env if v), key=len, reverse=True):
        error = error.replace(value, "***")
    return last._replace(error=plain(error), account=last.account._replace(
        state="failed", session=None, session_resets=None, weekly=None, weekly_resets=None))


def read_quota(last: Quota) -> Quota:
    """Run the provider's command and give its quota now; last without its numbers, and the error, when it fails."""
    p = last.provider
    try:
        with subprocess.Popen(p.command, env={**os.environ, **dict(p.env)}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as run:
            try:
                out, err = run.communicate(timeout=PROVIDER_TIMEOUT)
            except subprocess.TimeoutExpired:
                os.killpg(run.pid, signal.SIGKILL)
                return failed_quota(last, f"no answer in {PROVIDER_TIMEOUT} s")
    except (OSError, ValueError) as e:
        return failed_quota(last, str(e))
    if run.returncode:
        said = err.decode(errors="replace").strip().splitlines()
        return failed_quota(last, f"exit {run.returncode}" + (f": {said[-1]}" if said else ""))
    try:
        return Quota(p, FORMATS[p.format](p.name, json.loads(out), time.time()), None)
    except (ValueError, LookupError, TypeError, AttributeError, OverflowError, OSError) as e:
        return failed_quota(last, f"unexpected output, {type(e).__name__}: {e}")


class Providers:
    """The providers of the file at path and the last quota of each. poll() says which ones to read now and done() takes
    what was read; neither runs a command."""

    def __init__(self, path: Path):
        self.path, self.problem, self.quotas, self.due, self.running = path, None, {}, {}, set()

    def poll(self, now: float) -> list:
        """Read the file again and give the last Quota of every provider whose turn it is and that is not being read."""
        try:
            listed, self.problem = load_providers(self.path), None
        except (OSError, ValueError) as e:
            listed, self.problem = (), f"{self.path.name}: {e}"
        self.quotas = {p: self.quotas.get(p) or Quota(p, Account(p.name, "available", *[None] * 7), None) for p in listed}
        self.due = {p: self.due.get(p, now) for p in listed}
        turn = [p for p in self.quotas if self.due[p] <= now and p not in self.running]
        self.due.update({p: now + p.every for p in turn})
        self.running.update(turn)
        return [self.quotas[p] for p in turn]

    def refresh(self) -> None:
        """Make every provider due at the next poll."""
        self.due = dict.fromkeys(self.due, 0)

    def done(self, quota: Quota) -> None:
        """Keep quota, unless its provider left the file meanwhile."""
        self.running.discard(quota.provider)
        if quota.provider in self.quotas:
            self.quotas[quota.provider] = quota


class Meter:
    """Reads this machine's counters under root (/proc) and sys_root (/sys); read() gives the use since the reading before
    it."""

    def __init__(self, root: Path = Path("/proc"), clock=time.monotonic, sys_root: Path = Path("/sys")):
        self.root, self.clock, self.sys_root = root, clock, sys_root
        self.cpus = cpu_count(self.text("stat"))
        self.last = self.counters()
        self.ticks = None

    def text(self, name: str) -> str:
        return (self.root / name).read_text()

    def counters(self) -> tuple:
        return cpu_times(self.text("stat")), disk_bytes(self.text("diskstats")), self.clock()

    def processes(self) -> dict:
        """{pid: Proc} of every process; one that ends while it is being read is left out."""
        found = {}
        for entry in self.root.iterdir():
            if entry.name.isdigit():
                try:
                    found[int(entry.name)] = process((entry / "stat").read_text())
                except (FileNotFoundError, ProcessLookupError):
                    continue
        return found

    def read(self, gpu_now: Optional[Gpu], processes: bool = False) -> Sample:
        """The use since the last read. The process lists are read only when processes is set, and the pass before is
        forgotten when it is not, so the first pass after it has no CPU figures."""
        (cpu0, disk0, t0), (cpu1, disk1, t1) = self.last, self.counters()
        self.last = cpu1, disk1, t1
        top_cpu, top_ram, found = None, None, self.processes() if processes else None
        if found is not None:
            top_cpu, top_ram = top(found, self.ticks, t1 - t0, self.cpus)
        self.ticks = None if found is None else {pid: p.ticks for pid, p in found.items()}
        return Sample(
            cpu=cpu_percent(cpu0, cpu1), cpu_stall=pressure(self.text("pressure/cpu")),
            memory=memory(self.text("meminfo")), memory_stall=pressure(self.text("pressure/memory")), gpu=gpu_now,
            io_stall=pressure(self.text("pressure/io")),
            read_rate=(disk1.read - disk0.read) / (t1 - t0), write_rate=(disk1.written - disk0.written) / (t1 - t0),
            load=load(self.text("loadavg")), cpu_temp=cpu_temperature(self.sys_root), top_cpu=top_cpu, top_ram=top_ram)


def run(url: str, layout_path: Path, providers_path: Path) -> int:
    """Show the panel until SIGINT or SIGTERM and return the exit code. Its size and spot are read from layout_path and
    saved there when a button or a drag changes them; the other providers are those of providers_path. The window is a
    Wayland layer-shell surface on the top layer, the one of the desktop's own panels: above every window and below a
    full-screen one."""
    import gi
    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    gi.require_version("GtkLayerShell", "0.1")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Gdk
    Gdk.set_allowed_backends("wayland")
    import cairo
    from gi.repository import GdkPixbuf, Gio, GLib, Gtk, GtkLayerShell, Pango, PangoCairo

    pad, dot, knob, mark = 10, 24, 14, 12
    back, track = (24, 24, 37, 240), (49, 50, 68, 255)
    tones = {"fg": (205, 214, 244, 255), "mute": (127, 132, 156, 255), "live": (137, 180, 250, 255),
             "ok": (166, 227, 161, 255), "warn": (249, 226, 175, 255), "bad": (243, 139, 168, 255)}
    loop, code = GLib.MainLoop(), [0]

    def stop(value: int) -> bool:
        code[0] = value
        loop.quit()
        return GLib.SOURCE_REMOVE

    def crash(*error) -> None:
        sys.__excepthook__(*error)
        sys.stderr.flush()
        os._exit(1)

    def ink(cr, color: tuple) -> None:
        cr.set_source_rgba(*(c / 255 for c in color))

    def rounded(cr, x: float, y: float, wide: float, high: float, radius: float) -> None:
        radius = min(radius, wide / 2, high / 2)
        cr.new_sub_path()
        for cx, cy, turn in ((x + wide - radius, y + radius, -1), (x + wide - radius, y + high - radius, 0),
                             (x + radius, y + high - radius, 1), (x + radius, y + radius, 2)):
            cr.arc(cx, cy, radius, turn * math.pi / 2, (turn + 1) * math.pi / 2)
        cr.close_path()
        cr.fill()

    def load_icon(icon: str) -> cairo.ImageSurface:
        """A built-in icon or an SVG or PNG file, at 4 times the size it is drawn at."""
        data = ICONS[icon].encode() if icon in ICONS else Path(icon).expanduser().read_bytes()
        stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(data))
        return Gdk.cairo_surface_create_from_pixbuf(
            GdkPixbuf.Pixbuf.new_from_stream_at_scale(stream, 4 * mark, 4 * mark, True, None), 1, None)

    class Panel(Gtk.Window):
        def __init__(self):
            super().__init__()
            monitor = self.get_display().get_monitor(0)
            GtkLayerShell.init_for_window(self)
            GtkLayerShell.set_namespace(self, "claude-rotate-overlay")
            GtkLayerShell.set_monitor(self, monitor)
            GtkLayerShell.set_layer(self, GtkLayerShell.Layer.TOP)
            GtkLayerShell.set_exclusive_zone(self, -1)
            GtkLayerShell.set_keyboard_mode(self, GtkLayerShell.KeyboardMode.NONE)
            self.edges = {"left": GtkLayerShell.Edge.LEFT, "right": GtkLayerShell.Edge.RIGHT,
                          "top": GtkLayerShell.Edge.TOP, "bottom": GtkLayerShell.Edge.BOTTOM}
            self.set_app_paintable(True)
            self.set_visual(self.get_screen().get_rgba_visual())
            self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                            | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
            box = monitor.get_geometry()
            self.area = (0, 0, box.width, box.height)
            self.text = self.create_pango_layout("0" * 64)
            self.text.set_font_description(Pango.FontDescription("monospace 9"))
            wide, self.line = self.text.get_pixel_size()
            self.char, self.high = wide / 64, self.line + 4
            self.saved = load_layout(layout_path)
            self.size, self.at = (dot, dot), (0, 0)
            self.rows, self.buttons, self.reading, self.gpu, self.rotation = [], {}, None, None, None
            self.held, self.moving, self.hover, self.settling, self.asking = None, False, None, 0, False
            self.meter, self.providers, self.icons = Meter(), Providers(providers_path), {"claude": load_icon("claude")}
            self.smi = Gio.Subprocess.new(["nvidia-smi", *GPU_QUERY], Gio.SubprocessFlags.STDOUT_PIPE)
            self.lines = Gio.DataInputStream.new(self.smi.get_stdout_pipe())
            self.lines.read_line_async(GLib.PRIORITY_DEFAULT, None, self.read_gpu)
            self.connect("draw", self.paint)
            self.connect("button-press-event", self.press)
            self.connect("motion-notify-event", self.motion)
            self.connect("button-release-event", self.release)
            self.connect("leave-notify-event", self.leave)
            self.connect("destroy", lambda _: stop(1))
            GLib.timeout_add(SAMPLE_MS, self.sample)
            GLib.timeout_add(ACCOUNTS_MS, self.ask)
            self.ask()
            GLib.timeout_add(SAMPLE_MS, self.poll)
            self.poll()

        def width_of(self, text: str) -> int:
            self.text.set_text(text, -1)
            return self.text.get_pixel_size()[0]

        def read_gpu(self, lines, result) -> None:
            line, _ = lines.read_line_finish_utf8(result)
            if line is None:
                print("nvidia-smi stopped", file=sys.stderr)
                stop(1)
                return
            self.gpu = gpu(line)
            lines.read_line_async(GLib.PRIORITY_DEFAULT, None, self.read_gpu)

        def ask(self) -> bool:
            if not self.asking:
                self.asking = True
                threading.Thread(target=self.fetch, daemon=True).start()
            return GLib.SOURCE_CONTINUE

        def fetch(self) -> None:
            """Runs in its own thread: a watcher that does not answer gives None."""
            try:
                with urllib.request.urlopen(url, timeout=ACCOUNTS_TIMEOUT_MS / 1000) as reply:
                    body = reply.read()
            except OSError:
                body = None
            GLib.idle_add(self.answered, body)

        def refresh(self) -> None:
            """Runs in its own thread: asks the watcher to read every account and rotate if another is available."""
            ask = urllib.request.Request(urllib.parse.urljoin(url, "/api/refresh"), data=b"", method="POST",
                                         headers={"X-Claude-Rotate": "1"})
            try:
                urllib.request.urlopen(ask, timeout=ACCOUNTS_TIMEOUT_MS / 1000).close()
            except OSError as e:
                print(f"refresh failed: {e}", file=sys.stderr)
            GLib.idle_add(lambda: self.ask() and GLib.SOURCE_REMOVE)

        def answered(self, body: Optional[bytes]) -> bool:
            self.asking = False
            self.rotation = None if body is None else rotation(json.loads(body))
            return GLib.SOURCE_REMOVE

        def poll(self) -> bool:
            for last in self.providers.poll(time.time()):
                threading.Thread(target=self.fetch_quota, args=(last,), daemon=True).start()
            return GLib.SOURCE_CONTINUE

        def fetch_quota(self, last: Quota) -> None:
            """Runs in its own thread: loads the provider's icon the first time and reads its quota."""
            icon = last.provider.icon
            try:
                if icon not in self.icons:
                    self.icons[icon] = load_icon(icon)
                quota = read_quota(last)
            except (OSError, GLib.Error) as e:
                quota = failed_quota(last, f"icon: {e.message if isinstance(e, GLib.Error) else e}")
            GLib.idle_add(self.providers.done, quota)

        def sample(self) -> bool:
            self.reading = self.meter.read(self.gpu, self.saved.mode == "expanded")
            self.lay()
            return GLib.SOURCE_CONTINUE

        def lay(self) -> None:
            """Build the rows of the current size from the last reading, resize, and put the window at its spot unless
            the pointer holds it."""
            if self.reading is None:
                return
            if self.saved.mode == "collapsed":
                self.rows, self.size = [], (dot, dot)
            else:
                self.rows = panel(self.reading, self.rotation, time.time(), self.saved.mode,
                                  tuple(self.providers.quotas.values()), self.providers.problem)
                widest = max(self.width_of("".join(c.text for c in row)) for row in self.rows
                             if not isinstance(row, Rule))
                column, label = next((r.labels[-1] for r in self.rows if isinstance(r, Rule) and r.labels), (0, ""))
                widest = max(widest, math.ceil((column + len(label)) * self.char) + 3 * knob + 20)
                if self.saved.mode == "expanded":
                    widest = max(widest, math.ceil(WIDE * self.char))
                self.size = (2 * pad + widest, 2 * pad + self.high * len(self.rows))
            self.buttons = self.controls(self.size[0])
            self.set_size_request(*self.size)
            self.resize(1, 1)
            if self.held is None:
                self.put(*place(self.saved.spot, self.size, self.area))
            self.show()
            self.queue_draw()

        def put(self, x: int, y: int) -> None:
            """Move the window to (x, y) by its margins from the corner of its spot, so a new size grows from there."""
            spot = spot_at(self.saved.spot.corner, x, y, self.size, self.area)
            self.at = (x, y)
            down, across = spot.corner.split("-")
            for edge, margin in ((down, spot.y), (across, spot.x)):
                GtkLayerShell.set_margin(self, self.edges[edge], margin)
            for name, edge in self.edges.items():
                GtkLayerShell.set_anchor(self, edge, name in (down, across))

        def settled(self, *_) -> bool:
            """Count the two frames after a move: until the second, the pointer's positions are those of the old place."""
            self.settling -= 1
            return self.settling > 0

        def controls(self, wide: int) -> dict:
            """Where (x, y) the refresh, toggle and collapse buttons are: at the right end of the first Rule row."""
            first = next((i for i, row in enumerate(self.rows) if isinstance(row, Rule)), None)
            if first is None:
                return {}
            y, right = pad + first * self.high + (self.high - knob) // 2, wide - pad
            return {"refresh": (right - 3 * knob - 8, y), "toggle": (right - 2 * knob - 4, y), "collapse": (right - knob, y)}

        def button_at(self, x: float, y: float) -> Optional[str]:
            return next((name for name, (left, top) in self.buttons.items()
                         if left <= x < left + knob and top <= y < top + knob), None)

        def keep(self, layout: Layout) -> None:
            self.saved, self.hover = layout, None
            save_layout(layout_path, layout)
            self.lay()

        def press(self, _, event) -> None:
            if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
                self.held, self.moving = (self.button_at(event.x, event.y), (event.x, event.y)), False

        def motion(self, _, event) -> None:
            if self.held is None:
                over = self.button_at(event.x, event.y)
                if over != self.hover:
                    self.hover = over
                    self.queue_draw()
                return
            button, start = self.held
            if button is not None or self.settling or not (self.moving or dragged(start, (event.x, event.y))):
                return
            self.moving = True
            self.put(*inside(round(self.at[0] + event.x - start[0]), round(self.at[1] + event.y - start[1]),
                             self.size, self.area))
            self.settling = 2
            self.add_tick_callback(self.settled)
            self.queue_draw()

        def release(self, _, event) -> None:
            if event.button != 1 or self.held is None:
                return
            (button, _), moving = self.held, self.moving
            self.held, self.moving = None, False
            if moving:
                self.keep(self.saved._replace(spot=dock(*self.at, self.size, self.area)))
            elif button == "refresh":
                if button == self.button_at(event.x, event.y):
                    threading.Thread(target=self.refresh, daemon=True).start()
                    self.providers.refresh()
                    self.poll()
            elif button == self.button_at(event.x, event.y) and after(self.saved.mode, button) != self.saved.mode:
                self.keep(self.saved._replace(mode=after(self.saved.mode, button)))

        def leave(self, *_) -> None:
            if self.hover is not None:
                self.hover = None
                self.queue_draw()

        def paint(self, _, cr) -> bool:
            cr.set_operator(cairo.OPERATOR_SOURCE)
            cr.set_source_rgba(0, 0, 0, 0)
            cr.paint()
            cr.set_operator(cairo.OPERATOR_OVER)
            ink(cr, back)
            rounded(cr, 0, 0, *self.size, 9)
            if self.saved.mode == "collapsed":
                ink(cr, tones[health(self.reading, self.rotation)])
                cr.arc(dot / 2, dot / 2, 4, 0, 2 * math.pi)
                cr.fill()
                return True
            ruled = False
            for i, row in enumerate(self.rows):
                y = pad + i * self.high
                if isinstance(row, Rule):
                    self.paint_rule(cr, row, y, self.size[0] - pad if ruled else self.buttons["refresh"][0] - 6)
                    ruled = True
                    continue
                x = pad
                for cell in row:
                    wide = self.paint_text(cr, cell.text, x, y, tones[cell.tone])
                    if cell.icon in self.icons:
                        self.paint_icon(cr, cell, x, y + (self.line - mark) / 2)
                    if cell.meter is not None:
                        self.paint_meter(cr, cell, x + 1, y + self.high - 3, wide - 2)
                    x += wide
            self.paint_buttons(cr)
            return True

        def paint_text(self, cr, text: str, x: float, y: float, color: tuple) -> int:
            """Write text with its top left corner at (x, y) and return its width."""
            wide = self.width_of(text)
            ink(cr, color)
            cr.move_to(x, y)
            PangoCairo.show_layout(cr, self.text)
            return wide

        def paint_icon(self, cr, cell: Cell, x: float, y: float) -> None:
            """A PNG in its own colors; any other icon as a shape in the cell's tone."""
            image = self.icons[cell.icon]
            cr.save()
            cr.translate(x + (mark - image.get_width() / 4) / 2, y + (mark - image.get_height() / 4) / 2)
            cr.scale(1 / 4, 1 / 4)
            if cell.icon.lower().endswith(".png"):
                cr.set_source_surface(image, 0, 0)
                cr.paint()
            else:
                ink(cr, tones[cell.tone])
                cr.mask_surface(image, 0, 0)
            cr.restore()

        def paint_meter(self, cr, cell: Cell, x: float, y: float, wide: float) -> None:
            ink(cr, track)
            rounded(cr, x, y, wide, 2, 1)
            if cell.meter > 0:
                ink(cr, tones["live" if cell.tone == "fg" else cell.tone])
                rounded(cr, x, y, wide * min(cell.meter, 100) / 100, 2, 1)

        def paint_rule(self, cr, rule: Rule, y: int, end: float) -> None:
            def line(start: float, stop_at: float) -> None:
                ink(cr, track)
                cr.rectangle(start, y + self.high // 2, stop_at - start, 1)
                cr.fill()

            x = pad
            for column, text in rule.labels:
                at = pad + column * self.char
                line(x, at - 4)
                x = at + self.paint_text(cr, text, at, y + 2, tones["mute"]) + 4
            line(x, end)

        def paint_buttons(self, cr) -> None:
            """The refresh is a round arrow, blue while the watcher looks for an account to rotate to; the toggle is an outline square, smaller when a click on it shrinks the panel; the collapse is a low
            bar."""
            cr.set_line_width(1.4)
            for name, (x, y) in self.buttons.items():
                busy = name == "refresh" and self.rotation is not None and self.rotation.refreshing
                ink(cr, tones["live" if busy else "fg" if self.hover == name else "mute"])
                if name == "refresh":
                    middle, tip = knob / 2, -math.pi / 4
                    cr.new_sub_path()
                    cr.arc(x + middle, y + middle, 4, 0.2 * math.pi, 2 * math.pi + tip)
                    cr.stroke()
                    px, py = x + middle + 4 * math.cos(tip), y + middle + 4 * math.sin(tip)
                    cr.move_to(px + 1.5, py - 3)
                    cr.line_to(px + 1.5, py + 1.5)
                    cr.line_to(px - 3, py + 1.5)
                elif name == "collapse":
                    cr.move_to(x + 3, y + knob - 4)
                    cr.line_to(x + knob - 4, y + knob - 4)
                else:
                    inset = 3 if self.saved.mode == "normal" else 5
                    cr.rectangle(x + inset, y + inset, knob - 2 * inset, knob - 2 * inset)
                cr.stroke()

    sys.excepthook = crash
    shown = Panel()
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, stop, 0)
    loop.run()
    shown.smi.force_exit()
    return code[0]


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="claude-rotate-overlay")
    ap.add_argument("--url", default=ACCOUNTS_URL)
    ap.add_argument("--layout", type=Path, default=LAYOUT_PATH)
    ap.add_argument("--providers", type=Path, default=PROVIDERS_PATH)
    a = ap.parse_args(argv)
    sys.exit(run(a.url, a.layout, a.providers))


if __name__ == "__main__":
    main()
