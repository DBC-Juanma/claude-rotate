# Other LLM providers in the panel

The panel shows, in the same list as the Claude accounts, the quota of accounts at other cloud LLM providers, Antigravity (`agy`) first. Each account is an entry of `providers.json` that names a command to run, so a new provider needs no change in the panel. The watcher does not take part: these accounts are shown, never rotated.

The operator simplified the first design on 2027-01-01: one row per account with its provider's icon on the left, in the order there was, without groups, just to know which accounts are available.

## Terms

- **Provider**: a cloud LLM service with its own quota, such as Anthropic or Antigravity.
- **Provider account**: one login at a provider; one entry of `providers.json`.
- **Quota group**: models that share one 5-hour and one weekly limit. agy has two: Gemini models, and Claude and GPT models. The panel does not show them.

## Decisions

Q1 to Q7 were first settled on 2027-01-01; Q1, Q4 and Q7 are as the operator simplified them the same day.

- **Q1**: one row per account. For agy it is the Gemini group. It first showed the group with most quota left, and the operator rejected it the same day: with Gemini used up, the whole Claude and GPT quota made the account look free.
- **Q2** (hard to reverse): an entry holds `name`, `icon`, `command` (argv), `env` (extra variables), `every` (seconds) and `format`: `agy`, built in, or `quota`, the panel's own JSON that any script can print. Rejected: code per provider in the panel (every provider needs a release), and reading them in the watcher (puts a concern that is not Claude's in the rotation daemon). The panel runs what the file says, so the file must be private.
- **Q3**: built-in icons of Claude (Simple Icons, CC0) and Antigravity (LobeHub icons, MIT), which the operator preferred to the Anthropic mark and the Gemini sparkle of the first version; any entry can name its own SVG or PNG file. The icon is the first thing of every row, before the state dot.
- **Q4**: one list with the Claude accounts, in the order it had: the active Claude account first, then every account by when it renews. A provider account that failed or was not read yet has no reset to order by and comes last.
- **Q5**: read at panel start, then every 300 seconds unless the entry sets `every`.
- **Q6**: the collapsed dot and NO ACCOUNT stay about Claude only.
- **Q7**: a row is called by the entry's `name`.

## Formats

`quota`: `{"windows": [{"window": "5h", "used": 40, "resets_at": 1798800000}, {"window": "weekly", "used": 12, "resets_at": "2027-01-04T01:59:39Z"}]}`. `used` is 0 to 100 or null; `resets_at` is epoch seconds, ISO 8601 or null; a missing window shows a dash. Any other window is an error.

`agy`: what `agy usage --json` prints: `command.data.groups[].buckets[]` with `window` (`5h`, `weekly`), `remaining_fraction`, `reset_time` (absent when full) and `disabled` (shown as a dash).

## Acceptance criteria

- **AC1**: one agy row among the Claude accounts, placed by when it renews, with the 5-hour and weekly use and resets of its Gemini group; its dot is the limited ring when that is used up.
- **AC2**: every row starts with its provider's icon: Claude's on the Claude rows, Antigravity's on the agy row.
- **AC3**: an entry added to `providers.json` whose command prints the `quota` JSON adds its row within one refresh, with no restart, and may name its own icon file.
- **AC4**: a provider whose command fails or times out keeps its row with dashes, after the accounts that have a reading, and, expanded, shows the error; the panel keeps drawing.
- **AC5**: the machine numbers keep updating every 2 seconds while a provider command runs.
- **AC6**: the collapsed dot and NO ACCOUNT only look at the Claude accounts.
- **AC7**: `providers.json` is read only when it is private (mode 0600); otherwise the panel says so.
