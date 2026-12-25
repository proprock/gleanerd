# gleanerd

gleanerd is a personal news daemon for a Mac. It collects selected Telegram
channels and RSS/Atom feeds and groups Russian and English coverage of the
same event. It filters stories by the reader's criteria and profile, then
publishes them to owner-managed private Telegram channels, one per topic,
with links to the original publications. Entries keep the language of the
original. Substantive updates and corrections stay visible as a story
develops.

It is a single-user Python application using uv, local SQLite and a local
OpenAI-compatible model endpoint.

- [Personal pilot runbook](docs/PILOT.md)
- [Architecture and data flow](docs/CODEBASE.md)
- [Evaluation infrastructure (temporary, development only)](docs/EVALUATE.md)
- [Open tasks](TODO.md) and [completed tasks](DONE.md)
- [Project constraints for contributors and agents](AGENTS.md)
- [License](LICENSE)

## Install

Use Python 3.15 and uv 0.13.x. Install the locked runtime dependencies and
run an empty cycle without network access:

```sh
uv sync --locked --no-dev
config=$(mktemp)
uv run --offline --locked --no-dev gleanerd --config "$config"
rm "$config"
```

The command logs `Received 0 items.` Python callers can use
`gleanerd.app.run_cycle`.

Copy [config.example.toml](config.example.toml) to `.local/config.toml`.
Keep credentials, session files and databases under `.local/`. Run commands
from the project directory. The application database is
`.local/gleanerd.sqlite3`; the RSS cache is `.local/feeds.sqlite3`.

## Configuration

### Sources

An RSS or Atom source has `kind = "rss"` and a feed URL. If a publisher is
unavailable, the cycle imports cached items and reports the source on
standard error; it retries at least five minutes later.

Feeds can also come from named list files, one feed URL per line (blank
lines and `#` comments are skipped; a relative path is read from the
configuration file's directory):

```toml
[rss.lists.it]
file = "gleanerd-rss-it.txt"
folder = "tech"
processing = "local"
keep_uncertain = true
highlight = ["priority_open_weight_models"]
ignore = ["commercial_promotion"]
```

A list takes the same `processing`, `keep_uncertain`, `highlight` and `ignore`
settings as a Telegram folder, and `enabled = false` skips it. `folder` names
the input folder whose topics its feeds use; a `[sources]` entry sets it too.
Once any topic is configured, every enabled source needs it. A criterion that
is not bound is not applied. Each URL becomes an RSS source named from its address without
the scheme, the words `data`, `index`, `rss` and `atom`, and the extension:
`https://techcrunch.com/feed/` is `rss-techcrunch-com-feed`,
`https://xkcd.com/rss.xml` is `rss-xkcd-com`. A repeated name gets `-2`, `-3`. A URL in several lists is one source with the most
restrictive processing permission, and a highlight wins over an ignore. A
source in `[sources]` can still set its own bindings. Restart after editing a
list file.

A Telegram source has `kind = "telegram"` and a public username, numeric
channel ID or private post link. The reader account must have joined the
channel. Input channels can also come from a Telegram folder of the
signed-in account:

```toml
[telegram.folders.tech]
title = "IT"
processing = "local"
keep_uncertain = true

[telegram.folders.tech.topics.opensource]
title = "IT.OpenSource"
description = "open source projects, licenses and their communities"
keywords = ["open source", "license"]
[telegram.folders.tech.topics.opensource.telegram]
channel = "https://t.me/c/1234567890/42"

[telegram.folders.tech.topics.misc]
title = "IT.misc"
uncertain = true
[telegram.folders.tech.topics.misc.telegram]
channel = "https://t.me/c/1234567890/43"

[telegram.folders.mirror]
title = "Mirror"
fixed = true
require = ["Digest of the hour"]
```

The listener resolves folders at startup; restart it after changing folder
membership. Export destinations are never used as input. A channel may
belong to one enabled folder only: the listener stops with the names of both
folders otherwise.

A fixed folder (`fixed = true`) has no topics. Every post goes to one channel
named by `channel_title`, or by `title`, and the model chooses nothing. With
`require`, a post that contains none of the markers (case-insensitive) is
rejected.

A source may set its own route, overriding its folder. `topic` names a topic
of its folder that receives all its posts without topic choice, and `require`
lists markers a post must contain, else it is rejected:

```toml
[sources.mirror]
kind = "telegram"
channel = "https://t.me/example_mirror"
folder = "news"
topic = "technology"
require = ["Digest of the hour"]
```

A source with `rejected = "delete"` keeps its rejected posts out of the trash
channel; their decisions stay stored. The default is `rejected = "trash"`.

Topics belong to an input folder. A story is routed among the topics of the
folder of its first post. A topic is
known as `<folder>.<topic>` (here `tech.opensource`), so each folder may have
its own `misc`, and `title` names the topic, for example after its channel.
`description` (default: the title) says what belongs to the topic, and
`keywords` raise its score. When no topic fits a post, `keep_uncertain = true`
sends it to the folder's topic marked `uncertain = true` (at most one, without
description or keywords); without it the post is rejected, and with
`[export.trash]` enabled it goes to the trash channel.

### Criteria

Name reusable classification prompts in `[criteria]`. A folder or source binds
them by name in its `highlight` and `ignore` lists, and a source can override
or remove an inherited criterion with `disable`. When folders disagree, a
highlight wins.

`[processing].criteria_mode` is `off` (default), `observe` (record proposed
decisions only) or `apply`. In `apply` mode a highlight raises delivery
priority. After comparison, a story whose every publication matched an ignore
criterion is rejected at selection, unless one of them matched a highlight.
A publication without a decision keeps its story. Inputs over 3,000
characters are not evaluated. Changing rules or models does not reopen a
decided selection.

### Model and selection

Set `model.name` to enable grouping, comparison and model-based selection.
Use a literal loopback address for local-only sources. The chat model states
its reason before it names a topic. To reject unwanted posts such as
advertising, bind an `ignore` criterion; the `[interests]` filter was removed
and is refused at load.

Lines a source repeats in at least three of its last 200 posts, such as
subscription footers, are left out of the text a topic is chosen by and of
the text source criteria (`highlight`, `ignore`) are evaluated on.
With `model.embedding` (for example `embeddinggemma:300m` on the same
endpoint), each story is compared with the descriptions of its folder's
topics; a keyword adds `processing.keyword_weight` (default 0.03). A lead of
at least `processing.topic_margin` (default 0.03) over the next topic decides.
A topic with examples also counts its closest example, half and half with its
description: a story the owner marked 👍 in the topic's channel becomes an
example (and stops being one when the 👍 is removed), and labeled texts can be
imported into the `topic_examples` table. Example embeddings are cached there.
Otherwise the chat model picks one of the three closest topics or none, from
a closed list. Without `model.embedding` the chat model picks among all of
the folder's topics. A source the local model may not read falls back to the
first topic whose keyword occurs. Changes apply to new work, edits before
delivery and retries. A topic is enabled unless `enabled = false`.

Under `[processing]`, `adaptive_candidates = true` narrows the candidate
shortlist; see the [comparison results](docs/PILOT_QUALITY.md#adaptive-shortlists).

### Announcements

```toml
[processing]
announcement_mode = "lead"
announcement_max_chars = 256
```

| Mode | Announcement |
|---|---|
| `lead` | First nonempty paragraph of the original. Default; needs no model. |
| `summary` | Short model-written summary in the original's language. |
| `excerpt` | Complete original sentences selected by the model. |

The limit is 1–1200 characters, including any ellipsis. Model modes fall back
to the lead. The announcement is stored when a story version is processed, so
changes apply to new versions only.

### Telegram output

A topic may name its destination in
`[telegram.folders.<folder>.topics.<key>.telegram]` (see above): a numeric
channel ID, a private `https://t.me/c/<channel>/<post>` link or a public
`https://t.me/<username>` link. Invite links are rejected. Several topics may
share one channel; an export then covers them in one summary.

A topic without a channel needs a `title`. Topics of different folders with the
same `title` share one channel (the folder `misc` can have a `society` topic that
feeds the channel of `politics.society`); two topics of one folder may not share
a title. The channel belongs to the first such topic in the configuration order
that already has one, so list a fixed folder before a folder whose topic joins
its channel. A folder of an enabled input must have an output topic (a regular
one, or `fixed = true`); the configuration is refused otherwise, so no post is
rejected for lack of an output. On each start the listener creates
what is missing for it: a private broadcast channel named by the title, the
Telegram folder `[telegram] output_folder` (`GleanerD` by default) holding
it, the service bot as administrator (from `GLEANERD_TELEGRAM_BOT_TOKEN`) and
one reaction per post from 👍 (yes), 👎 (no), 🤔 (unsure), ✍ (to
discuss) and 🥱 (routine: the right topic, not worth reading; the trash channel
lacks it). Created channel IDs are kept in `.local/telegram-channels.json`, so
a renamed title keeps its channel. When Telegram asks to wait, a short wait is
waited out and a long one is logged and retried after it without a restart. Stories of a topic wait until its channel
exists. A removed topic's channel is left alone; delete it by hand.

In the same folder the listener also creates the labeling channel
«Labeling» for the owner's questionnaires (L117). It allows one reaction per
post from 👍 (the shown decision is right), 👎 (it is wrong) and 🤔 (skip a
hard case); a reply with a number names the right answer instead.
The assistant prepares a questionnaire from `scripts/label-candidates.py` and
publishes it with `--label-export FILE`: a JSON list of items with `kind`
(`question` or `assistant`), `story_id`, `number`, `answer` and `reason`. A
question's answer is the alternative to the current decision; an assistant
item's answer is the assistant's own decision. An `ignore` answer can also
specify a `criteria` array of matched ignore names. When either answer is
`ignore`, the questionnaire shows the recorded or proposed matches and lists
the source's applicable ignore criteria as separate numbered answers. Selecting
the shown decision confirms its matches. A reply with one criterion number,
or several criterion numbers separated by spaces, replaces the proposed
matches. A plain `ignore` number records an ignore without criterion labels.
Choosing a topic rejects the displayed ignore matches. Only explicitly
assessed criteria go into `criterion_labels`; other criteria remain unlabeled.
At most 10 questions and 20
assistant decisions are sent, and a new questionnaire waits until the open
one is submitted. The bot's summary ends it with «📨 Submit»: after a
confirmation the press reads the owner's reactions and numbered replies,
stores the labels and any comments, deletes the questionnaire with the replies
and leaves the sources unread. A reply may start with one or more valid
space-separated numbers followed by a comment starting with a letter, such as
`4 5 Two criteria apply`. The text from that first letter is saved with the
question. An invalid numerical prefix stops the submit until the reply is
edited; after a Telegram limit the button stays and a second press only
deletes.

News is published as the Telegram reader account through MTProto, using an
owner-only temporary copy of its session. The account needs permission to post
in each destination, and to delete posts for test undo. The Telegram bot
does not publish news.

A message holds the news of one source. Its first line names that source and
links to it: `https://t.me/<username>` for a public channel, the site root for
a web source, plain text for a private channel. An em space and the source's
hashtag follow, so the reader can tap it to see that source's news. A new
source gets its tag from the first three words of its name, each
capitalized: «The Daily Byte | IT news» becomes `#TheDailyByte`. The tag is
kept when the channel is renamed; `--set-source-tag SOURCE TAG` changes it.
When several topics share a channel, the topic's hashtag (from its title or
key) follows after another em space. Within one export of a topic, each
source's news is kept together, in the order of its first news.

Source links follow each news item, one per line. Each is labeled with the
first sentence of the post in its original wording; a line break ends the
sentence, and `link_title_length` (120 characters by default) caps it. A link
to another source (a repeat or retelling) keeps that source's name:
`Channel: first sentence`. A wrongly attached source is thus visible without
opening it. When a message has no room for every label, links keep the
channel name or a bare `link` label, so no link that fits is dropped; earlier
links get headlines first. Links are ordered by publication time, so the
earliest source comes first; copies are not marked.

`[export.telegram]` options, all false by default:

- `single_media`: send only the first copyable attachment. The original link
  opens the complete post.
- `include_code`: add the first code block of the Telegram original, up to
  1,000 characters, when it fits.
- `debug`: add messages with numbered source links, publication times
  (`DD.MM.YY HH:MM`, local time), story ID and version.

`[export.trash]` sends rejected publications to a trash channel, so false
rejections can be found: `enabled` (false by default), `title` of the channel
the listener creates in the output folder (`SPAM` by default), or `channel`
for an existing one. Each rejected publication of the comparison window is
sent once per revision with its text, source link and reason: `#ignore` with
the publication's matched criteria for a story rejected by them, or `#rejected` with the selection reason. Repeats,
skipped posts and posts kept in an uncertain topic are not rejections.
The owner's reaction on a trash post answers "rightly rejected?": 👎 marks a
false rejection, 👍 a right one. A trash post deleted by «🗑 Read & delete all»
without a reaction counts as a right one (`yes (deleted
unmarked)`): the owner reacts only on wrong rejections and deletes after
reading. A completed questionnaire label for the same publication takes
precedence over an unmarked deletion, even if the publication was edited
or the agreement was recorded before the label. A post whose reactions could
not be read gets no verdict. `--sync-reactions` (or an export) reads them,
`--decisions --outcome rejected` shows them as `owner_reaction` and
`owner_meaning`, and `--status` counts them, to tune the rules. Reactions
are read channel by channel: a Telegram wait of up to a minute is waited out,
a longer one leaves the remaining channels for the next export.

One export run composes at most `batch_size` stories (100 by default) and
sends at most that many messages; the rest waits for the next run. When
Telegram asks to wait, while sending or while reading source posts, the run
waits exactly that long and goes on; only an unrecoverable error stops it.
The command prints the total wait. Failures without a stated wait are retried after a pause that grows with
each attempt, up to an hour.
Such a retry is a problem for the owner: it is printed to the log and
journaled. With `report_problems = true` (false by default) the next summary
of that channel lists the problems not yet shown under «Problems», grouped by
kind with the latest message; a problem without a channel goes to the next
summary of any channel.

`summary` (true by default) makes the bot post a short statistics message below each
nonempty export in every channel: publications decided, duplicates and
rejections in the channel's topics since the previous export to that channel
(a test export counts every topic) and news exported to it, each line only
when nonzero; grouping time for
publications processed in the same window (all topics: total, average and
longest, model calls included) and, after a blank line, how much of the channel
is unread: `Unread: 6 of 450 (2 batches)` counts the news messages of exports
not yet marked read, this one included, of all sent to the channel. A new
export to a channel waits until the previous export's summary is posted, so
each summary stays below its own news. A publication counts once it has a decision, so a
received publication still waiting for processing appears in a later summary. It needs
`GLEANERD_TELEGRAM_BOT_TOKEN` and the bot as a channel admin.
With `summary = false`, the bot attaches the same controls to the last
confirmed news message of the export instead of posting statistics. If
`report_problems = true` and there are problems, the bot posts a separate
problem-only notice and journals it for deletion with that export. The
controls require the service bot in either mode and wait if it is unavailable.
The reader session independently marks each channel with new news as unread,
because posts sent through the reader's own account do not raise its unread
counter. Test exports use the same controls; `--undo-test-digest` also removes
any separate summary.

The export controls have two buttons: «⏫ Top» opens the oldest news message
among the exports of the channel that are not deleted, taken from the database
when the buttons are made, and
«✅ Mark read». The listener answers it (it
holds the reader session, so it must be running): the reader's press marks
each Telegram source of the news in that export read up to its newest original
there, rejected posts in the trash channel included, then the button shows the
time. Telegram marks a channel read only up to one message and never back, as
opening that original from its link would: older posts of the same source,
including those sent to other channels, are marked too, and pressing an older
export after a newer one changes nothing. Only the reader's own account may
press it; after a Telegram flood limit the remaining sources wait for the next
press.

With `delete_on_read = true` (false by default) the action reads
«🗑 Read & delete all» and is drawn red. It processes every export of that
channel not yet deleted that finished no later than this one, oldest first
and this one last. Its confirmation, «⚠️ Delete N exports», names their
number and expires after 30 seconds. «Cancel» or an expired confirmation
restores the buttons. For each export it marks the sources read, saves the
owner's reactions, deletes the other messages, albums and any problem notice,
then the message carrying the buttons last. Saved reactions still count as topic examples and in the rule
review. If Telegram does not return the messages of an export, it is left
in place and its saved reactions are retained. A Telegram limit or error stops it, the summary of
the pressed export keeps its buttons, and the reply states how many exports
were read and deleted and how many remain. Other channels and later exports
are untouched, so «⏫ Top» under a later export may point to a deleted message;
the next export, or «Cancel» under a later one, has the current link.

### Bot commands

The listener answers five commands sent to the bot in its private chat, from
the owner only; other senders and other commands get no reply. Set
`GLEANERD_TELEGRAM_BOT_TOKEN` and write to the bot once.

- `/info` lists the output channels by the news messages still unread and
  undeleted, with the number of exports (batches) they come from, empty
  channels left out and the trash
  channel last: `Политота.Политика  750 (15)`. After an empty line, `Total N (M)`
  sums the messages and batches of the listed channels. The count comes from the
  database. It is checked against Telegram with the unread count of each
  channel in the reader's dialog list (one to three requests for all
  channels), less the «Channel created» service message that Telegram counts as
  unread until the channel is opened. Where that count is zero but the database holds messages, the
  channel is asked for the number of messages it holds, less that service message, instead. A channel where
  Telegram's number differs is marked `⚠ Telegram: N`. A flood wait of up to a
  minute is waited out once; after a longer or second one the channels not yet
  counted are answered from the database and marked `· DB only`. A check is
  reused for 60 s while nothing changed, and the same command is answered at
  most every 5 s.
- `/status` shows the listener, the last scheduled cycle (`⚠` after one
  hour), the model endpoint, failing sources, the delivery queue, problems not
  yet reported, and the warnings and errors of the last 24 hours counted by
  stage from `.local/logs/*.log` (stages and counts only, no message text).
- `/reactions` counts your reactions on the posts of each output channel, from
  the database and over all time: one row per channel (channels no longer
  configured are summed in one `Former channels` row), one column per reaction
  (👍 👎 🤔 ✍ 🥱, `other` if any), then a total. Columns and rows without a
  reaction are left out, and so are posts without one. Only the latest reaction
  on a post counts, test posts are left out, and posts of deleted exports count
  too: their reactions were read before the deletion. A second table gives the
  trash channel's verdicts by rejection reason: `wrong` (👎, a false
  rejection), `right` (👍, or deleted without a reaction) and `other`, sorted by
  `wrong`. Nothing is requested from Telegram; the last line shows when
  reactions were last read (an export or `--sync-reactions`).
- `/delivery` queues an unscheduled export, the same request as
  `--send-digest`: the listener runs it between its other work, under the
  export lock, so it never overlaps a scheduled export. While one such request
  waits or runs, the command adds no second one and says so. The reply only
  confirms the queue; the outcome shows in the channels and in `/status`.
- `/help` (and `/start`, which Telegram sends when the chat is first opened)
  lists the commands in English.

On any of these commands except `/start`, the listener saves the command's
position in the chat, answers, then deletes every message before it from your private chat with the bot, for both
sides and for good, through the reader's session. The command and its answer
stay. A command that gets no answer (an unknown one, or a repeat within 5 s)
deletes nothing. If the cleanup fails, a warning is logged and the next command
clears the chat. Output channels are not affected.

At start the listener also sets these commands as the bot's menu in private
chats (`setMyCommands`). If Telegram refuses, a warning is logged and the
commands still work.

Original albums and unprotected, non-expiring photos and documents are reused
without downloading. The announcement and links become the caption (up to
1,024 UTF-16 units). If the media is rejected, the text is sent alone.
Protected or inaccessible media leave the text and link intact.

Export runs in one of two modes:

- `mode = "scheduled"` (default) with `[export.schedule]` (`interval_hours`,
  default 1): each cycle can send one nonempty edition per UTC-aligned
  interval, plus due retries. Without the section, nothing is sent
  automatically.
- `mode = "stream"`, without `[export.schedule]`: each cycle sends every
  eligible version.

Confirmed delivery is final. Later edits to an exported post do not change
the archived text, and repeats are not sent again. Updates and corrections
remain eligible.

## Commands

All commands take `--config .local/config.toml`.

| Command | Purpose |
|---|---|
| *(no flag)* | Run one cycle: poll RSS, process pending work, export if due |
| `--listen-telegram` | Run the Telegram listener |
| `--telegram-page-size N` | With `--listen-telegram`: posts per history request |
| `--telegram-initial-history N` | With `--listen-telegram`: overrides `initial_history` for one run |
| `--skip-catch-up` | With `--listen-telegram`: read no channel history at start (for frequent restarts) |
| `--status` | Source health and hashtags, pending counts, rejected and uncertain deliveries |
| `--set-source-tag SOURCE TAG` | Rename a source's hashtag (source keys as `--status` lists them) |
| `--preview-digest` | Show destinations and HTML of the next edition without reserving |
| `--send-digest` | Publish selected entries now |
| `--test-send-digest TOPIC` | Reversible test export to a topic's channel |
| `--undo-test-digest` | Delete the active test export |
| `--sync-reactions` | Record the reader's reactions without publishing |
| `--decisions [N]` | Review processing decisions |

### Telegram listener

Set `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` in the environment and place a
signed-in user session at `.local/telegram.session` with mode `0600`:

```sh
uv run --locked gleanerd --config .local/config.toml --listen-telegram
```

A new channel, one without a saved position, imports its posts of the last
24 hours by default (`initial_history_hours`); `initial_history` caps their
number when it is positive. With `initial_history_hours = 0` the channel imports
its `initial_history` latest posts instead, and with both zero it only saves the
position of its latest post, so it starts with posts published after the first
start. With `initial_history_unread = true` the first import also skips
posts the reader has already read in Telegram (the channel's read mark at that
moment); the hours and count limits still apply. Later starts recover newer
history from the saved cursor, not from the read mark, in pages of
`history_page_size` posts. At start the listener reads the dialog list once
(100 dialogs per request) and takes each joined channel, its newest post and
its read mark from it, so only channels with posts after their saved position
read history. With `--skip-catch-up` no channel with a saved position reads
history at that start; the next start without it reads what was missed. If a
channel's history recovery or status write encounters a SQLite lock, the
listener logs the channel and retries after a five-second asynchronous pause.
It resumes from its stored cursor, while the other channel recoveries continue.
Live posts, captions and edits are stored as they arrive. Albums
settle for five seconds before processing.

```toml
[telegram]
# Posts per history request, 1 to 100.
history_page_size = 50
# Hours of recent posts a new channel imports, 0 to 8760; 0 turns the window off.
initial_history_hours = 24
# Without the window: latest posts a new channel imports; 0 only saves its
# position. With the window: the most posts it imports; 0 means no limit.
# A count larger than history_page_size is read in several pages.
initial_history = 0
# A new channel imports only posts unread in Telegram, within the limits above.
initial_history_unread = false
```

While the listener runs it owns the Telegram session: it holds
`.local/listener.lock`, and `--send-digest`, `--sync-reactions`,
`--test-send-digest` and `--undo-test-digest` hand their work to it through
the database and print its outcome, so the reader's session is never open in
two processes (Telegram may revoke a session used twice at once). Details of
a handed-over run go to the listener's log. With `[export.schedule]` the
listener also exports on schedule, and a regular cycle leaves the scheduled
export to it. Requests use the configuration the listener started with;
restart it after changing channels or topics. A second listener is refused.

`--telegram-page-size N` and `--telegram-initial-history N` override these
keys for one `--listen-telegram` run. The initial count applies only to
channels without a saved position.

### Delivery

Delivery stores rendered parts before contacting Telegram, so repeating
`--send-digest` resumes eligible retries. Rejected and uncertain parts appear
in `--status` and need review before any manual resend. A preview can differ
from the final message if new sources arrive before delivery.

### Test export

The test topic must resolve to a numeric channel ID. Only one test export can
be active per database. It does not change normal delivery state. By default it
sends every article selected for the topic, each in its own message, so a
reaction applies to exactly one article.

```sh
uv run --locked gleanerd --config .local/config.toml --test-send-digest test --test-digest-with-media --test-digest-limit 1
uv run --locked gleanerd --config .local/config.toml --undo-test-digest
```

- `--test-digest-limit N`: at most N articles.
- `--test-digest-with-media`: only articles with copyable attachments.
- `--test-digest-source URL`: specific representative Telegram posts, in
  order. Add `--test-digest-with-code` to show their code fragments.
- `--test-digest-file PATH`: exact story versions, one `story-id version` per
  line, `#` for comments. Archived versions are allowed. It cannot be combined
  with the other options.
- `--test-reaction-memory PATH` (development aid, also with
  `--sync-reactions`): a private JSON file that records each test message's
  source links and the reader's latest reactions on it. A later test export
  puts the remembered reactions on a story whose source links are exactly the
  same, in any order, so a replay needs labels only for changed stories. The
  latest label for a link set wins.
- `--test-skip-labeled` (development aid, with `--test-reaction-memory`):
  leave out stories whose source links already have a remembered label, so a
  review shows only new or changed groupings.

Undo deletes every confirmed message recorded in the test journal. If a
confirmation was lost, remove leftover messages by hand and run
`--undo-test-digest --confirm-test-removed`.

### Review processing decisions

The review command does no ingestion, inference or delivery. It prints JSON
Lines, newest first (default 20), including private links and reasons, so
keep it out of shared logs.

```sh
uv run --offline --locked gleanerd --config .local/config.toml --decisions 50 --outcome rejected
uv run --offline --locked gleanerd --config .local/config.toml --decisions 100 --publication-id 42 --history
```

Outcomes: `accepted` (selected for a topic), `rejected` (ignored story, no
fitting topic or missing marker), `duplicate` (attached to another story), `skipped` (no
text) and `pending`. The report also shows `comparison_failures` and
`last_comparison_error`. After three invalid replies or timeouts on one
revision, a new publication becomes a separate story with contribution
`comparison_fallback`; an edit of a post a story already holds adds no version. `--history` includes earlier decisions across edits;
see [the decision journal](docs/CODEBASE.md#decision-journal).

### Reactions

Each export, and `--sync-reactions`, reads the reader's own emoji reactions on
messages that carry a single news version: up to 100 tracked messages per
channel, least recently checked first. Changes, including removals, are
recorded as the reaction symbol itself, without the emoji variation selector;
when several are chosen, the latest counts. A failed read is retried later.
Reactions do not change selection.

## Database version

The project is in active development and does not migrate databases. A
database with a different schema version is rejected on open. Stop the
listener and the cycle, move `.local/gleanerd.sqlite3` aside and start them
again: a new database is created and the listener re-imports recent channel
history. Configuration keys that were removed are rejected with the name of
the key to delete.

## Development

```sh
uv sync --locked
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked ty check
uv run --locked pytest
```

Tests run offline with synthetic fixtures. The optional private regression
replay is described in [EVALUATE.md](docs/EVALUATE.md).
