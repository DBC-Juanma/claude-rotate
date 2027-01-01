# Other LLM providers in the panel

The panel shows, under the Claude accounts, the quota of accounts at other cloud LLM providers, Antigravity (`agy`) first. Each account is an entry of `providers.json` that names a command to run, so a new provider needs no change in the panel. The watcher does not take part: these accounts are shown, never rotated.

## Terms

- **Provider**: a cloud LLM service with its own quota, such as Anthropic or Antigravity.
- **Provider account**: one login at a provider; one entry of `providers.json`.
- **Quota group**: models that share one 5-hour and one weekly limit. agy has two: Gemini models, and Claude and GPT models.

## Decisions

Q1 to Q6 were answered by the operator on 2027-01-01. Q7 and Q8 are the recommended options, taken after "no preguntes más".

- **Q1**: one row per quota group; the groups run out independently.
- **Q2** (hard to reverse): an entry holds `name`, `icon`, `command` (argv), `env` (extra variables), `every` (seconds) and `format`: `agy`, built in, or `quota`, the panel's own JSON that any script can print. Rejected: code per provider in the panel (every provider needs a release), and reading them in the watcher (puts a concern that is not Claude's in the rotation daemon). The panel runs what the file says, so the file must be private.
- **Q3**: built-in marks for Anthropic and for agy (the Gemini sparkle; there is no Antigravity logo on disk); any entry can name its own SVG or PNG file.
- **Q4**: a block of its own under the Claude accounts, each provider's rows by when they renew.
- **Q5**: read at panel start, then every 300 seconds unless the entry sets `every`.
- **Q6**: the collapsed dot and NO ACCOUNT stay about Claude only.
- **Q7**: a row is called by the entry's name, then the group when there is more than one: `agy gemini`, `agy cl·gpt`.

## Formats

`quota`: `{"groups": [{"name": "gemini", "windows": [{"window": "5h", "used": 40, "resets_at": 1798800000}, {"window": "weekly", "used": 12, "resets_at": "2027-01-04T01:59:39Z"}]}]}`. `used` is 0 to 100 or null; `resets_at` is epoch seconds, ISO 8601 or null; a missing window shows a dash.

`agy`: what `agy usage --json` prints: `command.data.groups[].buckets[]` with `window` (`5h`, `weekly`), `remaining_fraction`, `reset_time` (absent when full) and `disabled` (shown as a dash).

## Acceptance criteria

- **AC1**: two agy rows (gemini, cl·gpt) under the Claude accounts with their 5-hour and weekly use and resets; the Gemini 5-hour is a dash while it is disabled.
- **AC2**: every Claude row carries the Anthropic mark and every agy row the Gemini sparkle.
- **AC3**: an entry added to `providers.json` whose command prints the `quota` JSON adds its rows within one refresh, with no restart, and may name its own icon file.
- **AC4**: a provider whose command fails or times out keeps its row with dashes and, expanded, shows the error; the panel keeps drawing.
- **AC5**: the machine numbers keep updating every 2 seconds while a provider command runs.
- **AC6**: the collapsed dot and NO ACCOUNT only look at the Claude accounts.
- **AC7**: `providers.json` is read only when it is private (mode 0600); otherwise the panel says so.
