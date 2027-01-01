# claude-rotate

Switches Claude Code to another of your accounts when one hits its usage limit, wakes the sessions the limit stopped, and keeps Remote Control alive across the switch.

It is a single Python file with no dependencies. It runs on Linux as a background watcher, usually a systemd user service.

> **Read your plan's terms first.** claude-rotate only switches between accounts that you own and have logged into yourself. Anthropic's terms for your plan decide whether you may use several subscriptions this way. Following them is your responsibility.

## Features

- **Automatic rotation.** When a session hits `You've hit your limit`, the config dir is switched to the next account that has quota, with no browser login.
- **Sessions resume on their own.** Every session the limit stopped is told to continue, in tmux or in Orca.
- **Safe token handling.** One vault slot per account, ownership checked against the OAuth profile endpoint, so a rotated refresh token is never filed under the wrong account.
- **Idle accounts stay logged in.** Their tokens are renewed every 6 hours without spending quota.
- **Remote Control survives the switch.** Bridges of the old account are closed and `/remote-control` is reconnected.
- **Live usage per account.** A local JSON endpoint (`http://127.0.0.1:8790/api/accounts`) with each account's 5-hour and weekly use, reset times and state.
- **Optional on-screen panel** with the machine's load and every account's usage, marking limited, failed and expired-login accounts, with the quota of your accounts at other LLM providers in the same list.

## Quick start

```bash
git clone https://github.com/DBC-Juanma/claude-rotate
install -Dm 755 claude-rotate/claude_rotate.py ~/.local/bin/claude-rotate
mkdir -p ~/.config/systemd/user && cp claude-rotate/contrib/claude-rotate.service ~/.config/systemd/user/

claude-rotate login          # once per account, in the order you want them used
claude-rotate status         # every account with its state and token expiry

systemctl --user daemon-reload
systemctl --user enable --now claude-rotate
```

Then run Claude Code inside tmux or Orca as usual. The full steps are in [What you need to make it work](#what-you-need-to-make-it-work).

## Contents

- [The problem](#the-problem)
- [How it works](#how-it-works)
- [What you need to make it work](#what-you-need-to-make-it-work)
- [Troubleshooting](#troubleshooting)
- [Reference](#reference)
- [Development](#development)

## The problem

You have several Claude subscriptions: personal and work, or more than one seat. A usage limit still stops you cold:

- Every session on that config dir halts with `You've hit your limit · resets 9pm`.
- To go on, you `/logout`, `/login` with another account in a browser, then type "continue" in each session by hand.
- Copying credential files between accounts by hand is fragile. Refresh tokens **rotate**: each refresh revokes the previous token. Restore a stale copy, or file a refreshed token under the wrong account, and that account is logged out.
- An account you haven't used for a while can expire on its own. It then fails exactly when you rotate onto it.

claude-rotate does all of this for you. It keeps one token slot per account (the **vault**), notices the limit in Claude Code's transcripts, writes the next account into the config dir, and types the follow-up commands into your sessions.

## How it works

### One tick

`claude-rotate watch` runs a tick every 15 seconds (`--interval`). For each watched config dir, in this order:

1. **Reconcile.** If the live tokens in `.credentials.json` changed, ask the OAuth profile endpoint who owns them and file them in that account's slot. Put the right account back if they belong to another one.
2. **Scan.** Read the transcript lines appended since the last tick. Look for usage-limit errors, login errors and hand disconnects of Remote Control.
3. **Leave a refused login.** If the live login has no usable tokens, or a session reported that the login cannot serve Claude Code, mark the account failed and switch at once.
4. **Switch on a limit**, or **recover**: if the current account is still limited and another one is free, switch to it.
5. **Wake** the sessions the limit or the refused login stopped: tell them to continue.
6. **Remote Control**: close leftover dialogs, disconnect bridges owned by the old account, reconnect `/remote-control`, reconnect background sessions.

Sessions the limit did not stop are not told to continue.

After every config dir, it **renews** idle accounts that are due (every 6 hours each).

```mermaid
flowchart TD
    T(["tick, every 15 s"]) --> R["Reconcile: file live tokens<br/>under their real owner"]
    R --> S["Scan new transcript lines"]
    S --> D{"Live login refused?"}
    D -->|yes| DD["Mark account failed"] --> N
    D -->|no| L{"New usage limit?"}
    L -->|yes| LM["Mark account limited<br/>until resetsAt, or 5 h"] --> N
    L -->|no| RV{"Current account limited<br/>and another one free?"}
    RV -->|yes| N
    RV -->|no| W
    N{"Next available account?"} -->|none| A["Log all_limited, wait"] --> W
    N -->|found| SW["Switch: save outgoing tokens,<br/>write the next account"]
    SW --> W["Wake sessions stopped by the limit:<br/>type continue"]
    W --> RC["Remote Control: close dialogs,<br/>disconnect stale bridges,<br/>reconnect, background sessions"]
    RC --> RN["Renew idle accounts every 6 h"]
    RN --> T
```

### Vault and token ownership

The vault holds one file per account: its tokens (`claudeAiOauth`) and its account info (`oauthAccount`).

Claude Code refreshes tokens on its own and writes them to `<config-dir>/.credentials.json`. Each refresh revokes the previous refresh token. So the vault must always hold the newest token of every account, filed under the right account.

On every tick, when the live tokens differ from the vault copy, `reconcile` asks `https://api.anthropic.com/api/oauth/profile` which account owns the access token:

- **The expected account owns it** (a session refreshed it): store it in that slot (`vault_refreshed`).
- **Another enrolled account owns it** (a session still on the old account wrote its token): store it in that account's slot, then write the expected account's tokens back (`guard_restored`).
- **The owner is not enrolled**: write nothing (`owner_not_enrolled`).
- **The owner can't be resolved**, for example with no network: write nothing (`owner_unresolved`). It never guesses.

For 120 seconds after a switch, a **guard** also puts `oauthAccount` back if a session overwrites it (`guard_account_restored`). While a guard is active the loop ticks every 5 seconds.

### Limit detection

Claude Code writes a synthetic error entry to the session transcript when a request fails. claude-rotate tails every transcript under `<config-dir>/projects/**/*.jsonl`, subagent transcripts included.

It reads the entry's structured fields, never its text:

- `apiError == "usage_limit_reached"` is a usage limit. `quotaLimits.resetsAt` is when it resets.
- `error == "authentication_failed"` or `apiErrorStatus` 401 or 403 is a login that cannot serve Claude Code: an expired login, or an organization that disabled subscription access (`oauth_org_not_allowed`).
- `usageLimitNote == "wrap_up"` on a user entry is Claude Code telling the session its limit is reached and the turn ends on a grace allowance (`"release"` takes it back and counts for nothing). It counts as a usage limit at once, so the account rotates while the session wraps up, unless it comes within 15 minutes of a switch: sessions keep sending on the old login for minutes (377 s seen), so such a notice belongs to the account already left. It carries no reset time: the account is held for the 5 hour fallback until an error of a request still in flight tells the real one (`limit_reset_known`). The session that stopped on it is told to continue once it is idle.

A reworded or translated message does not break detection. A short-lived 429 is not a quota limit and is ignored.

The account is marked limited until `resetsAt`, or for 5 hours if the entry has none. Limit and login errors dated within 90 seconds after a switch come from requests that were already in flight. They are ignored; for limit errors the log says `limit_inflight_ignored`.

When the watcher starts, or a config dir is added, it skips everything already in the transcripts. It reacts only to new lines.

### Switching

A switch picks the next account in `order` (round-robin), skipping accounts that are limited, failed, or have no usable tokens. Then it:

1. Saves the outgoing account's live tokens to its slot.
2. Writes the target's `claudeAiOauth` into `<config-dir>/.credentials.json`.
3. Writes the target's `oauthAccount` into `.claude.json`. For the default `~/.claude` that file is `~/.claude.json`; for any other config dir it is `<config-dir>/.claude.json`.
4. Every other key in those files is left alone.

The switch applies to the whole config dir, so every session on it moves together. A session that still holds the old account and writes its tokens back is handled by reconcile.

When every account is limited, it logs `all_limited` with the earliest reset and waits. As soon as one is free, `recover` switches to it and the sessions are woken.

### Keeping tokens fresh

An account that sits unused can expire. Every 6 hours, each enrolled account that is not live on a watched config dir gets a one-word `claude -p` call. The call runs in a throwaway config dir, so the tokens refresh there and are copied into the vault. Your real config dirs are not touched.

- Success: `renewed` with the new expiry.
- The server refuses the refresh token: the account is marked failed (`account_dead`). A failed account is tried again 6 hours after it failed.
- Anything else (timeout, no `claude` binary, network): `renew_error`. The last-renewal time is only set on success, so a failing account is retried on every tick until it works.

### Waking stopped sessions

A session is stopped by the limit when its last turn is the usage-limit error, or it ended on a usage-limit notice the watcher saw. The notice still counts, however far back in the transcript it is, when only a compaction summary or a background task's notification followed it; a new message to the session or a `"release"` ends it. Once the config dir is on a healthy account, and either the switch came after the error or the limit's reset time has passed, claude-rotate types this into the session (`woke`):

> Account rotated (claude-rotate). The rotation is not a new task and needs no status report. If this session published artifacts, republish each from its local file so it lives on the current account and give me the new links; if it published none, say nothing about artifacts. Then resume the work you were doing when the usage limit stopped you; that limit no longer applies. If no work was in progress (it was finished, or it waits for my answer), reply in one line naming what it waits for, and never call it finished while something waits for me.

It waits while the input box is not empty (a draft or a dialog) and, with Remote Control on, until the session has a new bridge (see below) or, a minute after the third `/remote-control` brought none, without one. Each limit hit is told once: if the text does not submit (`type_failed`), it is typed again on the next tick.

Nothing is compacted. A session that was working at the switch but was not stopped by the limit is not told to continue.

What the watcher still owes its sessions (sessions a limit notice stopped, each session's bridge at the last switch) is saved in `pending.json` after every tick and taken back at start (`pending_restored`), so a restart or a crash forgets no session. A file from another boot is ignored: its process ids name other processes.

### Remote Control

This part runs only for config dirs whose `settings.json` sets `"remoteControlAtStartup": true`.

A switch changes the claude.ai account, so Claude Code drops every session's Remote Control bridge ("signed-in claude.ai account or organization changed"). claude-rotate brings each one back under the new account, with the session's name.

**Settle time.** For about 10 seconds after a switch, `/remote-control` only opens a "Remote Control isn't connected" dialog. So none of the Remote Control steps send anything in the first 20 seconds.

**Dismiss dialogs.** A Remote Control dialog ("Esc to continue", or "esc to close" since Claude Code 2.1.345) still open on the next tick is closed with Escape (`rc_dialog_closed`, with `dialogs=connected` or `not-connected`).

**Disconnect bridges owned by the old account.** Some Claude Code versions keep their bridge across the switch, so the session stays listed under the old account. Each `bridge-session` entry in the transcript names the account that registered it (`ownerAccountUuid`). When a free session's bridge belongs to another account than the config dir's, claude-rotate types `/remote-control`, moves the menu cursor up to "Disconnect this session" and presses Enter (`rc_stale_disconnected`). If the option doesn't show, it closes the menu (`rc_disconnect_failed`). A bridge whose owner no entry names is read again every 5 minutes. Until then, a bridge the session already had when claude-rotate switched counts as the old account's and gets one disconnect try.

**Reconnect.** `/remote-control`, with nothing after it, is typed into each interactive session with no bridge. Claude Code 2.1.347 sends any text after the command to the model as a user message, so a title typed there reached the session as a prompt. It is typed when:

- its status is `idle`, `shell` or `busy` (a session waiting on a permission prompt is skipped);
- its input box holds nothing you typed (a draft is never sent or cleared; in an Orca terminal it gets one space and one Backspace, once, to tell it from a prompt suggestion);
- its bridge has been missing for 60 seconds in a row. Claude Code leaves `bridgeSessionId` out of `sessions/<pid>.json` while it brings a bridge up, and typing the command then only opens a dialog.

A busy session connects at once and keeps working. It gets no Escape, which would interrupt its turn. The log says `rc_reconnected`.

Five seconds later each typed session is checked for a dialog:

- `rc_already_on dialog=connected`: the session is already connected. It is not typed into again until its bridge shows in the registry.
- `rc_already_on dialog=not-connected`, or no bridge yet: retried after 30 seconds, then after 60 more. A session gets at most three sends per account switch: after the third (`rc_last_try`) it is left alone until the next switch.

**Hand disconnects.** If you choose "Disconnect this session" yourself, Claude Code writes "Remote Control disconnected." to the transcript. claude-rotate logs `rc_disconnected_by_hand` and leaves that session alone until it has a bridge again. Its own disconnects don't count. A disconnect made while the watcher was stopped is not seen.

**Restart as a last resort.** If an earlier `/remote-control` was sent, the session is free, its parent process is a shell, and its screen shows "requires a claude.ai subscription" or "Unknown command: /remote-control", claude-rotate types `/exit` and then `claude --resume <session-id>` in the same pane, so the session reloads its login (`rc_restarted`). At most once per pane every 30 minutes.

**Background sessions.** A session sent to the background (`/bg`, `claude --bg`) runs in the Claude Code daemon with no terminal of its own. The daemon keeps its bridge in `<config-dir>/jobs/<id>/state.json`. When that bridge is missing or `bridgeOwnerAccountUuid` is another account, claude-rotate types `/remote-control` into the `claude agents` view that has the session open. It finds the view by the session name on the separator line above the input box (`rc_reconnected_bg`). A background session not open in any agent view can't be reached. It gets at most three sends per account switch, like any other session.

**Order with wake.** With Remote Control on, wake waits for each session's new bridge, so the continue is the first thing the new remote session shows. The registry still shows the old bridge for a few seconds after the switch; that one doesn't count.

### Reaching sessions: tmux and Orca

claude-rotate finds sessions with `pgrep -x claude`. It reads each process's environment from `/proc/<pid>/environ`:

- `CLAUDE_CONFIG_DIR` (default `~/.claude`) says which config dir the session belongs to.
- `TMUX_PANE` (and the socket from `TMUX`): the session is in **tmux**. It types with `tmux send-keys` and reads the screen with `tmux capture-pane -p -e`. This wins if both are set.
- `ORCA_TERMINAL_HANDLE` **and** `ORCA_CLI_COMMAND`: the session runs natively in an **Orca** terminal. It types with `orca terminal send --text` and reads with `orca terminal read --screen`, using the CLI the variable names. Orca returns the input box separately as `draft`. claude-rotate puts it back on the boxed `❯` line (the last `❯` line right under a `─` border), so draft checks work as in tmux. Menu `❯` cursor lines are left alone. Orca also returns Claude Code's grey prompt suggestion as `draft`, with nothing to tell it from text you typed. So when an idle Orca session has shown the same box text for 10 seconds, claude-rotate types one space: a suggestion gives way to it and the box reads empty, a draft stays. A Backspace takes the space out again. A box that reads empty is typed into; a draft is logged once (`draft_kept`) and left alone until its text changes. Text that changed in the last 10 seconds gets no key, since you may be typing. These sessions show as `pane=orca:<handle>` in the log.
- A `claude` started under the `claude` that holds a pane (a `claude -p` the session runs) inherits these variables but has no terminal of its own. It is not typed into: the keys would reach the outer session.

All typing goes into an input box that holds nothing you typed:

1. Type the text. No Escape first: it doesn't clear the box, the terminal can merge it with the first letter into an Alt key, and it would interrupt a busy session.
2. Press Enter once the text shows in the box (polled every 0.5 seconds for up to 3 seconds).
3. While the text stays in the box, press Enter again, up to 4 times.
4. If it never shows or never leaves, empty the box line by line (Ctrl+U, Backspace) and log `type_failed`. It is never left behind as a draft for you to send by accident.

**Sessions with neither** (a plain terminal, an IDE, the desktop app) can't be typed into. For them, the switch itself still works: it rewrites the config dir's credentials they share, and token reconcile, limit detection and renewal work as usual. Nothing wakes or reconnects them. Type `continue` yourself after a switch, and run `/remote-control` yourself if you use it.

### The state of an account

```mermaid
stateDiagram-v2
    [*] --> Available: login / enroll
    Available --> Live: switched to it
    Live --> Limited: usage_limit_reached
    Limited --> Available: resetsAt passes (5 h without one)
    Live --> Available: switched away
    Available --> Available: renewed every 6 h while idle
    Live --> Failed: refused login (401/403) or no usable tokens
    Available --> Failed: renewal refused
    Failed --> Available: enroll again, or a renewal (tried every 6 h) or refresh succeeds
    Available --> Failed: the accounts reader is refused (401/403)
    Failed --> Available: the reader that failed it finds a seat and usage not refused
```

`Live` is the account a config dir is on. A limited or failed account is skipped when choosing the next one. No account is ever removed from the rotation.

### The accounts reading

`claude-rotate watch` serves what it knows about the accounts as JSON at http://127.0.0.1:8790/api/accounts (`--port` to change it; it listens on 127.0.0.1 only). There is no web page: the [on-screen panel](#the-on-screen-panel-optional) draws it. It holds, for every enrolled account:

- its state: active on a config dir, available, limited until a time, or failed since a time with the reason and when it is tried again;
- its seat (`seat_tier` from the OAuth profile: `team_tier_1` with a Claude Code seat, `unassigned` without one);
- the 5-hour, weekly and weekly scoped limits with their percent and reset time (none while a window has not begun);
- when its token expires and when it was last read. A throttled or failed read keeps the time of the last good one, with its reason in `read_note`.

For each config dir it lists the sessions on it: process id, tmux or Orca pane, title and status. Times are epoch seconds. It never contains a token.

A reader thread reads every account, its usage and its seat, every 5 minutes, with the live token of a config dir that holds it, else the vault's. The live account of a config dir takes the statusline's usage cache (`<config dir>/.usage-cache.json`) when it was fetched within 5 minutes and after the switch, and sends nothing; without one it is read at most every 5 minutes (the first time 5 minutes after the switch). An idle account is read once when it stops being live, just after each reset time of its limits, and otherwise every 5 minutes. The seat (profile) is read on first sight, every 5 minutes and right after a 401/403, so a licence given to an account or taken from it shows within about 5 minutes. A rate limit (429) or a network error on the usage keeps the last values, does not hold back the seat, and waits exactly `Retry-After`, else 5 minutes doubling up to 1 hour. At most one request goes out every 10 seconds across all accounts, and the readings are kept in `readings.json`, so a restart neither blanks the readings nor reads everything again. It never refreshes a token (that is the renewal's job): an expired one is not sent. Nothing is guessed: a value never read is `null`. When a session hits its limit without a reset time, the rotation takes it from the last reading before asking the usage endpoint.

The reading feeds the rotation. A 401 or 403 (for example `oauth_not_allowed_for_organization`, an account without a seat) marks the account failed (`account_dead by=probe`), so it is skipped, and a config dir on it moves to the next account on the next tick. It is put back (`account_recovered`) once its profile shows a seat (`seat_tier` other than `unassigned`) and usage does not refuse it; a 429 on usage does not hold it back. A failure the reader did not find, such as an expired refresh token, is not cleared this way.

`POST /api/refresh` with the header `X-Claude-Rotate` (any value) reads every account now and rotates if another is available. The header keeps a web page open in your browser from sending it. `refreshing` in the reading is true while that rotation is pending.

### The on-screen panel (optional)

`claude_rotate_overlay.py` is a separate program that draws a small panel on the screen, above every other window except a full-screen one. It has three sizes and can be dragged anywhere, like a picture-in-picture window.

**Normal** is the size it starts in:

```
CPU  7 RAM 79 SWP 54 GPU  1 IO  0
─────────── 5h ──────── week ─  ↻ ▢ ▁
✳ ● social  46% 03:09   56% sa 23:59
✳ × amv     99% 01:10   61% 23:00
✳ ○ pm     100% 01:39   27% sa 12:59
✳ ○ juanma   0% –      100% 01:59
✳ ○ hello  100% 02:20   25% su 23:00
▲ ○ me       –  –      100% mo 08:59
```

- the machine, in percent: CPU, RAM and swap in use, GPU use (one `nvidia-smi` kept running, one line every 2 seconds) and IO, which is the share of the last 10 seconds some task waited on a disk (`/proc/pressure/io`);
- one row per account, failed ones included (the limits belong to the email, with or without a licence): the active account first, then the rest ordered by when its quota renews, soonest first, by both windows: the weekly reset when the week is used up, else the 5-hour reset, and between equals the weekly reset (a window with no reset ahead counts as now): its 5-hour use and when that window resets, its weekly use and when that resets (the hour within a day, the weekday and hour beyond it, a dash when no reset lies ahead or the limit was never read). The dot is green on the account that is serving, blue on a free one, a grey ring on a limited one and red on a serving one that is limited;
- on the left of every row, the icon of its provider: Claude's (`✳` above) on the Claude accounts and, on those of [other providers](#accounts-at-other-providers), the one their entry names (`▲` is Antigravity's);
- `×` names the failed accounts and an amber `!` the ones whose login expired (the refresh token was refused, the tokens are gone or the API answered 401), which only a new `claude-rotate login` and `enroll` bring back; and `NO ACCOUNT until HH:MM` appears when every account is limited.

**Expanded** shows much more, in four blocks:

```
── machine ───────────────────────────────────────────────── ▫ ▁
CPU   17%  67°C  load 10.8 11.1 13.3
RAM   88%  26.8 / 30.5 GB  stall 0.3%
SWP   59%  16.5 / 28.0 GB
GPU    0%  41°C  3.1 / 16.0 GB
IO     0%  read 1.2 MB/s  write 14.0 MB/s
── by CPU ───────────────────────── by RAM ─────────────────────
claude ×17               12.0%    claude ×17              14.2 GB
node ×9                   4.0%    chrome ×31               6.1 GB
── accounts ─ 5h ──────── week ────────── model ── token ─ read ─
✳ ● social    46% 03:09   56% sa 23:59   31%    12:40   3 min
✳ × amv       99% 01:10   61% 23:00       4%    09:15     1 h
  HTTP 403 oauth_not_allowed_for_organization: OAu…  retry 10:36
✳ ○ pm       100% 01:39   27% sa 12:59    5%    14:02  22 min
▲ ○ me         –  –      100% mo 08:59      –    –       2 min
── sessions ────────────────────────────────────────────────────
? a session that waits for you
● a session that is working
· 7 idle · 5 other
```

- the machine: each percent of the normal row, then the CPU's temperature (the hwmon chip `k10temp`, `coretemp` or `zenpower`) and the load averages, RAM and swap in GB and the memory stall (`stall`), the GPU's temperature and memory, and what the disks read and write;
- the four groups of same-named processes that use most CPU and the four that hold most RAM. CPU is the percent of the whole machine, on the same scale as the CPU number; RAM is the sum of the group's resident memory, which counts shared pages once per process. Processes are read only while the panel is expanded, and the CPU list shows `…` until the second reading;
- the accounts: the normal columns, then the weekly use of the model (`weekly_scoped`), when the token expires and how long ago the account was read. Every failed account has a second row with the reason and when it is tried again;
- the sessions: the ones waiting for you (`?`) and the ones working (`●`) by title, then how many are idle and how many are in any other state.

**Collapsed** is a dot of 24 pixels that leaves the screen free. It is blue while all is well, amber or red when a number of the normal row is, and red when no account serves or the watcher does not answer.

Three buttons sit at the right of the first separator. The round arrow refreshes: the panel reads the accounts at other providers again, and the watcher every Claude account, the failed ones first, and moves to the next available account even when the current one still has quota. With none available it keeps looking for 2 minutes, and the arrow stays blue meanwhile; this is the button to press after moving a licence to another account. The requests still go out one every 10 seconds, and an account the usage endpoint rate-limited (429) still waits its time. The other two change the size: the square toggles normal and expanded, the bar collapses. A click on the collapsed dot returns to normal. Dragging from any other point moves the panel, collapsed too; it stays where it is dropped and never leaves the screen. When the size changes, the corner of the panel nearest to the screen's edge stays in place, so it grows inwards. Size and position are kept in `overlay.json` in claude-rotate's [state directory](#configuration-and-state-files) (`--layout PATH` for another file) and survive a restart. A click on the panel is taken by the panel: it does not reach the window under it.

Every percent has a thin meter under it. A number turns amber at 75 and red at 90; RAM also turns amber or red when tasks stall on memory (5 % and 10 % of the last 10 seconds, `/proc/pressure/memory`), which is the sign the machine is about to choke, and IO at 15 and 30. The machine's numbers are read every 2 seconds from `/proc`; the accounts come from the watcher's `/api/accounts` every 5 seconds (`--url` for another address), and the panel says `claude-rotate not responding` while that does not answer.

#### Accounts at other providers

The panel also shows accounts at other LLM providers, in the same list and the same order as the Claude ones, so you see which are available. They are only shown: claude-rotate never switches to them, and the collapsed dot and `NO ACCOUNT` are about Claude alone. Each one is an entry of `providers.json`, beside `overlay.json` (`--providers PATH` for another file), with a command that prints its quota:

```json
{"providers": [
  {"name": "me", "icon": "agy", "command": ["agy", "usage", "--json"], "format": "agy"},
  {"name": "acme", "icon": "~/icons/acme.svg", "command": ["/home/you/bin/acme-quota"], "format": "quota",
   "env": {"ACME_API_KEY": "your key"}, "every": 600}
]}
```

| Field | Meaning |
|---|---|
| `name` | what the row is called, cut at 10 characters; the Claude rows use the part of the email before the `@` |
| `icon` | `claude`, `agy` (Antigravity's), or the path of an SVG (drawn as a one-color shape) or a PNG (drawn in its own colors) |
| `command` | the program and its arguments, run without a shell and stopped after 30 seconds |
| `format` | what the command prints: `agy` for `agy usage --json`, or `quota` |
| `env` | optional: variables added to the command's environment, such as an API key. The panel never shows their values |
| `every` | optional: seconds between readings, 300 by default |

A `quota` command prints this JSON:

```json
{"windows": [{"window": "5h", "used": 40, "resets_at": 1798800000},
             {"window": "weekly", "used": 12, "resets_at": "2027-01-04T01:59:39Z"}]}
```

`used` is a percent from 0 to 100, or null; `resets_at` is epoch seconds, ISO 8601 or null; a window left out shows a dash.

agy has two groups of models with limits of their own (Gemini, and Claude and GPT). Its row shows the Gemini one, which is agy's own: it is limited when that is used up, whatever is left for Claude and GPT.

The panel runs what this file says and the file may hold keys, so it must be yours alone: `chmod 600 ~/.config/claude-rotate/providers.json`. When others can open it, or it is not valid, the panel reads none of it and says so in a red row. A change to the file is noticed within 2 seconds, with no restart. An account whose command fails goes to the end of the list with `×` and dashes, and the expanded panel shows the error under it.

#### Installing it

It needs the system Python with GTK 3 and layer-shell (`sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gtklayershell-0.1`), an NVIDIA GPU with `nvidia-smi`, and a Wayland desktop with `zwlr_layer_shell_v1` (checked on COSMIC; GNOME does not have it). It does not use XWayland. It is on the layer of the desktop's own panels: above every window, and hidden by a full-screen one such as a game. It does not avoid those panels: the first time it appears 16 pixels from the right edge and 72 from the bottom of the first monitor, and from then on where you drag it.

```bash
install -Dm 755 claude-rotate/claude_rotate_overlay.py ~/.local/bin/claude-rotate-overlay
cp claude-rotate/contrib/claude-rotate-overlay.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claude-rotate-overlay
```

`systemctl --user stop claude-rotate-overlay` hides it.

## What you need to make it work

### 1. System requirements

- **Linux.** It reads `/proc` to find `claude` processes and their config dirs.
- **Python 3.10+** and **`pgrep`** (procps).
- **tmux** or **Orca** for the sessions you want woken (see [Reaching sessions](#reaching-sessions-tmux-and-orca)).
- **Claude Code logged in with a claude.ai subscription (OAuth).** It stores credentials in `<config-dir>/.credentials.json`. API-key logins have nothing to rotate.
- **Network access to `api.anthropic.com`** for the ownership check.

System packages (`pipx` is only needed for the pipx install):

```bash
# Debian / Ubuntu
sudo apt install python3 tmux procps pipx

# Fedora
sudo dnf install python3 tmux procps-ng pipx

# Arch
sudo pacman -S python tmux procps-ng python-pipx
```

macOS and Windows are not supported. On macOS, Claude Code keeps credentials in the Keychain, not in `.credentials.json`.

### 2. Install

Copy the single file onto your `PATH`:

```bash
git clone https://github.com/DBC-Juanma/claude-rotate
install -Dm 755 claude-rotate/claude_rotate.py ~/.local/bin/claude-rotate
```

Or install it as a tool:

```bash
uv tool install git+https://github.com/DBC-Juanma/claude-rotate
# or
pipx install git+https://github.com/DBC-Juanma/claude-rotate
```

From a clone: `uv tool install .`

Then add the systemd user unit. It is `contrib/claude-rotate.service`:

```ini
[Unit]
Description=Rotate Claude Code logins across accounts on usage limits (:8790)

[Service]
Type=simple
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=%h/.local/bin/claude-rotate watch
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

Save it as `~/.config/systemd/user/claude-rotate.service`. From a clone:

```bash
mkdir -p ~/.config/systemd/user
cp claude-rotate/contrib/claude-rotate.service ~/.config/systemd/user/
```

Without a clone, paste the unit above into that file.

`ExecStart` points at `~/.local/bin/claude-rotate`, where the copy, `uv tool install` and pipx put it. Edit it if yours is elsewhere.

The service calls `claude`, `tmux` and `pgrep` by name, so the unit sets its own `PATH`. The user manager starts the service at boot, before a login adds `~/.local/bin` to its environment, so `systemctl --user show-environment` can list a `PATH` the service never got. If `claude` or `tmux` lives elsewhere, add that folder to the unit's `PATH` line.

Don't start the service yet. Enroll the accounts first.

### 3. Enroll each account

Each account needs a vault slot. `enroll` checks with the OAuth profile endpoint that the token really belongs to the account, and refuses otherwise. Accounts rotate in the order you enroll them.

**Option A: `claude-rotate login`** (recommended for every account you are not using right now).

```bash
claude-rotate login                         # opens the browser login
claude-rotate login --email you@example.com # passed on to claude auth login
```

It logs in inside a throwaway config dir, enrolls the account and deletes the dir. No live session sees that login.

**Option B: `/login` + `enroll` inside a watched config dir.** In a Claude Code session on a config dir claude-rotate watches (`~/.claude` by default), run `/login` with the account, then:

```
! claude-rotate enroll
```

`enroll` reads the config dir from `$CLAUDE_CONFIG_DIR` (default `~/.claude`), or from `--config-dir`. The config dir is now on that account, the same state a rotation leaves it in. The account you are already logged into in `~/.claude` can be enrolled the same way, with `claude-rotate enroll`.

**Never enroll from a config dir that claude-rotate doesn't watch while sessions run in it.** The watcher only knows which accounts are live from the watched config dirs. To it, that account looks idle, so it renews the account in a throwaway dir: on its first tick, then every 6 hours. The renewal rotates the refresh token, which revokes the copy the unwatched dir holds, and those sessions are logged out.

**Never enroll the same login twice.** Two slots holding the same refresh-token family revoke each other the first time either refreshes. Always enroll from a fresh login.

### 4. Configure

The first command creates `~/.config/claude-rotate/config.json` (or under `$XDG_CONFIG_HOME`):

```json
{
  "config_dirs": ["/home/you/.claude"],
  "order": ["personal@example.com", "work@example.com"]
}
```

- `config_dirs`: the config dirs to watch. Add each `CLAUDE_CONFIG_DIR` you run sessions on.
- `order`: the rotation order. `enroll` appends to it. Reorder it to change the rotation.

Each config dir switches independently. To keep accounts apart, use separate config dirs and list each one.

The watcher reads `config.json` on every tick, so a saved edit takes effect without a restart. Edit it while the watcher is stopped anyway: a half-saved file makes the watcher crash, and a concurrent `enroll` can overwrite your edit. A newly added config dir starts from its current transcripts.

### 5. Turn on Remote Control reconnects (optional)

If you use Remote Control, add this to each config dir's `settings.json` (for example `~/.claude/settings.json`):

```json
{
  "remoteControlAtStartup": true
}
```

New sessions then start with Remote Control on, and claude-rotate brings bridges back after a switch. Without it, claude-rotate does no Remote Control work at all for that config dir.

### 6. Start the watcher

```bash
systemctl --user daemon-reload
systemctl --user enable --now claude-rotate
journalctl --user -u claude-rotate -f
```

The first lines are `accounts_api url=http://127.0.0.1:8790/api/accounts` and `watch_start interval=15`. That address returns the [accounts reading](#the-accounts-reading).

### 7. Run sessions inside tmux or Orca

Start Claude Code in a tmux pane or in an Orca terminal. Sessions elsewhere still switch accounts, but are not woken (see [Reaching sessions](#reaching-sessions-tmux-and-orca)).

### 8. Verify

```bash
claude-rotate status   # never prints tokens
claude-rotate check    # renews every idle account now; exit code 1 if any failed
```

`status` prints the account and subscription type per config dir, then the state of every account:

```
config dirs:
  /home/you/.claude: personal@example.com max
accounts:
  personal@example.com: available; token expires 2026-01-06 05:10:42
  work@example.com: limited until 2026-01-05 23:00:00; token expires 2026-01-06 04:58:10
  old@example.com: FAILED since 2026-01-04 10:00:00, tried again 2026-01-04 16:00:00: <reason>; token expires 2026-01-03 09:00:00
```

When a limit hits, the journal shows a sequence like:

```
... limit_hit email=personal@example.com config_dir=/home/you/.claude until=2026-01-05 23:00:00
... switch reason=limit config_dir=/home/you/.claude from=personal@example.com to=work@example.com
... rc_reconnected config_dir=/home/you/.claude panes=%3,orca:term-7
... woke config_dir=/home/you/.claude panes=%3
```

- `limit_hit`: a usage limit was found; `fallback=5h` means the entry had no reset time.
- `switch`: the config dir moved to the next account.
- `rc_reconnected`: `/remote-control` was typed into these sessions.
- `woke`: sessions the limit stopped were told to continue.
- `type_failed`: text didn't submit in that session and the box was cleared (see [Troubleshooting](#troubleshooting)).

All events are listed under [Log events](#log-events).

## Troubleshooting

**A session shows "Login expired", "Your organization has disabled Claude subscription access", or the log says `account_dead`.** The account's login was refused. claude-rotate marks it `FAILED` in `status`, switches the config dir off it at once, tells the stopped session to continue, and tries the account again 6 hours later: a renewal that works puts it back in the rotation. If its refresh token expired, log in again with `claude-rotate login` (or `/login` + `enroll` in a watched dir). Enrolling clears the mark. `claude-rotate check` also clears it if the stored tokens turn out to work. Common causes: the account was enrolled from an unwatched config dir that still has sessions, the same login was enrolled twice, or the account sat unused with the watcher stopped.

**`type_failed` in the log.** The text never showed in the input box, or Enter didn't submit it after 4 tries. The box was emptied so nothing is left as a draft. Common causes: the session was slow to draw, a dialog took the keys, or you typed at the same moment. A Remote Control reconnect is retried with its usual backoff. The continue to a session the limit stopped is not retried: type `continue` in it yourself. For Orca sessions, check that `orca terminal read` works from the service's environment.

**A session has no Remote Control after a switch.** This is often deliberate:

- It waits for 20 seconds after the switch, then for the bridge to be missing 60 seconds in a row.
- It is skipped while its input box holds a draft, and while it waits on a permission prompt or another non-idle status. Busy sessions are reconnected.
- After `rc_already_on`, it waits for the bridge to show in the registry. It is sent `/remote-control` at most three times per account switch.
- You disconnected it by hand (`rc_disconnected_by_hand`). Run `/remote-control` yourself.
- It isn't in tmux or Orca, or it is a background session not open in any `claude agents` view.
- `remoteControlAtStartup` isn't set in that config dir's `settings.json`.

Stale-bridge disconnects also need a free session (`idle` or `shell`) and an empty box.

**A session the limit stopped was never told to continue.** With Remote Control on, wake waits for the session's new bridge. If the bridge never comes back, it never runs. Get the bridge back (see above) or type `continue` yourself.

**`renew_error`.** The renewal failed for a reason other than a rejected login: timeout (180 seconds), network, or `claude` not found on the service's `PATH`. It is retried on every tick until it works, so the line repeats. Run `claude-rotate check` to see the result per account.

**`owner_unresolved` or `owner_not_enrolled`.** The live token's owner couldn't be checked (no network) or belongs to an account not in the vault. Nothing is written. Enroll the account if it should rotate.

**`all_limited`.** Every account is limited. The log shows the earliest reset. The watcher switches as soon as one is free.

**`limit_inflight_ignored`.** Limit errors dated within 90 seconds after a switch. They come from requests sent before the switch and are expected.

**`rc_restart_failed reason=session did not exit`.** The `/exit` before a `claude --resume` didn't end the session within 30 seconds. Restart it yourself.

## Reference

### Commands

| Command | What it does |
|---|---|
| `claude-rotate login [--email EMAIL]` | Log in to an account in a throwaway config dir and enroll it |
| `claude-rotate enroll [--config-dir DIR]` | Snapshot the account logged in to `DIR` (default `$CLAUDE_CONFIG_DIR` or `~/.claude`) into the vault, after checking the token's owner |
| `claude-rotate status` | Account per watched config dir; for every account: available / limited until / failed (and when it is tried again), and token expiry. Never prints tokens |
| `claude-rotate check` | Renew every idle account now, including limited and failed ones; exit code 1 if any fails |
| `claude-rotate use EMAIL [--config-dir DIR]` | Switch a config dir to an account by hand. While the watcher runs, sessions stopped by a limit are woken |
| `claude-rotate watch [--interval SECONDS] [--port PORT]` | The watch loop (default 15 seconds; 5 seconds while a post-switch guard is active), and the [accounts reading](#the-accounts-reading) on 127.0.0.1:`PORT` (default 8790) |

### Configuration and state files

State lives in `$XDG_CONFIG_HOME/claude-rotate` (default `~/.config/claude-rotate`). The directory is mode 0700 and every file is 0600.

| File | Contents |
|---|---|
| `config.json` | `config_dirs`: the config dirs to watch; `order`: the rotation order of enrolled emails |
| `accounts/<email>.json` | the vault: tokens (`claudeAiOauth`) and account info (`oauthAccount`) per account |
| `state.json` | `limited` (limited-until times), `dead` (failed accounts; `by=probe` when the accounts reader failed it), `renewed` (last renewal), `switched_at`, `on` (the account last seen on each config dir), `guards` (120-second post-switch guards) |
| `readings.json` | the accounts reader's last reading per account: seat, limits, when read, last error, next try |
| `overlay.json` | the [on-screen panel](#the-on-screen-panel-optional)'s size (`collapsed`, `normal`, `expanded`) and position: a screen corner and the margins from it |
| `providers.json` | written by you: the [accounts at other providers](#accounts-at-other-providers) the panel shows |
| `lock` | inter-process lock shared by the watcher and the commands |

Files claude-rotate reads or writes in each config dir:

| File | Use |
|---|---|
| `.credentials.json` | `claudeAiOauth` is read and replaced; other keys are kept |
| `~/.claude.json` (default dir) or `<config-dir>/.claude.json` | `oauthAccount` is read and replaced; other keys are kept |
| `settings.json` | `remoteControlAtStartup` is read |
| `projects/**/*.jsonl` | transcripts: limit and login errors, `bridge-session`, `ai-title`, hand disconnects |
| `sessions/<pid>.json` | session registry: `status`, `kind`, `sessionId`, `bridgeSessionId`, `name`, `nameSource` |
| `jobs/<id>/state.json` | background sessions: `bridgeSessionId`, `bridgeOwnerAccountUuid`, `name` |

### Timings

| What | Value |
|---|---|
| Tick | 15 s (5 s during a guard) |
| Post-switch guard | 120 s |
| In-flight grace for limit errors after a switch | 90 s |
| Limit without `resetsAt` | 5 h |
| Idle-account renewal | every 6 h, 180 s timeout |
| Remote Control settle after a switch | 20 s |
| Bridge missing before reconnecting | 60 s |
| Reconnect retry | 30 s, then 60 s; at most 3 sends per switch |
| Re-read an unknown bridge owner | 5 min |
| `claude --resume` restart cooldown per pane | 30 min |
| Orca CLI call timeout | 20 s |
| Accounts reading | live: statusline cache, else every 5 min; idle: on leaving live, after each reset, else every 5 min; seat every 5 min; one request per 10 s; after a 429 or network error on usage, `Retry-After` or 5 min doubling up to 1 h |

### Log events

Each line is `YYYY-MM-DD HH:MM:SS <event> key=value ...`.

| Event | Meaning |
|---|---|
| `watch_start` | the watcher started |
| `accounts_api` | the accounts reading is served at this address |
| `enroll` | an account was stored in the vault |
| `switch` | a config dir moved to another account (`reason=limit`, `use` or `refresh`, the panel's button) |
| `login_by_hand` | a `/login` in a session moved a config dir to another account; it counts as a switch |
| `refresh_no_account` | the refresh button found no available account in 2 minutes |
| `limit_hit` | a usage limit was found; `fallback=5h` when it had no reset time |
| `limit_inflight_ignored` | limit errors within 90 s after a switch were ignored |
| `all_limited` | no account is available; shows the earliest reset |
| `account_dead` | an account's login was rejected or its slot has no usable tokens (`by=probe`: the accounts reader was refused) |
| `account_recovered` | an account the reader failed has a seat again and is back in the rotation |
| `account_unreadable` | the reader got a 429, another HTTP error or a network error; the last values are kept until `retry` |
| `renewed` / `renew_error` | idle-account renewal succeeded / failed for a non-login reason |
| `vault_refreshed` | a refreshed live token was stored in its own slot |
| `guard_restored` | a token of another account was filed under its owner and the right one put back |
| `guard_account_restored` | `oauthAccount` was put back during the post-switch guard |
| `owner_unresolved` / `owner_not_enrolled` | a live token's owner couldn't be checked / isn't enrolled; nothing written |
| `woke` | the continue text typed into sessions stopped by the limit |
| `rc_reconnected` / `rc_reconnected_bg` | `/remote-control` typed into sessions / agent views of background sessions |
| `rc_already_on` | `/remote-control` answered with a dialog (`dialog=connected` or `not-connected`) |
| `rc_dialog_closed` | leftover Remote Control dialogs closed |
| `rc_stale_disconnected` / `rc_disconnect_failed` | bridges of the old account disconnected / menu option not found |
| `rc_disconnected_by_hand` | you disconnected Remote Control yourself; the session is left alone |
| `rc_restarted` / `rc_restart_failed` | a session was restarted with `claude --resume` / didn't exit |
| `type_failed` | typed text didn't submit; the input box was cleared |
| `rc_last_try` | third `/remote-control` since the switch sent to a session whose bridge still doesn't show; no more until the next switch |
| `draft_kept` | an Orca session's box holds text you typed, not a suggestion; nothing is typed there until it changes |
| `pending_restored` | the watcher started and took back what the previous one still owed |
| `limit_reset_known` | an account held for the 5 hour fallback got its real reset time |

### Caveats

- **The switch applies to the whole config dir.** Every session sharing a `CLAUDE_CONFIG_DIR` moves together.
- **Typing can collide with you.** It waits while the box holds a draft, but if you start typing in the same second, the two can mix. Every nudge counts as a normal turn on the new account.
- **The first turn after a rotation runs on a cold cache.** The new account reads the whole context once.
- **Background sessions need an agent view open.**
- **The generated title can be old.** A session you never named shows the title Claude Code generated, which can stay from an earlier topic. Use `/rename` to control it.
- **A failed account waits 6 hours** before it is tried again, even if the cause went away sooner. `claude-rotate check` tries every account now.
- **It depends on Claude Code's file formats.** Detection reads `apiError`, `error` and `quotaLimits.resetsAt`; Remote Control reads `sessions/<pid>.json`, `jobs/<id>/state.json` and screen text such as "esc to close" and "Disconnect this session". If an update renames them, that part stops until the code is updated.
- **Detection isn't instant.** It polls every 15 seconds.
- **Renewal uses a bit of quota:** one tiny `claude -p` prompt per idle account every 6 hours.
- **Environment variables win.** Sessions started with `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` ignore the credentials file, so rotation does nothing for them.
- **Tokens are stored in plain text** (mode 0600), the same way Claude Code stores its own.
- **CPU on large histories.** Each tick lists every transcript in every watched config dir. With thousands of transcripts this costs a few minutes of CPU per day.

### Uninstall

```bash
systemctl --user disable --now claude-rotate
rm ~/.config/systemd/user/claude-rotate.service
rm ~/.local/bin/claude-rotate            # or: uv tool uninstall claude-rotate / pipx uninstall claude-rotate
rm -rf ~/.config/claude-rotate           # deletes the vault (all stored tokens)
```

The on-screen panel, if you installed it:

```bash
systemctl --user disable --now claude-rotate-overlay
rm ~/.config/systemd/user/claude-rotate-overlay.service ~/.local/bin/claude-rotate-overlay
rm -f ~/.config/claude-rotate/overlay.json ~/.config/claude-rotate/providers.json
```

Your config dirs stay logged in to whichever account was live at that moment.

## Development

```bash
git clone https://github.com/DBC-Juanma/claude-rotate
cd claude-rotate
uv sync
uv run pytest tests/test_overlay.py    # one test file at a time
```

The watcher is `claude_rotate.py` and the panel is `claude_rotate_overlay.py`, one file each, with no runtime dependencies. The tests mock every external service (the OAuth endpoints, tmux, Orca and `/proc`) and never touch a real account.

## License

MIT, see [LICENSE](LICENSE).
