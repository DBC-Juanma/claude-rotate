# Overlay: three sizes and drag

The on-screen panel (`claude_rotate_overlay.py`) gets three sizes (collapsed, normal, expanded), two buttons to change between them, and can be dragged anywhere on the screen like a picture-in-picture window. Size and position survive a restart. To take the mouse, the panel stops being click-through.

Grill: `~/.grill-with-ui/sessions/home-juanma-projects-claude-rotate/20261216-100821` (finished 2026-12-16).

## Terms

- **collapsed** (colapsado): the panel reduced to the minimum so the screen is free. Avoid: minimized, hidden.
- **normal**: the panel as it was before this change, one machine row and one row per account. Avoid: compact.
- **expanded** (expandido): the large panel with the machine, process, account and session detail. Avoid: maximized.

## Why

The operator: "quiero poder expandir el overlay y que salga mucha mas informacion y poder minimizarlo a su posicion normal y tambien poder minimizarlo de nuevo para que se colapse y me de la ventana libre, tambien quiero poder moverlo como si fuera p-i-p".

## Locked decisions

None passed the three gates (hard to reverse, surprising, a real trade-off). Every decision below is a routine choice.

## Routine choices

- **Q1, what the expanded size shows** (operator picked all four blocks):
  - machine in detail: RAM and swap in GB, load 1/5/15 min, CPU and GPU temperature, VRAM in use, disk read and write in MB/s;
  - heaviest processes: the 4 highest by CPU and the 4 highest by RAM, grouped by name (`claude ×17  14 GB`);
  - accounts in detail: the third limit (the weekly limit of the model, `weekly_scoped`), when the token expires, how long ago the account was read, and the accounts without a licence with their reason and next retry;
  - sessions: the ones waiting for the operator and the ones working, with their title; the idle ones as a number.
- **Q2, how the size changes**: two small buttons on the separator line. One toggles normal and expanded, the other collapses. Dragging from any other point moves the panel. Rejected: click and double click without buttons (a short drag is mistaken for a click, the single click must wait for the second), and the mouse wheel (fires by accident while scrolling).
- **Q3, what stays on screen when collapsed**: a dot of about 24 px coloured by the worst thing going on. One click brings it back to normal. Rejected: a one-row pill with the five machine numbers (frees little), and nothing at all with a keyboard shortcut (needs a shortcut set by hand in COSMIC and stops warning).
- **Q4, where it stays after a drag**: free, exactly where it is dropped. On a size change the panel corner nearest to the screen edge stays fixed, so it grows inwards. Rejected: snapping to the nearest screen corner (only four places).
- **Q5, acceptance criteria** (operator: "si"):
  - **AC1** Three sizes: collapsed (a dot of about 24 px), normal (as before) and expanded. On the separator line there are two buttons: one toggles normal and expanded, the other collapses. A click on the dot returns to normal.
  - **AC2** Dragging from any point that is not a button moves it, collapsed too, and it never leaves the screen.
  - **AC3** Size and position are remembered across a restart of the service or the session.
  - **AC4** The expanded size adds the four blocks of Q1.
  - **AC5** The collapsed dot is blue when all is well, amber or red with the same thresholds that colour the numbers, and red when no account is left or the watcher does not answer.
  - **AC6** Processes are read only while expanded, so normal and collapsed cost what they did.
  - **AC7** A click on the panel no longer reaches the window under it.
  - **AC8** `--corner` and `--margin` are removed: the position is set by dragging; the first time it appears where it was.

## Verified facts

Since 2027-01-01 the panel is a Wayland layer-shell surface (GTK 3) on the top layer and no longer uses XWayland: XWayland died on 2026-12-31 and COSMIC did not start it again, which left the panel unable to open, and an override-redirect window stayed above full-screen games. The first two facts below are about the X11 window it was before.

- The panel is an X11 override-redirect window on XWayland (`QT_QPA_PLATFORM=xcb`). With `Qt.WindowTransparentForInput` its X input shape is empty; without that flag the shape is the whole window.
- XWayland here runs with `-enable-ei-portal`: synthetic input (`xdotool`, XTEST) is sent to COSMIC's RemoteDesktop portal, which asks the operator for permission. Synthetic clicks therefore cannot be used to test the panel; a real mouse is needed.
- One pass over `/proc/<pid>/stat` of the ~1070 processes of this machine takes about 47 ms in Python.
- `/proc/<pid>/stat` carries the name, the CPU ticks (fields 14 and 15) and the resident pages (field 24); `CLK_TCK` is 100.
- The CPU temperature is `temp1_input` of the hwmon chip named `k10temp` on this machine.
- `/api/accounts` already carries everything the account and session blocks need: per account `limits` (`session`, `weekly_all`, `weekly_scoped`), `token_expires`, `read_at`, `read_note`, `failed` (`reason`, `retry`); per config dir `sessions` with `title` and `status` (`busy`, `waiting`, `idle`, `shell` or none).

## Risks

- AC1, AC2 and AC7 need a real mouse: they are checked by the operator, not by the author.
- RAM is usually above 75 % on this machine, so the collapsed dot will often be amber.
- Process names are the kernel's `comm` (15 characters), and the RAM of a group is the sum of resident memory, which counts shared pages more than once.

## Deferred

Nothing.

## Open threads

None.
