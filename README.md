# gleanerd

gleanerd is a proposed personal news daemon for a Mac mini M1. It collects selected Telegram channels and RSS/Atom feeds, groups Russian and English coverage of the same event, and publishes digests to owner-managed private Telegram channels, one per topic, with links to the original publications. Digest entries and processing summaries use the language of the original publication. A reader can describe interests and exceptions in a local profile. Substantive updates and corrections remain visible as a story develops.

The design targets one user, Python with uv, local SQLite storage, embedded source adapters and a local OpenAI-compatible model endpoint. The local CLI currently supports a single application cycle.

- [Personal pilot runbook](docs/PILOT.md)
- [Architecture and data flow](docs/CODEBASE.md)
- [Staged implementation tasks](TODO.md) and [completed tasks](DONE.md)
- [Project constraints for contributors and agents](AGENTS.md)
- [License](LICENSE)

## Run locally

Use Python 3.15 and uv 0.13.10 through 0.13.x. From a fresh checkout, install
the locked runtime dependencies with `uv sync --locked --no-dev`. Then run an
empty cycle without network access:

```sh
config=$(mktemp)
uv run --offline --locked --no-dev gleanerd --config "$config"
rm "$config"
```

The command prints `Received 0 items.` and exits successfully. Python callers
can use `gleanerd.app.run_cycle`.

Copy [config.example.toml](config.example.toml) to `.local/config.toml` for a
private configuration. Keep credentials, session files and databases under
`.local/`. The example uses synthetic sources and destinations.

A topic is enabled unless its `enabled` setting is false. Every enabled topic
needs a destination in `export.telegram.channels`. Use a numeric Bot API
channel ID, a private `https://t.me/c/<channel>/<post>` link, or a public
`https://t.me/<username>` link. Invite links are rejected. The CLI validates
the configuration locally before running the cycle.

To poll RSS or Atom, enable a `kind = "rss"` source and set its feed URL.
Run the command from the project directory. Application data goes to
`.local/gleanerd.sqlite3`, and reader owns `.local/feeds.sqlite3`. If a
publisher is unavailable, the cycle imports any items already cached and
reports the source key on standard error.

For live Telegram input, choose broadcast channels under `sources` with
`kind = "telegram"`. Use a public username, a numeric Bot API channel ID,
or a private post link. The user account must already have joined the channels,
and private channels must be known to the Telethon session.

Alternatively, take input channels from a Telegram folder in the signed-in
account. Use the exact folder title and choose a local config key.

```toml
[telegram.folders.tech]
title = "IT"
processing = "local"
```

The listener resolves the folder at startup. It keeps joined broadcast
channels, skips export destinations and reuses existing source keys and
history cursors by Telegram channel ID. Enabled explicit sources keep their
own settings. A channel present in multiple folders is ingested once and
keeps the most restrictive configured processing permission. Restart the
listener after changing folder membership in Telegram.

Name reusable classification prompts in `[criteria]`. A folder or source
can bind criteria by name in its `highlight` and `ignore` lists. If a
channel belongs to multiple folders, inherited criteria are combined and a
highlight wins when two folders give the same criterion different actions.
The source can assign a different action or remove an inherited criterion
in its `disable` list. When configuring an existing folder channel
explicitly, use its current source key to preserve the cursor. Restart the
listener after adding criteria to a folder so it records the membership of
explicit channels too. Criteria do not change source processing permissions.

Set `criteria_mode = "observe"` in `[processing]` to record proposed
decisions alongside the ordinary output. The default `off` adds no criteria
requests. Set `criteria_mode = "apply"` to apply the decisions. A highlight
raises the story's delivery priority when it can be routed to an enabled
topic. A confirmed ignore can suppress a standalone new item. Exact-copy
links, edits and potential updates to retained stories still proceed.
Suppressed publications stay stored and can be reconsidered after a rule
or model change. The processing log reports aggregate decision counts
and timing.

Set `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` in the environment. Place an
existing signed-in user session at `.local/telegram.session` with permissions
`0600`. Then run:

```sh
uv run --locked gleanerd --config .local/config.toml --listen-telegram
```

At startup, the listener imports up to 50 recent posts per newly configured
channel. On later starts it recovers newer history in pages of 50 from the
saved channel cursor. It also stores live posts, captions and edits. It skips any channel
configured as an export destination, even if an input refers to it by another
name or by ID.

Show registered source health and pending publication counts without polling:

```sh
uv run --locked gleanerd --config .local/config.toml --status
```

Source errors preserve the last successful fetch. RSS polling retries on the
first later cycle at least five minutes after the error. A Telegram channel
retries independently while the listener is running. Telegram can request a
longer wait. Cached RSS entries remain available during the retry delay.

Set `model.name` to enable grouping and comparison at the configured model
endpoint. Use a literal loopback address for local-only sources. To update
selection, edit `interests.include`, `interests.exclude`, `interests.exceptions`
or the topic terms and priorities, then run another cycle. Selection records
the rule or model reason for inspection.

Preview Telegram destinations and the rendered HTML parts with their stored source links:

```sh
uv run --locked gleanerd --config .local/config.toml --preview-digest
```

The preview keeps each contribution in its source language. When an extract
from the model is unavailable, it displays a short source excerpt.

To publish the selected entries immediately, set
`GLEANERD_TELEGRAM_BOT_TOKEN` in the environment. The bot needs permission to
post in each destination channel. Run:

```sh
uv run --locked gleanerd --config .local/config.toml --send-digest
```

Delivery stores rendered parts before contacting Telegram. Repeating the
command resumes eligible retries. Inspect rejected and uncertain parts with
`--status`. They require operator review before any manual resend.

For scheduled export, add a daily time and an IANA time zone to the local
configuration:

```toml
[export.schedule]
time = "08:30"
timezone = "Europe/Warsaw"
```

A normal cycle can send one nonempty edition per local date from the configured
time until midnight. It also checks for eligible retries from earlier editions.
Schedule regular invocations of the existing command to run this unattended.

`--preview-digest` shows the destination and exact HTML for the due edition
and any ready retries. A preview of a new edition saves a draft without
reserving story versions or sending anything. The scheduled job reuses the
draft while its entries remain eligible under the same profile and routes.
Later arrivals can join the next edition. `--send-digest` remains the explicit
way to publish immediately.

### Review stories and give feedback

List recent stable story IDs, excerpts and any saved judgments. The optional
count defaults to 20.

```sh
uv run --offline --locked gleanerd --config .local/config.toml --feedback-stories
uv run --offline --locked gleanerd --config .local/config.toml --feedback STORY_ID interesting --feedback-term "space telescope"
uv run --offline --locked gleanerd --config .local/config.toml --suggest-profile
```

Replace `STORY_ID` with an ID from the list. The accepted judgments are
`interesting`, `irrelevant` and `incorrectly-grouped`. A new judgment for the
same story replaces the previous one. Supply an optional phrase for interesting
or irrelevant feedback when you want suggestions. Grouping feedback records the
problem for review without changing the grouping.

Two distinct stories with the same phrase and the same judgment can suggest an
addition to `interests.include`, `interests.exclude` or `interests.exceptions`.
Conflicting judgments for a phrase suppress its proposal. The commands run
offline. To apply a proposal, append the phrase yourself to the indicated
array in the existing `[interests]` section of your private TOML. An inclusion
suggestion applies only when you already use an inclusion list.

Run the development checks with:

```sh
uv sync --locked
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked ty check
uv run --locked pytest
```
