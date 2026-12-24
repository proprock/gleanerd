# Architecture

gleanerd serves one reader on an always-on Mac. It is one Python application
run by launchd, with a local SQLite database and an optional OpenAI-compatible
model endpoint. Scheduled and operator-initiated runs use the same functions.

## Modules

| Module under `src/gleanerd` | Responsibility |
|---|---|
| `sources/telegram.py`, `sources/telegram_folders.py` | Telethon listener for selected channels and dialog folders; history recovery |
| `sources/rss.py` | RSS/Atom polling through the embedded `reader` library |
| `publications.py` | The `Publication` record every adapter emits |
| `storage.py`, `albums.py`, `decisions.py` | SQLite schema, transactions, pending work, Telegram album members, decision journal |
| `processing/repeats.py` | Comparison keys, exact-copy grouping, labeled-fact parsing |
| `processing/candidates.py` | Lexical shortlist of recent stories with match evidence |
| `processing/comparison.py` | Builds the model comparison request from candidates |
| `processing/criteria.py` | Named per-source highlight/ignore criteria |
| `processing/pipeline.py` | Assigns pending publications to stories |
| `processing/diagnostics.py` | Opt-in grouping trace for evaluation scripts |
| `preferences.py` | Topic selection from the interest profile |
| `signatures.py` | Lines a source repeats across its recent posts (footers), left out of topic choice and criteria |
| `digest.py` | Announcements and digest entries with source links |
| `model.py` | `ModelClient`: the single boundary to the model endpoint |
| `export/telegram.py` | Telegram HTML rendering per topic |
| `export/delivery.py` | Editions, reservations, dispatch, retries and recovery |
| `export/mtproto.py` | Publishing through the reader's MTProto session |
| `export/test_run.py`, `export/test_selection.py` | Reversible test exports |
| `export/bot.py` | Bot API client reserved for service messages and the summary's read button |
| `sources/telegram_read.py` | Read button: marks an export's originals read and may delete the export; answers the owner's bot commands and clears the bot chat before each except `/start` |
| `export/commands.py` | Owner bot commands `/info` (unread messages per channel, checked in Telegram), `/status`, `/reactions` (the owner's reactions per output channel), `/delivery` (queues an unscheduled export for the listener) and `/help` (also `/start`), and the bot's command menu |
| `listener_requests.py` | Listener lock and Telegram commands handed to the running listener |
| `reactions.py` | Reader reactions on delivered posts |
| `export/channels.py` | Creation of missing topic output channels (one per title, shared by topics of different folders) and the labeling channel |
| `export/labeling.py` | Labeling questionnaires: answer options, publication and journal |
| `export/trash.py` | Rejected publications for the trash channel |
| `metrics.py` | Per-cycle counters and timings |
| `config.py` | TOML configuration and validation; expands `[rss.lists]` files into RSS sources |
| `app.py` | CLI, cycle orchestration, preview, export and status |

A new source adapter maps its platform IDs, links and cursor to `Publication`
and owns its own polling and recovery rules.

## Data flow

1. **Ingest.** The Telegram listener and the RSS poller store each publication
   before advancing their cursor. Times are stored in UTC. A source plus native
   ID identifies one row. Replaying the same text changes nothing. Changed text
   replaces the stored content, increments the revision and makes the row
   pending again. Only the current content is kept.
2. **Exact copies.** A pending batch collapses publications with the same
   comparison key (text with whitespace collapsed). A plain forward joins its
   original when the stored text matches. Each member keeps its own ID, text
   and link. A recent story whose first version has the same words takes the
   publication as a repeat without inference; links, mentions, hashtags,
   emoji, punctuation and letter case may differ in a post of at least eight
   words, every word may not; a shorter post must match exactly. Telegram's
   forward metadata is final: a forward joins the story holding its original
   or another forward of it, and an original joins the story holding its
   forward, whatever the text (an edited original included). Each grouped
   publication records its wall time in `processing_times`.
3. **Candidates.** Recent stories are shortlisted by shared links (also the
   targets of hidden Telegram text links, kept in `publications.links`), names,
   dates, identifiers and words (`processing.lookback_hours`,
   `processing.candidate_limit`; a zero lookback compares nothing with earlier
   stories). A story whose first report is a post of the same Telegram channel
   is dropped unless the two posts share at least eight opening words or one
   is a forward: such posts were series episodes and roundups, not repeats. Comparison uses each story's first report,
   or its stored first excerpt if an edit replaced that text. With
   `processing.adaptive_candidates`, words and links common to many stories
   lose weight before the limit is applied. A revised publication's current
   story is always offered first.
4. **Criteria.** Named criteria bound to a source are evaluated in one model
   request and cached per revision and rules version. A highlight wins over
   ignore. The decisions are applied to the story at selection. Inputs over
   3,000 characters pass through.
5. **Comparison.** A new report that shares an identifier or link with one
   candidate and has identical labeled facts joins it without the model
   (`evidenced_repeat`). Otherwise the model labels the publication as repeat,
   update, correction, opinion, unrelated or uncertain. When it links a
   publication to a story with several versions, a second check compares
   the publication with the story's first version. A repeat attaches its
   source. An update or correction adds a story version. Anything else starts
   a new story. An edit is compared with its current story first; when that
   story's first report is the same post, the reply may name the post twice,
   and a repeat leaves it the story's first report. Invalid replies and timeouts are counted per revision; after
   three, a new publication starts a separate story (`comparison_fallback`) and an
   edit stays a repeat of the story that already holds the post.
   Other model errors leave the publication pending.
6. **Announcement.** Each new version stores an announcement chosen by
   `processing.announcement_mode`: `lead` (first paragraph, or the second when the first only repeats the
   link label, such as a title line; default),
   `summary` (model-written in the original language) or `excerpt` (a
   model-selected sentence range). A disallowed call or unusable reply falls
   back to the lead. `processing.announcement_max_chars` caps the length.
7. **Selection.** A story is routed among the topics of the input folder of
   its first post. A story whose every publication matched an ignore
   criterion, and none a highlight, is rejected first. A fixed folder
   sends it to its one topic, rejecting it without a `require` marker.
   Otherwise embeddings rank the folder's topics by description plus keyword
   weight; a clear lead decides, and the chat model picks a close call from
   the three closest topics or none, stating its reason first. None goes to the folder's `uncertain`
   topic with `keep_uncertain`, else it is rejected. Each story gets one
   primary topic.
8. **Export.** Each primary topic renders to Telegram HTML parts for its
   configured channel. An edition stores its parts and reserves their story
   versions in one transaction before sending.

A model outage leaves pending work for the next cycle. Network calls stay
outside write transactions, and each result is saved against the revision
that was read.

SQLite connections wait up to five seconds for a lock. A channel's history
recovery retries `SQLITE_BUSY` or `SQLITE_LOCKED` after a five-second
asynchronous pause, retaining any pending fetch failure and its original
Telegram retry deadline. The channel resumes from its committed history
cursor without registering its live handlers twice.

## Model boundary

Requests go to the configured Chat Completions endpoint, one at a time, with
up to five candidates and 3,000 characters per publication. Loopback
endpoints are local. Other endpoints require HTTPS and `processing =
"external"` permission for every publication sent. No proxy or redirect is
used. Classification requests (comparison, criteria, topic) send temperature 0;
summaries and excerpts use the endpoint's default. The model sees short
request-local labels. The application maps them back to story and publication
IDs and checks the cited IDs. Article text is treated as data.

## Languages and links

Russian and English publications are processed in their original language.
A digest entry keeps the language of its supporting publication. For the
first version, an unambiguous upstream Telegram post is linked first, named by
the origin channel title its forward carried (`forward_title`) when that
channel is not a source; copies
and forwards remain as attribution. Updates and corrections lead with their
own source. Links are built from stored sources and labeled with the stored
channel title, the public username, or a generic Telegram label. Each
source has a stored hashtag (`sources.tag`, see `gleanerd.hashtags`) shown
after its name in the message's source line; topics sharing a channel add
their own hashtag there.

## Telegram export

News is published as the reader account over MTProto, using a temporary
owner-only copy of the listener session. Destinations are configured
broadcast channels where the account can post; the listener ignores them as
input. The bot is not used for news.

- **Media.** Album members are captured by source and group ID and combined
  after five quiet seconds. A single-version part can carry the
  representative's album or one exact-text repeat's album. The rendered
  article is the caption of the first item. `export.telegram.single_media`
  keeps only the first attachment. Protected or expiring media is skipped. A
  definitive media rejection sends the article as text; a partial
  confirmation is uncertain and never retried automatically.
- **Code.** `export.telegram.include_code` fetches the representative post and
  adds its preformatted or inline code within Telegram limits.
- **Modes.** `export.telegram.mode = "scheduled"` with `[export.schedule]`
  keys editions by a UTC-aligned interval (one hour by default). `"stream"`
  exports on each nonempty cycle with an edition key derived from the story
  versions. Without a schedule, scheduled mode exports only on request. Both share reservations, backoff and recovery.
- **Delivery.** Connection failures before sending and rate limits are
  retried with backoff. Permanent rejections and ambiguous results show in
  operator status. The export lock lets a restarted sender mark interrupted
  parts uncertain; those are skipped later.
- **Test exports.** One test run per database sends selected or explicitly
  listed versions to a configured test channel. Its journal records every
  confirmed message ID before and after sending, so undo can resume. Test
  exports do not reserve versions or mark them shown.
- **Reactions.** A confirmed message maps to one story version. A change of
  the reader's latest reaction is recorded per check as its symbol, or NULL
  when removed. Failed reads keep previous observations.

## Storage

One application database, `.local/gleanerd.sqlite3`. The `reader` feed cache
and the Telethon session are managed by their libraries.

| Table | Contents |
|---|---|
| `sources` | Kind, native identity, enabled flag, cursor, last fetch, title |
| `fetch_failures` | Current error and retry deadline per source |
| `publications` | Source + native ID, link, times, text, revision, forward reference, media flag, processing state, skip reason |
| `telegram_album_members` | Album members by source and group ID |
| `stories`, `story_sources`, `story_updates` | Stories, contributing publications, and versions with their announcements |
| `candidate_ages` | Age of each story a first revision was submitted with or joined, from the story's first publication |
| `label_batches`, `label_questions`, `labels`, `criterion_labels` | Questionnaires with their summary, their items of the labeling channel, accepted story-version labels, and per-criterion judgments with their origin; each item snapshots the displayed criteria and numbered options and retains the owner's optional reply comment |
| `story_selections` | Topic, relevance and reason per version |
| `publication_criteria` | Cached criteria evaluation per revision |
| `comparison_failures` | Counted comparison failures per revision |
| `delivery_editions`, `deliveries`, `delivery_updates`, `delivery_albums` | Staged editions, rendered parts, covered versions and media |
| `channel_exports` | Export statistics or last-news control anchor, optional separate problem notice, unread/read/delete status |
| `telegram_test_parts` | Test-run journal |
| `telegram_reaction_targets`, `telegram_reaction_observations` | Reaction mapping and history |
| `trash_agreements` | Unmarked trash deletions; ignored when the publication has a completed questionnaire label or the revision has an explicit trash reaction |
| `decision_log`, view `current_decisions` | Decision journal |

The schema is created in one step and versioned with `PRAGMA user_version`.
While the project is in active development, a database with another version
is rejected and must be recreated; there are no migrations.

Blank revisions finish without inference, with skip reason `no_text` or
`caption_removed`. Native edits to delivered posts do not overwrite shown
evidence.

## Decision journal

SQLite triggers record skips, repeats and story selections in
the same transaction as the outcome. Each row has a UTC time, original link,
revision and text hash, story and rules identifiers, matched criteria, topic
and reason, but no article text, prompt or model reply. `current_decisions`
shows one row per publication: its current revision and the first selection
that covered its story version. A criteria match differs from an applied
ignore; only a negative selection counts as a rejection.
See [local review](../README.md#review-processing-decisions).

## Metrics and diagnostics

Each cycle writes aggregate counters and timings by stage to
`.local/logs/processing-metrics.jsonl`, described in
[PILOT.md](PILOT.md#inspect-processing-milestones). Operational log lines
use a local ISO 8601 timestamp with timezone, severity, stage, source or
channel ID and title when known, and a single-line message. Every failure line
(`diagnostics.py`) says where it happened, the channel, source, export, part
or publication IDs involved (with channel titles and feed URLs without their
query), the error class, message and cause, and whether it is retried. A model
failure names its stage, model and publications; a bot error names the Bot
API method and Telegram's description with the token masked. Logs contain no
tokens, session data, publication text or model replies. The opt-in grouping trace and the evaluation scripts are development
tooling, described in [EVALUATE.md](EVALUATE.md).

## Operational scope

Keep the session file owner-readable and credentials outside the
repository. Per-source settings govern storage, local inference and
external processing. Out of scope for the MVP: web interface, media
inference, separate queue service, deep version history and fact
verification.
