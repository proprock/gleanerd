# gleanerd

gleanerd is a proposed personal news daemon for a Mac mini M1. It collects selected Telegram channels and RSS/Atom feeds, groups Russian and English coverage of the same event, and publishes digests to owner-managed private Telegram channels, one per topic, with links to the original publications. Digest entries and processing summaries use the language of the original publication. A reader can describe interests and exceptions in a local profile. Substantive updates and corrections remain visible as a story develops.

The design targets one user, Python with uv, local SQLite storage, embedded source adapters and a local OpenAI-compatible model endpoint. The local CLI currently supports a single application cycle.

- [Personal pilot runbook](docs/PILOT.md)
- [Evaluation infrastructure (temporary, development only)](docs/EVALUATE.md)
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

The sample `interests.include` list restricts all topics. Comment out
`include` to allow any enabled topic. Comment out `exceptions` to keep
ordinary exclusions unconditional. Source highlights can still override
them. Changed settings apply to new work, genuine edits before delivery
and pending retries. Settled decisions keep their original profile key.
An unsent selection waits if its topic has no destination.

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
keep_uncertain = true
```

For a curated folder with one enabled topic and no required inclusions,
`keep_uncertain = true` keeps an undecidable topic verdict at normal priority.
It applies at any text length. The default is false. An explicit rejection
still rejects the item. Missing or invalid responses follow normal retry
handling. This does not change grouping, source permissions or past decisions.
The short-post character limit only controls digest preparation.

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
topic. A confirmed ignore can suppress a standalone new item, including one
whose only evidence is a common footer link shared by three or more stories.
Inputs over 3,000 characters bypass model-based criteria evaluation. Exact-copy
links, edits and potential updates to retained stories still proceed.
Suppressed publications stay stored. Changing rules or models does not reopen them. The processing log reports aggregate decision counts
and timing.

To recognize marked ads locally, set
`erid_criterion = "commercial_promotion"` under `[processing]` and define
that criterion in `[criteria]`. This option defaults to disabled. It only
applies where the effective action is `ignore`. A standalone `erid:` token
followed by an ASCII alphanumeric identifier can reject a new post even
when a related story exists. Observation records the proposed match without
suppressing it. Edits, forwards, examples, likely corrections and open-weight
announcements retain ordinary checks. The detector is a heuristic.
Previously accepted items remain eligible.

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

Under `[processing]`, choose how each article is introduced. These options
apply when a new story version is processed. Its prepared announcement is
stored once; changing these options affects subsequent processing only.

```toml
[processing]
announcement_mode = "lead"
announcement_max_chars = 256
```

| Mode | Announcement |
|---|---|
| `lead` | First nonempty paragraph of the original text. This is the default and needs no model. |
| `summary` | A short summary written by the configured model in the language of the original. |
| `excerpt` | A range of complete original sentences selected by the configured model. |

The character limit accepts integers from 1 to 1200 and includes any
truncation ellipsis. Both model modes fall back to the first paragraph
when the model cannot produce a usable result. Set `announcement_mode`
explicitly to override older excerpt settings in an existing configuration.

Telegram links display the channel title saved by the listener. Restart the
listener after upgrading to collect titles for existing enabled channels.
Until a title is available, links show the public username or a generic
Telegram label.

The default Telegram transport is `bot`. Set `GLEANERD_TELEGRAM_BOT_TOKEN`
and give the bot permission to post in each destination channel. To publish
the selected entries immediately, run:

```sh
uv run --locked gleanerd --config .local/config.toml --send-digest
```

Delivery stores rendered parts before contacting Telegram. Repeating the
command resumes eligible retries. Inspect rejected and uncertain parts with
`--status`. They require operator review before any manual resend.

Set `transport = "mtproto"` under `[export.telegram]` to publish as the
existing Telegram reader account. This transport uses its API credentials
and an owner-only temporary copy of its session. The account must have
access to the source and permission to post in the configured broadcast
destination. Undo also requires permission to delete the posts. MTProto
can reuse original albums and verified unprotected, non-expiring single
photos and documents without downloading them. It puts the announcement
and source links below the media as a Telegram caption. Captions are capped
at 1,024 UTF-16 units. A definitive media rejection falls back to sending
the announcement and source links as text.

Set `single_media = true` under `[export.telegram]` to send only the first
copyable attachment in the original order in regular and test exports.
With MTProto the attachment carries the announcement and source links
as its caption. The original link opens the complete post with its
remaining media. The option defaults to false.

Set `include_code = true` under `[export.telegram]` with MTProto to include
the first code block from the original in ordinary exports and previews.
The exporter uses the code verbatim and includes it only when it is at
most 1,000 characters and fits alongside the announcement and links.
Previews with this enabled read the source through the Telegram session.
The option defaults to false.

For a reversible test in one output channel, name its configured topic.
The destination must resolve to a numeric channel ID. The default sample
contains three eligible articles. Use `--test-digest-limit` to choose up to
ten and `--test-digest-with-media` to sample only articles with copyable
attachments. The Bot API transport checks stored album references. MTProto
also checks original Telegram posts for standalone media during sending.

```sh
uv run --locked gleanerd --config .local/config.toml --test-send-digest test --test-digest-with-media --test-digest-limit 1
uv run --locked gleanerd --config .local/config.toml --undo-test-digest
```

To test specific articles, set `--test-digest-source URL` once per
representative Telegram post, up to ten in the order you want them sent.
Each post must represent an eligible article in the selected topic.
The option applies to articles still eligible for delivery. With the
MTProto transport, add `--test-digest-with-code` to show a source code fragment
of up to 1,000 characters, when present, separately from the announcement
within the same message.

```sh
uv run --locked gleanerd --config .local/config.toml --test-send-digest test \
  --test-digest-source https://t.me/example_source/41 \
  --test-digest-source https://t.me/example_source/43 \
  --test-digest-with-code
```

To review exact story versions, use `--test-digest-file PATH` with
`--test-send-digest TOPIC`. List one story ID and positive version number per
line, separated by whitespace. Blank lines and lines starting with `#` are
ignored. The file sets the selection and order, including archived versions,
without changing the original delivery state. It cannot be combined with the
other sample options.

```text
# Story ID and version
sample-story-id 2
```

```sh
uv run --locked gleanerd --config .local/review-config.toml \
  --test-send-digest test --test-digest-file .local/review-stories.txt
```

Set `debug = true` under `[export.telegram]` in the review configuration.
Exports and previews retain the ordinary messages, media and optional code,
and add separate diagnostic messages with numbered source links, publication
times, story ID and version. Times use the system's current local timezone and
the short `DD.MM.YY HH:MM` format; an unknown time is marked `?`. Links in both
formats are ordered by known publication time, with unknown times last. This
order and the `copy` label do not establish original authorship. The time of
an ingested forward is not substituted for an unavailable original's time.
Long diagnostic information may span multiple messages. Debug defaults to false.
Debug information is generated when output is prepared, using the current
system timezone; preview does not store diagnostic timestamps.

Only one test export can be active per database. Undo deletes the text and
every confirmed media item using the destination and transport stored in
the test journal. The articles stay eligible for normal delivery and for
another test. For a bot test, run undo within Telegram's
[48-hour deletion window](https://core.telegram.org/bots/api#deletemessage).
If confirmation was lost or the deletion window expired, inspect the channel
and remove any remaining test messages. Then run `--undo-test-digest
--confirm-test-removed` to clear the local journal.

For incremental delivery, set `mode = "stream"` in `[export.telegram]`
and remove `[export.schedule]`. This enables sending during every regular
cycle, including pending eligible versions on the first run. Preview first.
The default `scheduled` mode sends automatically only with a schedule.

Optional `group_articles = true` in the same section groups articles
within each destination in either mode. A shared pair of capitalized words
such as “Unreal Engine” can form a list. Every article keeps its description
and links. Other articles are sent individually. The default is false.

For scheduled export, add this section to the local configuration. The
default interval is one hour:

```toml
[export.schedule]
interval_hours = 1
```

A normal cycle can send one nonempty edition per interval, aligned to UTC hour
boundaries. It also checks for eligible retries from earlier editions.
The interval is a clock window, so sends near adjacent boundaries can be less
than an hour apart. Without the section scheduled export remains disabled.
Schedule regular invocations of the existing command to run this unattended.

`--preview-digest` shows the destination and HTML currently prepared for the
due edition and any ready retries, without reserving or sending stories. New
sources that arrive before delivery can change the links shown in the final
message. After delivery, repeats are stored for comparison but are not sent
again. Substantive updates and corrections remain eligible for delivery.
`--send-digest` remains the explicit way to publish immediately.

An accepted correction cannot bring back a rejected original. An accepted
unsent original keeps its topic even when a later correction is rejected.
Versions reviewed together share the decision for that batch.

Confirmed delivery is final, including across manual sends, restarts and
route changes. A later edit to the same exported source post leaves the
archived text intact. A separate new report can still supply an update
or correction with a link to the original. Late copies do not republish it.

### Review processing decisions

Use the private local review command from the project directory. It does
no ingestion, inference or delivery. Output is JSON Lines, newest decisions
first, with a default limit of 20. The output includes private source links
and reasons. Keep it out of shared logs.

```sh
uv run --offline --locked gleanerd --config .local/config.toml --decisions 50 --outcome rejected
uv run --offline --locked gleanerd --config .local/config.toml --decisions --outcome accepted
uv run --offline --locked gleanerd --config .local/config.toml --decisions 100 --publication-id 42 --history
```

Replace 42 with a local `publication_id` from the report. Without
`--history` each publication appears once. Filter by `accepted` (selected
for a topic), `rejected` (profile exclusion or applied ignore), `duplicate`
(attached to another story), `skipped` (no text) or `pending` (processing or
selection outstanding). The current report also shows
`comparison_failures` and `last_comparison_error` for that revision.
The count covers failed model replies and timeouts, including failures
before a successful retry. Acceptance describes the saved selection. Use
`--status` for delivery. A criterion match alone does not imply exclusion.

History includes previous final decisions across edits and reevaluations.
Migration captures the available state as `snapshot` at upgrade time.
Subsequent commits are marked `live`. Older overwritten decisions cannot
be reconstructed. See [the decision journal](docs/CODEBASE.md#decision-journal).

### Collect Telegram reactions

MTProto export checks the configured output channels before publishing.
The reader session records its own emoji reactions on messages linked to a
single news version. Each check reads up to 100 tracked messages per channel,
starting with those checked least recently. It stores observed changes,
including removals, and retains earlier observations. A failed check is
retried on a later pass. A reaction added and removed between checks may not
be observed.

To collect reactions without publishing, run the following command. The reader
session must have access to the channel, including when a bot sent the news.

```sh
uv run --locked gleanerd --config .local/config.toml --sync-reactions
```

Messages grouping several news versions do not provide an article-level
signal. Test messages are labeled separately. Reaction history does not
change selection or override manual feedback.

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

Include the optional L68 link regression tests when the private pilot data
is available:

```sh
uv run --locked pytest --l68-data .local/l68
```

The directory contains the frozen export, original publications, owner
labels, release originals, and `historical-context.json`. Its parent
directory supplies `config.toml` with the local model. Tests replay the
stored history in temporary databases and report case and link numbers.

### Processing options and upgrades

The local database upgrades to schema 21 on open. Back up the application
database before upgrading and restart both listener and cycle on the same
checkout. Earlier versions cannot open the upgraded database. Blank posts
stay stored for future captions and attribution. They skip text inference.
New Telegram messages record whether they carry a photo, document, video
or album. A link preview alone does not count. Existing rows default to
unknown. The topic check receives only a flag about the attachment.

Telegram albums settle for five seconds before the next processing pass.
One article carries the distinct captions. Bot API previews show the number
of copyable attachments. The publishing account needs access to the source
channel to copy media. Protected or inaccessible media leave the text and
source link intact.
A confirmed article is never sent again to recover a missing photo. Previously
collected messages are not scanned for albums during migration.

After three invalid comparison replies or timeouts on one revision, the
publication continues to normal topic selection as a separate story.
An edit to an existing story adds a version there. Endpoint outages do
not exhaust this allowance. The review command shows
`comparison_fallback` in the contribution field. A disputed repeat may
also show `denial_conflict` or `location_conflict`. All three still require
a valid topic before delivery.

A first-revision candidate whose current 1,200-character excerpt is
already the start of its own model input sends that text once. The longer
input retains its original limit. The bounded comparison mode, revisions
and other sources retain their separate evidence.

For an isolated synthetic comparison experiment run
`uv run --locked python scripts/evaluate-pilot.py --mode pipeline --dense held-out --skip-disjoint-comparisons --retry-rounds 2 --output .local/disjoint.json`.
This requires a local model. Use a fresh output filename. The flag skips
the entire comparison for conflicting numbered subjects and keeps the
incoming article separate. A real update could lose its association with
the original. Leave `processing.skip_disjoint_comparisons` off in the pilot.

To try the narrower shortlist, set `adaptive_candidates = true` under
`[processing]`. Omit it or set it to false to restore the previous ranking.
See the [comparison results](docs/PILOT_QUALITY.md#adaptive-shortlists)
and [cycle metrics](docs/PILOT.md#inspect-processing-milestones).
