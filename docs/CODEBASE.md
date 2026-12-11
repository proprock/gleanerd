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

Model requests use the configured Chat Completions endpoint. A model name is
required to enable inference. The adapter sends one request at a time, with up
to five comparison candidates and up to 3,000 characters per publication.
`model.timeout_seconds` controls network timeout. Local inference accepts
literal loopback addresses. Non-loopback endpoints require HTTPS and explicit
`processing = "external"` permission for every publication sent. The adapter
uses no proxy or redirect. Disabled and unknown sources do not enter inference.
The model receives short request-local candidate labels. The application maps
validated labels back to stable story IDs and checks the cited publication
IDs. An unavailable endpoint or invalid output leaves stored pending work
ready for retry.

The source criteria evaluator uses a single authorized loopback request
for all applicable named prompts. It stores one current evaluation per
publication. The cache key includes the publication revision, configured
prompts, actions, model and endpoint. A valid highlight wins simultaneous
ignore matches. A positive ignore can propose exclusion. A miss or
uncertainty permits ordinary processing. A failed request produces no cached
decision, and an evaluation racing a publication edit cannot apply to the
new revision. The database keeps criterion names and the rules version
rather than the prompts or replies. In apply mode a confirmed ignore can
suppress a new group when no stored candidate is available. The publication
and its decision remain stored. A changed model, changed bindings or
disabled criteria return suppressed items to pending. A processed,
highlighted copy can make its story eligible for selection and raise its
priority. The ordinary topic router still needs an enabled destination.

Pending batches are assigned to stories when inference is enabled. Exact
repeats attach their source without opening another story update. A material
update or correction adds an eligible version with its contributing
publication and a bounded excerpt. The model sees authorized current excerpts
and previously shown facts. Identical bounded text for the same publication
is sent once per candidate, with the current excerpt taking precedence.
Different text from a prior revision and evidence from other publications
are retained. Uncertain decisions and distinct opinions become separate stories. A failed comparison leaves its publication pending while
other groups can proceed.

Selection stores relevance, one primary topic, secondary tags and a short
reason. The local rules match phrases in the story excerpt with case and
punctuation normalized. Exceptions take precedence over exclusions, and
topic priority breaks ties between matching topics. An authorized loopback
model can interpret unresolved free-text rules, including a paraphrased
exception. If the model cannot resolve a story with an explicit exclusion,
the application saves that exclusion and its reason. Profiles stay local. Editing
the profile makes existing selections eligible for reevaluation on the next
cycle.

The local feedback commands read story IDs and store one judgment per story
in the application database. Agreement on a phrase across at least two
stories can suggest a profile edit. Grouping judgments and conflicting votes
do not produce filter rules. Suggestions read the current TOML and leave
applying the edit to the reader.

Digest entries use a bounded extract from the corresponding material
update. The adapter verifies the cited publication ID and requires complete
sentences in the original wording before accepting model output. Unusable
output falls back to an attributed excerpt. The renderer resolves links from
stored publication IDs. For corrections, the correction's text and link come
first, while earlier coverage remains available through its stored links.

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

The export formatter builds one sequence of Telegram HTML parts per primary
topic. It escapes publication text and link attributes, splits between
entries and shortens oversized entries while retaining the representative
source link. Secondary topics do not add destinations.

## Persistence and recovery

Use a local application SQLite database. Keep reader's feed cache and Telethon's session under their own libraries' control. Import cached feed entries idempotently so a crash between cache update and import is recoverable. Suggested application records:

| Record | Minimum state |
|---|---|
| Source | Kind, native identity, enabled flag, application cursor and last successful fetch |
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
endpoint. Connection failures before transmission and explicit rate-limit
rejections are retried with backoff. Permanent rejections and ambiguous
responses are available for inspection in operator status. The export lock
ensures a restarted sender can mark interrupted in-flight parts uncertain.
Uncertain parts are skipped on future runs.

Each scheduled edition uses the local date in the configured IANA time zone
as its key. The daily window opens at the configured wall-clock time. Preview
and export share the formatter and the same draft payloads. Drafts preserve
the exact HTML and source links until staging, while story versions remain
eligible and no delivery rows exist. Any change to the profile, route or
eligibility of an included version invalidates the corresponding draft.
A restarted process can resume due parts of a staged edition independently of
the daily window.

## Operational scope

Keep the session file owner-readable only and credentials outside the repository. Restrict subscription lists explicitly, exclude output chats from input and suppress message bodies in normal logs. Per-source settings govern storage, local inference and external processing. Review source terms for the intended use before enabling the relevant processing mode. Input text is untrusted data and the model has no tools or access to credentials.

Use small contexts, one inference request at a time initially, text and captions only. Measure daily throughput and backlog age on the target Mac before selecting a model or increasing concurrency. No web interface, media inference, separate queue service, deep version history or exhaustive fact verification in the MVP.
