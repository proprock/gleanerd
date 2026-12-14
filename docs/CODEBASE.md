# Proposed architecture

gleanerd serves one reader on an always-on Mac mini M1 with 16 GB of shared memory. Run one native Python application under launchd. The configured model endpoint may run separately. Use the same application modules for a scheduled run and an operator-initiated run.

## Boundaries

| Proposed package under src/gleanerd | Owns | Contract |
|---|---|---|
| sources | Selected Telegram channels via a Telethon user session, RSS/Atom polling via the embedded reader library | Emit publications with source ID, native ID, publication time, text, original link and optional forward reference |
| storage | SQLite tables, uniqueness, transactions and retention | Store publications, read pending work, update stories and delivery state |
| processing | Text normalization, duplicate candidates, event grouping and comparison with previously shown facts | Turn a publication into a story or an update with supporting publication IDs |
| preferences | Local editable topic names, priorities, free-text interests, exclusions and exceptions | Rank a story and select its primary topic and optional secondary tags |
| model | Timeouts, input limits and validation for the configured OpenAI-compatible endpoint | Compare candidates, assign topics and summarize selected content |
| export | Formatting, Telegram bot credentials, destination and delivery state | Render selected stories with source links and publish them |
| app | Configuration, scheduling, shutdown and operator commands | Coordinate the modules and isolate failures per source |

The source interface accepts partial metadata. A future Reddit or Threads adapter maps platform IDs, links and its own cursor to that interface. Each adapter owns its polling and recovery rules. The future discovery service can submit publications through the same boundary. A future newspaper can read selected stories, links, interests and explicit feedback through application functions. Introduce a versioned external API when a second process needs it.

## Data flow

1. Receive Telegram updates or poll a feed. Persist each publication before advancing the application cursor. Store UTC times and keep the original link separate from normalized keys.
2. Select pending publications in bounded batches. Collapse repeat ingestion by source and native ID. An edited item with changed text replaces the stored text and becomes pending again. Keep the current content only.
3. Match exact text or an unmodified forward. A forwarded post with added commentary, a shared URL or a partial copy is a candidate for comparison. Preserve distinct source links.
4. Shortlist recent stories by shared links, names, dates, identifiers and lexical overlap. For sparse or cross-language matches, test a small local multilingual encoder against this baseline before adding it. Until then an unmatched translation may appear twice.
5. Give the model the candidate story and incoming text. Distinguish repeat, material update, correction, opinion and unrelated event. A correction or substantive new fact can reopen a delivered story. Present conflicting claims with attribution. Preserve uncertainty by showing the incoming item separately.
6. Apply the editable interest profile. Select one main section to avoid duplicate delivery of a multi-topic story. Generate a short description grounded in the supplied text. Resolve source IDs to stored links in application code. If output is unusable, show an original excerpt with its link.
7. Save the selected content before export. Delivery runs independently of ingestion. A model outage leaves pending work available for retry.

Within a pending batch, exact-copy groups use a nonempty comparison key
formed by collapsing whitespace. A plain forward can join its original
when their stored text has the same key. Changes to numbers, units, negation
or commentary leave separate inputs for comparison. Each member keeps its
own publication ID, original text and source link.

Candidate retrieval reads processed stories with recent supporting publications.
The lookback is measured from when the application retrieved the publication.
`processing.lookback_hours` sets the window and `processing.candidate_limit`
caps the shortlist. A match carries the shared links, names, dates, identifiers
and words as evidence. If an incoming publication names a formal reference,
shared names alone are insufficient. A candidate needs a shared link, shared
identifier, both a shared name and date, or three shared words other than the
matched names. If both sides cite distinct letter-prefixed notice IDs, the
candidate needs a shared link or stronger lexical evidence: a shared name
and at least five shared words beyond the matched names. The check considers
recent publications for the whole story, since a retelling can omit its ID.
Retrieving a candidate leaves the publication pending.

For private investigations, `scripts/evaluate-l68.py --diagnostics` adds
grouping events to its JSON report. Events identify the retrieved candidates,
the authorized shortlist, the model's parsed proposal and final decision,
fast matches, failures and saved assignments. An additional read-only search
reports up to five candidates, without changing the configured shortlist.
The events contain identifiers but no publication text or raw model response;
the report is private and must stay outside version control. The trace is
opt-in and does not change ordinary processing or persist automatically.

Model requests use the configured Chat Completions endpoint. A model name is
required to enable inference. The adapter sends one request at a time, with up
to five comparison candidates and up to 3,000 characters per publication.
`model.timeout_seconds` controls network timeout. Local inference accepts
literal loopback addresses. Non-loopback endpoints require HTTPS and explicit
`processing = "external"` permission for every publication sent. The adapter
uses no proxy or redirect. Disabled and unknown sources do not enter inference.
The model receives short request-local candidate labels. The application maps
validated labels back to stable story IDs and checks the cited publication
IDs. A retry after a counted failure also uses short publication IDs,
validated against the current request before mapping back to storage IDs.
An unavailable endpoint leaves stored pending work ready for retry.

The source criteria evaluator normally uses a single authorized loopback request
for all applicable named prompts. It stores one current evaluation per
publication. The cache key includes the publication revision, configured
prompts, actions, model and endpoint. A valid highlight wins simultaneous
ignore matches. A positive ignore can propose exclusion. A miss or
uncertainty permits ordinary processing. A failed request produces no cached
decision, and an evaluation racing a publication edit cannot apply to the
new revision. The database keeps criterion names and the rules version
rather than the prompts or replies. In apply mode a confirmed ignore can
suppress a new group when no stored candidate is available. A single new
non-forward may also qualify when adaptive ranking removes the entire
candidate pool as reused URLs without other evidence. Inputs longer than
3,000 characters pass through without a partial criteria decision. The publication
and its decision remain stored. Changing the model, bindings or criteria mode leaves settled suppressions intact. A processed,
highlighted copy can make its story eligible for selection and raise its
priority. The ordinary topic router still needs an enabled destination.

The optional `processing.erid_criterion` names a configured advertising
rule. Only sources binding that rule to ignore use the local matcher.
The setting participates in the rule cache key. It checks the full text
before the model length limit. A case-insensitive ERID label, colon and
ASCII alphanumeric token qualify, with optional horizontal spacing.
Common example or quotation prefixes, correction cues and model weight
mentions defer to ordinary evaluation. Edits and forwards also defer.
In apply mode a new unassigned group can skip comparison despite existing
candidates only when every member independently qualifies and has a stored
ignore decision. Exact history matches still retain attribution. Decisions
use the usual criterion name and `criteria_ignore` reason. Aggregate
`erid_matches` and `ignore_erid` counters record local matches and groups
without logging identifiers.

Pending batches are assigned to stories when inference is enabled. Exact
repeats attach their source without opening another story update. Candidate
retrieval and exact historical matches compare each incoming publication
with the first report of a story. Recent activity determines which stories
are eligible, and later reports supply no search evidence. If an edit
replaced the first report's text, retrieval uses the stored first excerpt.
A material update or correction adds an eligible version with its contributing
publication and a bounded excerpt. Comparison uses the authorized current
excerpt and previously shown facts. When the model proposes linking another
publication to a story with several versions, a separate check compares
only that publication and the authorized, nonblank first version. A negative
decision starts a separate story.
When a model labels a lower-ranked candidate as a repeat, the pipeline
compares it once more on its own. An unrelated or uncertain confirmation
keeps the incoming publication separate; a confirmed update or correction
is retained as a new version. A timeout uses the ordinary retry policy.
Identical bounded text for the same publication
is sent once per candidate, with the current excerpt taking precedence.
Different text from a prior revision and evidence from other publications
are retained. Uncertain decisions and distinct opinions become separate stories. Schema 14 tracks comparison failures and the last failure category for
the most recently failed revision per publication. Only invalid model
responses and timeouts count. A stale revision cannot consume an attempt
for a newer edit. After three such failures, a new input starts a separate
story and a previously linked edit gets a new version in its original
story. No additional inference runs within that attempt. Permission errors,
invalid local inputs and connection failures do not count.

A model repeat with one-sided denial wording, mismatched district or
industrial park numbers, conflicting simple place names in opening
announcements, divergent versions of a shared named product or a
one-sided additional quantity follows the same separate-story or edited-version path.
The same applies when one text explicitly announces a collection of all
episodes and the other explicitly announces a single episode, provided neither
text contains both cues. This rule does not infer a conflict from topic alone.
The check compares the incoming text to the candidate support. It does
not infer geography or translate place names. It can retain extra articles.
Updates and corrections classified by the model are unaffected.
One narrow exception preserves attribution for a model repeat that adds
a quantity. A new, non-forwarded first revision must share a hyphenated
notice ID unique to one story across the entire retrieval window and the
same single numbered place. The supporting publication must be the shown
first version of that story. The application adds a new update and counts
`linked_expansions`. The shown text remains archived.

Selection stores relevance, one primary topic, secondary tags and a short
reason. The local rules match phrases in the story excerpt with case and
punctuation normalized. Exceptions take precedence over exclusions, and
topic priority breaks ties between matching topics. An authorized loopback
model can interpret unresolved free-text rules, including a paraphrased
exception. When a literal exclusion blocks a known local route, the
model must identify a configured exception to restore that route. A
topic alone is insufficient. A highlight bypasses this exclusion.
Single-topic decisions request a boolean and a reason. The application
supplies the only possible key, no secondary tags and binary relevance.
If the model cannot resolve a story with an explicit exclusion,
the application saves that exclusion and its reason. Profiles stay local. Selection is driven by new or changed
versions, genuine retries and late highlights on unsent versions. Profile
hashes are retained for audit only, including legacy scoped hashes.
Telegram staging filters by current destinations and checks reservations
inside the write transaction. Confirmed versions stay archived. Native edits
to delivered posts and their repeats do not overwrite comparison evidence.
A later correction from a separate post can cite the original without
evaluating new criteria against the archived source.

Schema 17 stores nullable `publications.has_media`. Telegram photos,
documents (including videos) and albums set it to true, ordinary text
and link previews to false. Older rows and other adapters default to
unknown. A newer edit with unchanged text can update attachment metadata
without reopening processing. Archived publications stay immutable.

An enabled folder's `keep_uncertain` flag applies to its resolved source
IDs. Membership in any opted-in folder suffices. For a single topic with
no mandatory inclusions, an unresolved local topic can use a three-way
selection request with the attachment flag. A validated null `selected`
with a reason retains the item, records the reason and increments
`model_selection.kept_uncertain`. A malformed reply remains a failure.
An active ignore match or missing required criteria evaluation prevents
this fallback. Existing exclusion and exception handling still applies.
No media content goes to the model. The selection key records the option
for future decisions. Changing it does not enqueue old versions.

`processing.announcement_mode` chooses how to describe each selected update.
`lead` is the default and displays the first nonempty paragraph, using blank
lines as paragraph boundaries. `summary` asks the model to write a concise
description in the publication's language. `excerpt` quotes a model-selected
sentence range. A disallowed model call or an unusable reply falls back to
the lead. `processing.announcement_max_chars` limits the result to 1–1200
characters, including any truncation ellipsis, and defaults to 256.
Prepare and store the announcement when the story version is processed.
Changing announcement settings affects subsequent processing, not existing
versions. Old versions without a stored announcement use a fixed lead fallback
without calling a model or modifying their records.

Older settings remain available for existing configurations without the
new announcement settings. `processing.direct_excerpts` bypasses generation
for an entire unchanged source of at most 280 characters ending in sentence punctuation without
a raw URL. An explicit `processing.direct_excerpt_max_chars` (0–1200)
overrides that flag. Zero disables direct copying. A positive limit applies
to the complete matching source after URL removal and whitespace folding,
even without terminal punctuation. Truncated source prefixes do not qualify.
Attribution and delivery eligibility use the usual path.

The sentence-range mode, also enabled by legacy `processing.indexed_excerpts`,
splits the stored excerpt at whitespace
after sentence punctuation and excludes an incomplete tail. It keeps
lowercase Russian or English continuations after periods and city names
following `в г.` with their preceding text. This heuristic may join a
lowercase sentence to its predecessor. If a sentence
fits the sentence selection budget, the model is asked for a representative
sentence or range. For a single sentence with a pronoun or demonstrative
reference, the adapter may include up to two contiguous preceding sentences
within that budget. Explicit correction and denial cues inhibit expansion.
The adapter verifies the publication ID and range, then quotes the original
sentences. See
`tests/test_indexed_excerpts.py` and `scripts/evaluate-excerpts.py`.

The local feedback commands read story IDs and store one judgment per story
in the application database. Agreement on a phrase across at least two
stories can suggest a profile edit. Grouping judgments and conflicting votes
do not produce filter rules. Suggestions read the current TOML and leave
applying the edit to the reader.

Digest entries use a bounded description of the corresponding material
update. The renderer resolves links from stored publication IDs. For
corrections, the correction's text and link come
first, while earlier coverage remains available through its stored links.
For an unedited correction whose stored prefix still matches, the renderer
can quote the closing correction directly when an explicit correction cue
occurs beyond the prefix. The complete closing passage must fit 280
characters, end in sentence punctuation and contain no raw URL. Other
inputs keep the ordinary excerpt path. The digest metric
`late_corrections` counts these local extracts.

A failed comparison or semantic selection yields its turn to unattempted
work in the next bounded batch. A Telegram forward can match the canonical
channel-and-post ID even if the original link uses a public username.

## Topic channels and languages

The owner creates private Telegram channels, grants the export bot posting access, and maps each enabled topic key to a Telegram destination in local configuration. Validate that mapping before export. Send each story to its primary topic only. Secondary tags remain available for classification.

Example local configuration (TOML, illustrative destinations):

```toml
[export.telegram.channels]
technology = -1001234567890
science = "https://t.me/example_science"
```

Use a numeric Bot API chat ID for a private channel. For convenience, also accept a copied private post link such as `https://t.me/c/1234567890/42`: use the channel component to derive the Bot API chat ID and discard the message ID. Normalize a public channel link to `@username`. Reject invite links and missing topic mappings before sending, reporting the affected topic without printing the invite token.

Process incoming Russian and English texts directly. Keep each digest entry in the language of its supporting publication. A topic channel can contain both languages. For a cross-language repeat, retain the selected original and link the other coverage. If another source adds a material fact or correction, summarize that contribution in its own language and attach its link.

For the initial digest entry, a Telegram forward reference from the
representative publication or its exact copies identifies the upstream post.
Place an unambiguous upstream link first, including when that post was not
ingested. Use the stored public URL when the matching original belongs to the
story. Keep copy and forward links for attribution. Material updates and
corrections keep their own contributing source first.

Schema 19 stores the channel title alongside its Telegram source record.
The listener refreshes the title when it resolves the channel. The title
labels the existing link. A public post without a stored title uses the
channel username, and a private post uses a generic Telegram label.

The export formatter builds one sequence of Telegram HTML parts per primary
topic. It escapes publication text and link attributes, splits between
entries and shortens oversized entries while retaining the representative
source link. Secondary topics do not add destinations.

## Persistence and recovery

Use a local application SQLite database. Keep reader's feed cache and Telethon's session under their own libraries' control. Import cached feed entries idempotently so a crash between cache update and import is recoverable. Suggested application records:

| Record | Minimum state |
|---|---|
| Source | Kind, native identity, enabled flag, application cursor, last successful fetch and optional display title |
| Publication | Source + native ID (unique), original URL, dates, latest text/hash, source language, forward reference, processing state |
| Story | Stable ID, current short description, topic, relevance and update number |
| Story source | Story ID, publication ID, contribution such as repeat or correction |
| Delivery | Destination, edition or story update key, rendered payload, status and returned message ID |
| Feedback | Stable story ID, current judgment and optional profile phrase |

The RSS adapter refreshes each enabled feed through reader and then streams
its cached entries into the application database, even after a failed refresh.
The shared `gleanerd.publications.Publication` record keeps the feed entry ID,
original link, publisher-supplied publication time, and reader's retrieval
time. A missing publication date stays unknown. Replaying a cached entry
does not count as a newly received item unless its text changed.

The Telegram adapter listens for new messages and edits in selected broadcast
channels through an existing user session. Links refer to the channel that
posted the item. When a forward identifies another channel and message ID,
the adapter stores that reference separately from the posting channel's own
text and link. The listener excludes configured export channels by resolved ID
and active usernames.

The listener can resolve configured Telegram dialog folders at startup.
It stores the resolved membership in a private local snapshot for the
separate processing and export cycle. The configured folder policy controls
processing, and Telegram peer IDs preserve existing source keys and cursors.

The first storage schema lives in `gleanerd.storage`. Register each source
before saving its publications. A source key is bound to its original kind and
native identity. A source and native item ID identify a single row. Replaying the same text preserves the stored row and its processing
state. Changed text replaces the previous content and metadata, increments
the revision and makes the row pending. Timestamps supplied to storage must
include a time zone and are stored in UTC.

Read pending publications in bounded batches. Compute the result outside
SQLite, then save it with the pending revision that was read. The save returns
false if that revision has been replaced or processed. A successful save updates
the story, the publication's contribution and the processing state in the
same transaction.

Persist a story change and the publication's processed state in one transaction. Keep network calls outside write transactions. Use a single application writer and bounded work batches. Compare against a configurable recent window. Expire old content in batches and keep delivery keys at least as long as replay is possible.

On startup, the Telegram listener recovers selected channel history in pages
of 50. A channel with no cursor starts with the latest page. The application
stores each page and advances its cursor in one transaction. Live events
leave that cursor untouched. A server-requested wait delays the same page
before retrying it. Compare Telegram's edit timestamp before replacing stored
text so an older history result cannot undo a live edit. RSS recovery is best effort from the feed and local cache. If an entry vanished before polling, accept the gap. Limit retrospective imports on first startup.

Each source records successful fetch time separately from the current error
and retry deadline. The operator status reports these fields and pending
counts without contacting publishers. Failed RSS refreshes still allow
cached imports and the pending processing step. Telegram channel resolution
and history retries run independently within the authenticated listener.

Export stores an edition, its rendered parts and their story versions in
one transaction. Each version is reserved once. A successful response saves
the Telegram message ID and marks the corresponding versions shown together.
The sender uses the configured bot token only with Telegram's official HTTPS
endpoint. Set `export.telegram.transport` to `mtproto` to send as the reader
account. The MTProto sender uses the existing credentials and an owner-only
temporary SQLite backup of the reader session. The backup reads the
listener's session file and Telethon writes export session state to the
temporary copy. Restrict destinations to configured broadcast channels
where the account can post.

Connection failures before transmission and explicit rate-limit
rejections are retried with backoff. Permanent rejections and ambiguous
responses are available for inspection in operator status. The export lock
ensures a restarted sender can mark interrupted in-flight parts uncertain.
Uncertain parts are skipped on future runs.

Stream mode runs the immediate export path on each regular cycle. Its
edition key fingerprints the sorted story versions. It uses the same
delivery reservations, backoff and recovery as a manual export.

Schema 18 adds `telegram_test_parts` for one active test run per database.
The test uses the standard selection, descriptions, Telegram HTML renderer
and caption-free album copy. Its journal stores the numeric destination and
all output message IDs for each request. A row is inserted before sending,
leaving a null ID list if the process or confirmation is interrupted. A
partial album response retains every confirmed ID. The test does not write
edition reservations or advance `shown_at`. Send and undo hold the export
lock. Undo removes each journal row after successful deletion, so a retry
can resume after interruption. Unknown sends require manual reconciliation.

An explicit test list resolves exact story IDs and update numbers from the
local database before contacting Telegram. All entries use the requested
configured test destination and the list order. It reads stored versions,
including already delivered ones, and uses the ordinary reversible test journal.
Debug rendering adds numbered source lists and story/version messages to
ordinary output. Both ordinary and
debug rendering include versioned source publications only from the selected
version and earlier versions. Repeats and verified forwards can still supply
links. Confirmed Telegram deliveries use the stored rendered contents.

Schema 20 stores the transport with each test journal row. The undo command
uses the recorded transport and destination even if the current transport
setting has changed. Explicit source selection accepts up to ten eligible
representative Telegram post URLs for the requested topic and preserves
their order. An explicit-source MTProto run can also show a source code
block separately from the announcement in the same article message.

Optional article grouping runs after routing. A group shares one adjacent
pair of capitalized words of at least three characters each. This heuristic
can miss translations or join articles sharing generic title words. It
only changes presentation. Telegram size limits still split lists. A part
stores its distinct topic keys separated by commas (excluded by the key
grammar). Preview and retry require every key to still route to the stored
channel. Grouping is applied when preparing output.

Each scheduled edition uses a UTC-aligned interval as its key, one hour by
default. Schedule configuration is absent when automatic export is disabled. Preview
and export share the formatter. Previews do not reserve versions or cache
rendered payloads. Sources arriving before staging can appear in the export.
Staging records the payload for reliable delivery and retries.
A restarted process can resume due parts of a staged edition independently of
the original interval.

## Operational scope

Keep the session file owner-readable only and credentials outside the repository. Restrict subscription lists explicitly, exclude output chats from input and suppress message bodies in normal logs. Per-source settings govern storage, local inference and external processing. Review source terms for the intended use before enabling the relevant processing mode. Input text is untrusted data and the model has no tools or access to credentials.

Use small contexts, one inference request at a time initially, text and captions only. Measure daily throughput and backlog age on the target Mac before selecting a model or increasing concurrency. No web interface, media inference, separate queue service, deep version history or exhaustive fact verification in the MVP.

## Processing safeguards and metrics

Schema 12 adds `publications.skip_reason`. A blank revision is completed
without inference or a new story. Its reason is `no_text` for a new post
or `caption_removed` after an edit. A later text change resets the reason.
Pre-existing empty stories stay stored and leave the selection queue.
Earlier shown evidence survives an empty edit. A captionless Telegram
forward can contribute a link to the original at rendering time by matching
its stored channel and post reference in either arrival order.

With `processing.adaptive_candidates = true`, rank before applying the
configured limit. Downweight words common across competing stories.
A link shared by three or more stories loses its anchor weight unless it
identifies an input or supporting publication or an explicit forward.
A common URL alone cannot establish candidacy. Keep anchors and candidates
within four points of the strongest candidate, subject to the limit.
Without anchors, apply that margin in the original lexical order. The
existing edit target is inserted separately. The default remains false.

Before model comparison, a new authorized report may join one unambiguous
candidate on shared identification and identical labeled facts with
reordered rows, or an isolated product/version heading in either order
with identical remaining text. The check also requires the full current
contribution to agree. Ambiguity, edits, changed claims and free-form
retellings use ordinary comparison. The `evidenced_repeat` stage records
bypasses and fallbacks separately. See [cycle metrics](PILOT.md#inspect-processing-milestones).

## Telegram reaction feedback

Schema 21 maps a confirmed output channel and message ID to one story version
in `telegram_reaction_targets`. Delivery confirms the mapping in the same
transaction as the message ID. For albums, new deliveries can map each confirmed
item. Migration can recover the single reported message ID from older regular
deliveries. A message shared by several stories has no article mapping.

`telegram_reaction_observations` records changes in sorted sets of emoji and
custom emoji IDs chosen by the reader session. Empty sets after a nonempty
observation record a removal. Incomplete or unavailable Telegram reads leave
previous observations intact. The observation time is the time of the check.
Test messages are flagged and their history survives undo. Legacy test messages
need a separately verified mapping because the old journal stores only message
IDs. Reaction data is independent of manual judgments and selection.

## Decision journal

Schema 13 adds the SQLite view `current_decisions` and table `decision_log`.
The view shows one row per publication using its current revision and the
selection for its own story version. Schema 16 reads earlier decisions
from the journal for both review and delivery. A version uses the first
selection that covered it, including versions first processed together.
The latest answer at that selection number wins if a late highlight
changed it. Without a recorded earlier decision, the current selection
still covers an undecided version. Earlier reports retain their original
topic even when the new report changes topic or gets rejected. The journal
continues to record new decisions only for affected contributors. Preserve
this evidence during retention. After a profile change,
earlier selections remain visible with their saved profile key until
replaced. An edit awaiting processing, an invalidated selection or a story
without a selection is pending. A criteria match is distinct from an applied
ignore. Only suppression or a negative story selection counts as rejection.

SQLite triggers record committed skips, suppressions, repeats and story
selections in the same transaction as the outcome. A story-level selection
applies to its contributing publications. A repeat gets its own attribution
decision. The journal tracks selection and reselection independently of
Telegram delivery. Read events in descending ID order. Each row includes a
UTC recording time, original link, revision and text hash, available story
and rules identifiers, matched criteria, topic and reason. Article bodies,
prompts and raw model responses are not copied into the journal. Earlier
text is not recoverable from a hash. The current text can be joined from
`publications` by publication ID and matching revision. The history follows
the publication's lifetime.

On migration each available final outcome is recorded once as a snapshot.
The recording time refers to the snapshot itself. Pending work stays in
the view until resolved. Normal cycle logs continue to contain aggregates
only. Use [local review](../README.md#review-processing-decisions) for details.

### Telegram albums and delivery in schema 15

The adapter captures `grouped_id` before empty-message filtering. The
`telegram_album_members` table preserves each source/message pair and the
source peer needed for server-side copying. Group only by source and group
ID. After five quiet seconds the next batch combines distinct captions in
message order, anchored to the first caption's native ID. An album without
text remains queryable there without entering inference. Replays and new
photos with unchanged text do not create a revision. Staging freezes the
source and membership. New copy restrictions still apply to pending media.

Use the representative's album or one processed exact-text repeat in that
story. Keep grouped articles in order and isolate each article with media.
With `export.telegram.single_media` enabled, retain only the first eligible
attachment in source order. The original links stay in the rendered article.
With `export.telegram.include_code` enabled, retrieve the representative
Telegram post during MTProto preparation. Prefer a preformatted entity,
then inline code. Escape the result as HTML and keep it only within the
code, message, and caption limits.
Resolve message IDs from storage when preparing a delivery. With MTProto,
use the rendered article as a caption on the first attachment in a single
request and keep the remaining items captionless. A self-parent row in
`delivery_albums` identifies this combined delivery. A definitive media
rejection sends the caption as text. For Bot API delivery, preview displays
attachment counts, and the media have a separate delivery row. After the
text is confirmed, [copyMessages](https://core.telegram.org/bots/api#copymessages)
preserves album grouping, including the single remaining item case. Removing
captions avoids duplicate text and caption length limits. This avoids
downloading media and managing uploads for sendMediaGroup. The bot must
have source access. The MTProto transport instead uses the reader account
to retrieve and reuse Telegram-hosted media references. It handles original
albums and verified unprotected, non-expiring single photos and documents
without downloading their files. Protected groups are skipped. Unsupported
or expiring members retain their blocked reason. A definitive copy rejection
leaves the article and source link in place. A partial confirmation is
uncertain and is never retried automatically.

### Comparison cost controls

When an unedited supporting publication and its current version have
the same ID and the 1,200-character current excerpt exactly prefixes the
submitted support, use the longer text in the current slot. The support
retains its publication ID. The same shown excerpt was already deduplicated.
Other history remains visible. This optimization is disabled when the
evidence budget can create gaps. The model comparison metric
`shared_prefix_chars` counts omitted duplicate characters.

The optional disjoint comparison check runs after authorization and criteria
handling. It never suppresses input. Each top candidate must conflict on
one numbered place of the same kind or one version of the same named
product. Shared identifiers, dates, source links, rare links, known revision
cues, forwards, edits, multi-version stories and texts over 600 characters
keep the ordinary path. Link frequency uses at least five ranked slots
when available. Three stories sharing a URL can establish a recurring
footer. The shortlist sent to the model is never enlarged. Skips add to
`grouping.details.disjoint_comparisons_skipped` and record the conflict
as the contribution. The default is off.
