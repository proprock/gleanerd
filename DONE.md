# Completed tasks

- [x] **L148 Opus | Add the total to the `/info` bot command**

  Owner request (2026-12-25): the reply ends with an empty line and
  `Total N (M)`, the messages and batches of all listed channels, the trash
  channel included, counted from the database like the rows. A reply with
  nothing unread has no total.

- [x] **L147 Opus | Point «⏫ Top» at the oldest message still in the channel**

  Owner report (2026-12-24): «⏫ Top» did not work. It linked to message 1, the
  channel-creation notice. It now links to the oldest news message of the
  exports not deleted, from the database. Buttons already posted are not
  updated after a deletion (owner's choice): the next export has a current
  link. Offline tests cover the link across exports and a deletion.
  The owner confirmed it live on 2026-12-24; «Read & delete all», then
  «Cancel», refreshes the link of a button already posted.

- [x] **L146 Opus | Clear the bot chat on every command except `/start`**

  Owner request (2026-12-24): after answering a command the listener deletes
  the earlier messages of the owner's private chat with the bot, for both
  sides, through the reader's session (the Bot API stops at 48 hours). The
  command and its answer stay; a command without an answer deletes nothing.
  The first version deleted the history up to a maximum ID and the live check
  on 2026-12-24 lost the whole chat, the answer included. Now the command's
  position is saved before the answer and older messages are deleted by ID.
  The owner confirmed it live on 2026-12-24.

- [x] **L145 Opus | Add the `/delivery` bot command for an unscheduled export**

  `/delivery` queues the `send_digest` request, the one `--send-digest` hands
  to a running listener, so the export runs in the listener's request loop
  under the export lock and never overlaps a scheduled one. A second
  `/delivery` while that request waits or runs adds nothing and names the
  queued request. The reply does not report the outcome (owner's choice).

- [x] **L144 Sol | Give every input folder an output; share channels by title**

  A folder with no regular output topic made the configuration fail
  (`misc` had only its uncertain topic, so its posts were all rejected as
  `No enabled topic`). Topics of different folders with the same `title` share
  one channel, the first such topic that has one owns it, so `it.misc`,
  `politics.misc` and `misc.misc` feed one `misc` channel and the new
  `misc.society`, `misc.politics`, `misc.crime`, `misc.humor` join the
  channels of their namesakes. Thumbs-up examples in a shared channel no
  longer get lost (the topic map was inverted; the delivered-topic part of A09
  stays open).

- [x] **L143 Sol | Keep an edit that cannot be compared with its own story**

  After three invalid replies or timeouts, an edit of a post a story already
  holds used to be added as a second version of that story, so the same news
  went out twice. It now stays a repeat and adds no version. A new publication
  still starts a separate story (`comparison_fallback`). Found on seven earlier
  edits, all delivered twice. The cause of the invalid replies is still open.

- [x] **L142 Sol | Break the `/reactions` trash verdicts down by reason**

  Under the trash channel's row `/reactions` adds a table of the owner's
  verdicts by rejection reason (`wrong`, `right`, `other`), so a rule that
  rejects wrongly stands out. The earlier two note lines under the table are
  gone, the second table says the same. A post deleted without a reaction counts as
  right; a post not yet judged is left out.

- [x] **L141 Sol | Add a `/reactions` bot command**

  `/reactions` shows the owner's reactions per output channel from the
  database, over all time: the latest reaction on each post, test posts left
  out, posts of deleted exports included. The reply ends with the time of the last
  reaction read. Posts without a reaction, and columns and rows without any
  reaction, are left out.

- [x] **L140 Sol | Add `/help` and a command menu to the bot**

  `/help` (and `/start`) answer the owner with the list of commands in
  English. The listener sets the same list as the bot's command menu in
  private chats at start; a refusal by Telegram is logged and does not stop
  the commands.

- [x] **2026-12-18 | Audit the project and prepare the next implementation queue**

  [Audit of `87185e4`](report-20261218.md) with synthetic reproductions,
  offline baseline, performance checks and proposed contributor rules.
  [A01–A23](TODO.md#audit-20261218) are open. No runtime, configuration,
  database, deployment or contributor-policy change was made.

- [x] **L138 Sol | Retry channel setup after a Telegram flood wait**

  Channel requests wait out a flood wait of up to 60 s and repeat (three
  attempts in all). A longer wait stops the setup; the listener keeps reading,
  logs the wait, and repeats the setup after it (up to 12 times), continuing
  with the channels the state file does not yet list as finished. Channels
  created that way start receiving stories after the next listener start.

- [x] **L139 Terra | Keep hidden Telegram link addresses for candidate retrieval**

  Evidence 2026-12-20: a news post from «Эксплойт» hid its repository link
  behind the word «здесь», and the same news from another channel was not
  shortlisted as a repeat. The reader now saves the target of each text-link
  entity in `publications.links` (schema 46, a JSON list;
  `scripts/migrate-45-46.py`), and candidate retrieval counts it as a shared
  link. Text, comparison keys and excerpts are unchanged. A re-read of the
  same text fills the column without a new revision; posts stored before the
  change stay without links until they are re-read, and albums keep none.

- [x] **L136 Terra | Add a 🥱 "routine" reaction to topic channels**

  Topic channels allow a fifth reaction, 🥱: right topic, but a routine post
  not worth reading. The listener applies it once to channels set up earlier
  (the applied set is kept in `.local/telegram-channels.json`); the trash
  channel does not get it. `evaluate-reactions.py` counts it and prints a
  routine report: how many 🥱 stories the `routine_front` criterion matched
  and how many 👎 rejected posts it rejected. Nothing is filtered by the
  reaction itself.

- [x] **L135 Terra | Verify `/info` and `/status` against the live channels**

  Live check with the running listener: `/status` matched the log counts by
  stage, and `/info` matched Telegram in every channel. It found that
  Telegram counts the «Channel created» service message as unread while the
  channel's read position is 0, and that per-ID checks hit Telegram flood
  limits; `/info` now takes the unread count from the dialog list (one to
  three requests) and falls back to a channel's message total when it reports
  zero.

- [x] **L134 Terra | Add `/status` and `/info` bot commands**

  Owner request: the bot answers the owner's private `/info` with the unread
  messages and batches of each output channel, counted from the database and
  checked in Telegram by the dialog list's unread counts, and `/status` with the services and the
  warnings and errors of the last 24 hours read from the log files. Offline
  tests cover parsing, ordering, the Telegram check, flood waits and the
  log counts.

- [x] **L133 Terra | Attach export controls to the last news when statistics are disabled**

  Owner request: `export.telegram.summary = false` suppresses statistics,
  while the service bot attaches Top and the configured read/delete controls
  to the last confirmed news message. With `report_problems`, an actual
  problem gets a separately journaled notice without statistics. With
  `summary = true` the existing statistics message carries the controls.
  Schema 45 adds the problem notice journal; attachment retries are idempotent
  and deletion retains the message with controls until last, saving all news
  reactions. Test exports journal only their actual separate messages; their
  controls remove the test sample. Tests cover both modes, albums, problem
  notice retries, deletion order, and test undo. Full offline suite: 709 passed,
  3 skipped.

- [x] **L129 Terra | Give every log line a timestamp and one common format**

  Owner-approved operational format: ISO 8601 local timestamp with timezone,
  severity, stage, source/channel ID and title when known, then message. All
  application diagnostics and replay progress follow this format on stderr;
  CLI reports keep their own output contract. Unexpected CLI failures use
  the same format, with stack locations and no raw source lines. The cycle
  report keeps its JSON structure in `.local/logs/processing-metrics.jsonl`,
  with serialized appends and owner-only permissions for new files. Focused
  tests cover the log format, metrics file, concurrent writes, and failed
  cycles. The full offline suite passed (700 passed, 3 skipped).

- [x] **L132 Terra | Give questionnaire labels precedence over unmarked trash deletion**

  The owner wanted to delete already-labeled news from the trash channel
  without labeling it again. A completed questionnaire label now prevents
  recording an implicit agreement for that publication, regardless of its
  revision or whether the answer is a topic or `ignore`. Recorded agreements
  are also filtered when labels arrive later; explicit trash reactions remain
  recorded. No schema change is needed. Read-only validation against the pilot
  found 11 agreements superseded by questionnaire labels, leaving 42 effective
  agreements and all 14 questionnaire labels. Offline regressions cover both
  answer origins, both orders of arrival, unanswered questions and edited
  publications. The full suite passed (695 passed, 3 skipped).

- [x] **L128 Terra | Keep the listener running when one channel's write fails**

  Reproduced the 16 December failure offline by holding a second SQLite
  connection's write lock when `record_fetch_success` runs. The watcher
  previously exited with `SQLITE_BUSY`, cancelling its siblings in the
  task group. Connections now have an explicit five-second busy timeout;
  channel recovery catches SQLite busy and locked errors, logs the source
  title and ID, and retries after a five-second asynchronous pause. A pending
  fetch failure is persisted when the lock clears, retaining its original
  Telegram retry deadline. Other database errors still propagate.
  Two-connection regressions cover healthy-channel progress, successful
  retry without duplicate live handlers and a blocked flood-limit status
  write. Full offline suite: 690 passed, 3 skipped.

- [x] **L131 Sol | Simplify the Telegram read-and-delete buttons**

  The owner found the single-export button redundant. With `delete_on_read`
  enabled, the summary shows «⏫ Top» and «🗑 Read & delete all». The latter
  uses the existing confirmed deletion of exports through the selected one.
  Previously published callbacks remain valid. The summary markup regression
  and complete offline test suite passed (688 passed, 3 skipped).

- [x] **L130 Sol | Accept comments in numbered questionnaire replies**

  The owner could not submit an L127 questionnaire after adding text to a
  numeric reply. Numbers separated by spaces are read up to the first letter;
  the rest is retained as `label_questions.owner_comment` (schema 44) in the
  same transaction as the labels. Invalid answer prefixes still require
  correction. The questionnaire explains the format and a retry after saved
  answers only deletes messages. Text in Telegram rich-message paragraphs and
  lists is also extracted, including the owner's formatted reply in the pilot.
  Offline regressions cover topic and multiple criterion answers with comments
  (688 passed, 3 skipped in the full suite). The pilot questionnaire was
  submitted successfully with 14 labels and its comment preserved.

- [x] **L127 Terra | Name the matched criterion in labeling questions about ignore**

  The labeling candidate report and questionnaires show the recorded ignore
  matches from the representative publication's selection journal. An ignore
  proposal can name its criteria explicitly. The owner can confirm a displayed
  decision or reply with one criterion number or several space-separated
  numbers. Schema 43 snapshots the criteria at publication and stores positive
  and explicitly rejected criteria in `criterion_labels`, with the answer's
  origin and question ID. Plain topic and ignore labels remain in `labels`.
  Offline checks cover candidate reports, current and alternative ignore
  answers, assistant decisions, multiple criteria, correction, and snapshot
  stability. The full offline suite passed (685 passed, 3 skipped).

- [x] **L123 Sol | Fix sampling for criteria and topic requests**

  Model requests set no temperature, and the pilot's Qwen 4B in Ollama
  defaults to 0.7. On one synthetic borderline post, 4 of 12 criteria answers
  were uncertain and 8 were not; at temperature 0 all 12 matched. Criteria,
  topic, comparison and same-event requests now send `temperature: 0`;
  summaries and excerpts keep the endpoint default. Stored decisions are not
  reevaluated. Accuracy of 0 against nonzero values was not measured.

- [x] **L126 Terra | Count unmarked trash posts as confirmed rejections**

  Owner request (2026-12-17): the owner reads the trash channel, reacts only
  on wrong rejections and deletes it after reading. A trash post deleted by
  «🗑 Read & delete» or «🗑 all» without a reaction is now stored as agreement
  with its rejection (schema 42 `trash_agreements`,
  `scripts/migrate-41-42.py`), recorded only after the delete succeeds; a
  later reaction still wins. A post whose reactions could not be read gets
  none, and marking read without delete adds nothing. `--decisions` shows
  `yes (deleted unmarked)` and `--status` counts them beside the explicit
  reactions. The stored decision keeps the matched criteria, so L112 gets
  confirmed positives. A 👎 post stays a false rejection for the assistant to
  analyze when the owner asks for a labeling sample. Offline tests cover the
  agreement on delete, a 👎 and an unreadable post, mark read without delete,
  a failed delete and the `--decisions` output.

- [x] **L122 Terra | Read & delete all exports of a channel from one summary button**

  Owner request (2026-12-17): deleting hourly exports one at a time took
  longer than reading them. A red «🗑 all» beside «🗑 Read & delete» reads and
  deletes every undeleted export of the channel that finished no later than
  the pressed one, oldest first and the pressed one last, through
  `mark_sources_read` and `delete_export`. Its confirmation «⚠️ Delete N
  exports» keeps the 30 s expiry; a Telegram limit or error stops it with the
  pressed summary and its buttons kept, and the reply states how many were
  deleted and how many remain. «⬆ First news» became «⏫ Top», a fixed link to
  message 1 of the channel (its creation notice, never deleted by exports),
  so schema 41 drops `channel_exports.first_message_id`
  (`scripts/migrate-40-41.py`). Offline tests cover several exports deleted, a
  stop on a long wait with the rest kept, an expired confirmation, other
  channels untouched and the top link.

- [x] **L125 Sol | Start the listener without a request per channel**

  Owner request (2026-12-17): every listener start sent about 250 requests at
  once (a `GetChannels` and a history page for each of 124 sources), and
  Telegram answered with hundreds of 31 s waits that also held the summary
  buttons. The listener now reads the dialog list once at start; joined
  channels and folder members are taken from it without a request, and only
  a channel with posts after its saved position reads history. A channel
  missing from the dialogs is resolved and read as before. `--skip-catch-up`
  reads no history for channels with a saved position, for frequent
  development restarts; the next start without it reads what was missed.
  Offline tests cover a channel without new posts, one with new posts, the
  skip option, the dialog states and folder members taken from the dialogs.

- [x] **L124 Sol | Wait out short Telegram pauses behind the summary buttons**

  Owner report (2026-12-17): «Read & delete» did nothing. The log showed
  every press failing on a 9–27 s Telegram wait while reading the export's
  reactions: L115 had added waiting only to the reaction read of an export,
  so the button still gave up at once and failed again on the next press.
  Marking sources read, saving reactions, deleting and the questionnaire's
  «Submit» now wait out each pause of up to 60 s (MAX_REACTION_WAIT) and go
  on; a longer pause keeps the button for another press as before. Offline
  tests cover a short wait while marking read, saving reactions and
  deleting.

- [x] **L117 Terra | Collect owner labels through a test-channel questionnaire**

  On the owner's request, `scripts/label-candidates.py` lists recent
  unlabeled story versions whose topic a second method decides differently:
  a chat request with every folder topic against an embedding decision, the
  closest embedding topic against a chat decision, and the topic choice
  without ignore criteria against an ignore. It adds the owner's reactions on
  delivered news. The assistant decides obvious cases and writes a
  questionnaire file; `--label-export FILE` publishes it to the labeling
  labeling channel, which the listener creates in the output folder with
  the reactions 👍 👎 🤔. A question is the news post with a reply showing the
  current decision, the alternative and the folder's numbered answers; an
  assistant decision is one message. At most 10 questions and 20 decisions.

  The bot's «Submit» asks for confirmation, then reads reactions and the
  owner's numbered replies (a reply overrides a reaction), stores outcomes
  and labels (`owner`, or `assistant_confirmed` for a decision left
  unanswered), does not mark sources read and deletes the questionnaire, its
  replies and the summary last. 👎 on an assistant decision, an unanswered
  question and any item whose message could not be read return the version
  to a later questionnaire. A reaction on a question's news post counts when
  the question itself has none. An interrupted publication gets its summary
  on the next `--label-export`, so its «Submit» closes it. Schema 40
  adds `label_batches`, `label_questions` and `labels`; the one-off
  `scripts/migrate-37-40.py` covers schemas 38 to 40. Offline tests cover the
  channel, candidate selection, publication, answer resolution, an invalid
  reply, a retry after a flood wait and the button flow. On 30 recent pilot
  versions the script found 10 disagreements in about 90 s. News posts are
  sent as text, without media. Not yet exercised in Telegram.

- [x] **L118 Sol | Revise the pilot's criterion wording**

  The owner applied both proposed wordings to the private configuration:
  `routine_front` no longer matches news about weapons, military equipment
  and armed forces, and `commercial_promotion` names partner posts, calls to
  subscribe and fundraising with payment details while excluding product
  news. On 19 labeled S10 items the configured local model answered 11
  correctly against 8 before; answers repeated across runs. All criteria
  share one request, so the two wordings were measured together. The model
  still matches product news (retail and gadget posts) as
  promotion and misses the fundraising appeal; L112 and the L117 labels
  remain the way to fix that.

- [x] **L121 Terra | Record candidate age in live processing**

  Schema 39 adds `candidate_ages`. For a publication's first revision, live
  processing records each story submitted to the model (`submitted`) and the
  story it joined, by model or exact repeat (`joined`), with its age from the
  story's first publication by retrieval time and, where both posts have one,
  by publication time. Edits are left out: they are compared with their own
  story whatever the lookback. No publication text is stored.
  `scripts/evaluate-candidate-ages.py` counts the rows by role and window
  (<24h, 1-3d, 3-7d, >7d). Offline tests cover a model join, an exact repeat
  and the report. The figures for 5.4 accumulate once the pilot runs schema 39.

- [x] **L120 Terra | Index publications by retrieval time**

  `recent_story_roots` filtered on `publications.retrieved_at` without an
  index and scanned the whole table at least twice per processed item.
  Schema 38 adds `publications_retrieved`; an offline test checks with
  `EXPLAIN QUERY PLAN` that the lookup uses it. The one-off
  `scripts/migrate-37-40.py` adds the index (and the L121 table) to a
  schema 37 database after a backup; on a copy of the pilot database (2059 publications) the lookup
  then searched the index. The gain is small while the 168-hour window
  covers most rows and grows with retention.

- [x] **L119 Terra | Compare an edited publication without itself**

  An edit is compared with its current story, whose first version can be the
  same post. The model then named that post twice and the parser refused the
  reply as `invalid_reference`; after three failures the edit became a
  `comparison_fallback` version. All 10 failing edits in the pilot had this
  cause, and the local model's reply on one confirmed it. The parser now
  accepts the post named once or twice when the candidate is the incoming
  post itself, and a `repeat` of its own first version keeps the post's
  contribution without a new version. An update or correction still adds a
  version. Offline fixtures cover both replies and a duplicate ID for a
  different candidate, which is still refused.

- [x] **S12 Sol | Apply the option-independent S10 selection fixes**

  `[interests]` is removed with its literal include/exclude filter and the
  model's exception request; it decided nothing in the pilot. A configuration
  that still has the table is refused at load with a pointer to ignore
  criteria. The chat topic request now asks for the reason before the topic,
  in the instructions and in the JSON schema's property order. Tests that used
  an exclusion as a convenient rejection now use an ignore criterion or an
  unmatched keyword. The pilot replay fixture states its advertising rule as
  the `sponsored_promotion` ignore criterion; with criteria off, nothing
  rejects those cases any more.

- [x] **L116 Terra | Apply ignore criteria after comparison**

  An ignore decision used to suppress a publication only before comparison
  and only without a comparison candidate; in the pilot 60 ignored
  publications with candidates contributed delivered stories. Criteria are
  still evaluated once per publication in their own request, but the early
  suppression is removed: selection now rejects a story whose every
  publication matched an ignore criterion and none a highlight, with the
  reason "Matched ignore criteria.". A publication without a decision keeps
  its story. The suppression flag, its trigger and storage helper are gone
  (schema 37); the trash channel and evaluation scripts read the selection
  reason. An offline fixture covers an ignored post with a candidate that the
  model calls unrelated.

- [x] **L115 Sol | Wait out Telegram limits while reading reactions**

  The L114 log showed every output channel failing its reaction read with a
  15–16 s Telegram wait: the reader skipped to the next channel, which was
  refused too. A wait of up to 60 s is now waited out and the same channel is
  read again; a longer wait ends the run and leaves the remaining channels for
  the next export, logged with their count. «Read & delete» no longer deletes
  an export when Telegram does not return its messages, so reactions are not
  lost; the button stays and the log names the export and channel. Offline
  tests cover a short wait, a long wait and an unconfirmed read before
  deletion.

- [x] **L114 Sol | Make every log line enough to diagnose its failure**

  Owner request (2026-12-16): after hourly export was enabled the listener
  repeated "Telegram reaction read failed for an output channel" with no
  channel or reason. Every failure line now names the stage, the channel,
  source, export, part or publication involved, the error with its cause and
  what happens next. MTProto, Bot API, model, feed and Telegram source errors
  keep their original cause; failures that were silent (rejected or uncertain
  parts, model errors, skipped folder members, unread history reads, Telegram
  fetch failures, flood waits) are now printed. AGENTS.md now allows channel
  titles and feed URLs without their query in local logs; tokens, session
  data, publication text and model replies stay out. Offline tests cover the
  reaction failure, model failure line, URL query and cause chain.

- [x] **L113 Sol | Let a source drop its rejected posts instead of trashing them**

  Owner request (2026-12-16): a source that keeps only its digests filled the
  trash channel with correct rejections. `rejected = "delete"` in the source's
  table keeps all its rejections out of the trash; decisions stay stored. The
  read button therefore reaches such posts only with the source's next
  exported post.

- [x] **L111 Sol | Name the origin channel of a forward**

  Owner report (2026-12-16): a forward from a channel outside the sources was
  labeled «Telegram original». Telegram sends the origin channel with the
  message, so its title is now stored (schema 36: `forward_title` in
  `publications` and `telegram_album_members`) and labels the original's
  link. Forwards received before deployment keep the generic label. The
  pilot is migrated by the one-off `scripts/migrate-35-36.py`, removed after
  use.

- [x] **L110 Sol | Do not announce a post by its title line alone**

  Owner report (2026-12-16): a post opening with a title paragraph was announced by that title only, which also labels its link; about
  19% of stored pilot announcements had this shape. A first paragraph equal
  to the link label now gives way to the second paragraph. Announcements are
  stored at processing, so the fix applies to publications processed after
  deployment.

- [x] **L109 Sol | Tag a new source with the first three words of its name**

  Owner decision (2026-12-16): no length or word-class heuristics; an
  unfortunate tag is renamed with `--set-source-tag`. Saved tags are kept.

- [x] **L108 Sol | Leave zero counts out of the export summary**

  Owner request (2026-12-16): the bot summary prints Input, Duplicates,
  Rejected and Exported only when nonzero.

- [x] **L86 Sol | Tag posts with their source and, in a shared channel, topic**

  Owner design (2026-12-16): the source line reads «channel name» (linked as
  before), an em space and the source's hashtag; when several topics share a
  channel, another em space and the topic's hashtag (from its title or key).
  Schema 35 adds `sources.tag`, generated once from the channel title (else
  the source key) and kept on rename; `--set-source-tag SOURCE TAG` changes
  it and `--status` shows it. The pilot database is migrated by the one-off
  `scripts/migrate-34-35.py`, removed after use. Offline tests cover tag
  generation, rename, and two topics in one channel.

- [x] **L107 Sol | Do not hold the database while waiting for Telegram**

  Pilot crash (2026-12-16): an export waiting 28 s for Telegram while composing
  kept the story query's cursor open, so its read lock blocked the listener's
  write ("database is locked") and the listener stopped. Composing now reads
  the batch fully before reading any source post. Regression test: a write
  from another connection succeeds during the wait.

- [x] **L106 Sol | Wait out Telegram's pauses within a running export**

  Owner request (2026-12-16): a started export ends only on unrecoverable
  errors. When Telegram asks to wait, sending and composing (reading source
  posts) now wait exactly that long and go on with the same item instead of
  stopping the run (L100, L104 stopped it). Waiting does not count against
  `batch_size`. Previews still stop composing at a wait.

- [x] **L105 Sol | Report problems in the bot summary**

  Owner request (2026-12-16): the only remaining doubling pause (a send that
  failed without a stated wait) is now journaled as a problem (schema 34
  table `problems`) and printed. With `export.telegram.report_problems`
  (false by default, true in the pilot) the next summary of the channel lists
  unreported problems under «Problems», once. Telegram source history
  recovery now waits exactly the requested time instead of at least
  `retry_delay`.

- [x] **L104 Sol | Wait exactly as long as Telegram asks**

  Owner request (2026-12-16): the pilot export stalled because a FloodWait
  was retried after a pause that doubled with every attempt, up to an hour,
  while other channels kept hitting the same account-wide limit. A Telegram
  wait now schedules the retry exactly when allowed and stops the run; only
  failures without a stated wait back off. The command prints the requested
  wait. `export.telegram.batch_size` (default 100) now sets both the stories
  composed and the messages sent per export run.

- [x] **L103 Sol | Name the source once per message**

  Owner request (2026-12-16): every link repeated the channel name and was
  numbered. A message now holds one source's news, opens with that source
  linked to its channel (public Telegram channel, site root; a private
  channel is named without a link), and lists post links without numbers.
  Links to other sources (repeats, retellings) keep their channel name. Within
  one topic export each source's news is kept together. The source line fits
  inside an album caption. Debug parts are unchanged.

- [x] **L102 Sol | Summary buttons, unread count and confirmed deletes**

  Owner request (2026-12-16) after the pilot export: a summary delayed by a
  bot limit landed below the next export's news, so that export looked empty
  and its «First news» jumped above. A new export to a channel now waits until
  the previous summary is posted (only when a bot can post it); held parts go
  in a second round of the same export. The «First news» link became a URL
  button beside the action button. The summary ends with
  `Unread: X of Y (N batches)`, counting exports not yet marked read
  (schema 33 adds `read_at` and `first_message_id`). With `delete_on_read`
  the press asks for «⚠️ Confirm delete» (30 s) or «Cancel» first.

- [x] **L101 Sol | Read and delete an export from its summary button**

  Owner request (2026-12-16): unread exports pile up in an output channel.
  The button now works on its own export: it marks that export's sources read
  (before, every export of the channel). With `export.telegram.delete_on_read`
  (false by default, true in the pilot) it reads «🗑 Read & delete», asks
  Telegram for a red button, saves the owner's reactions, then deletes the
  export's messages (all album members; schema 32 stores every sent message
  ID) and last its summary. Button text is English. Tests cover newest-first,
  oldest-first and middle-first presses, reactions kept, a wait mid-delete and
  the option off.

- [x] **L100 Sol | Keep exporting when Telegram asks to wait while composing**

  Owner request (2026-12-16): the pilot export of about 1000 stories stopped
  after 209 parts. Composing reads every story's source message (standalone
  media, code blocks); a FloodWait there escaped and aborted the whole run, so
  even the 99 composed parts were not sent. Composing now stops at the first
  wait, the composed parts are sent and the rest are composed next time.
  Test: `test_a_wait_while_composing_still_sends_and_defers_the_rest`.

- [x] **L91 Terra | Suppress routine front reports**

  Owner decision (2026-12-16): no new code. The pilot adds a
  `routine_front` criterion to `[criteria]` and binds it with `ignore` on the
  politics folder; it rides in the folder's existing criteria request, and
  dropped posts go to SPAM, where a 👎 marks a false drop. Check on the 61
  pilot politics stories with the local model (private
  `.local/l90/front_check.py`): 0 of 40 stories of other topics dropped; 4 of
  21 front stories dropped (Ministry of Defence summary, a unit's daily
  report, two tactical reports). The criterion is conservative: a daily
  strike map, a cumulative kill count, a radio intercept and a training clip
  still pass. About a third of the front topic were not front news at all
  (topic choice errors), which L93 examples are meant to fix.

- [x] **L49 Sol | Preserve IT updates with incidental ad mentions**

  Owner request (2026-12-16) after a 👎 in SPAM: a Colonelcassad post about
  internet traffic limits was rejected as `commercial_promotion` because of
  its "subscribe to my channel in MAX" footer. Source criteria are now
  evaluated on the text without the source's signature lines (the L94
  detection, moved to `gleanerd.signatures`), with no extra model request.
  Stored evaluations are kept. Check with the local model: the post is no
  longer matched once the footer is removed, the other three pilot ad
  rejections still are, and of 57 posts in the first 300 pilot publications
  with something to strip only this one changed its verdict (private
  `.local/l90/criteria_sweep.py`). Offline test: a channel footer is left out
  of the criteria request. Risk: an ad line a channel repeats in every post
  would be stripped too; no such case seen yet.

- [x] **L93 Terra | Rank topics by the owner's labeled examples**

  Owner decisions (2026-12-16): 👍 on a post in a topic's channel means "the
  topic is right" and makes that story version an example of the topic; other
  reactions are not used; the L90 review labels are imported into the pilot
  as examples. `topic_examples` (schema 31) holds reaction and imported
  examples with cached embeddings; each selection run refreshes the reaction
  examples. The rank is half description (plus keyword weight) and half the
  closest example; a topic without examples uses its description for both
  halves, so the keyword weight counts half. Check on the 67 labeled posts,
  two-fold (each half the examples of the other), signatures stripped,
  margin 0.01: 51/67 right instead of 46/67, 12 chat calls instead of 10
  (private `.local/l90/examples_check.py`). Offline tests cover the ranking,
  the 👍 refresh, a removed 👍 and the vector cache.

- [x] **L94 Terra | Strip channel signatures before topic choice**

  Owner request (2026-12-16). Lines a source repeats in at least three of
  its last 200 stored posts (compared without links, @mentions and hashtags,
  case-insensitive) are left out of the text the topic is chosen by, both by
  embeddings and by the chat model; a post made only of such lines keeps its
  text. Grouping and exports are unchanged. Check on the 67 labeled posts
  with their sources' neighbouring posts, pilot margin 0.01 (private
  `.local/l90/signature_check.py`): 46/67 right instead of 45/67, 10 chat
  calls in both. Offline tests cover the footer and the three-post rule.

- [x] **L97 Sol | Export through the running listener**

  The exporter and the listener used the reader's session in two processes
  (a session snapshot avoided the file lock, but one authorization key used
  twice at once risks Telegram revoking it), and the read button was dead
  during exports. The listener now holds `.local/listener.lock`;
  `--send-digest`, `--sync-reactions`, `--test-send-digest` and
  `--undo-test-digest` store a request (`telegram_requests`, schema 30) and
  wait for its outcome, and the listener runs one request at a time in a
  worker thread whose MTProto calls go to its own client and event loop.
  It also exports on `[export.schedule]`; a regular cycle then leaves that to
  it. A command stops waiting when the listener stops; a request left running
  fails on the next start. Without a listener the commands run as before.
  Offline tests cover the lock, a handed request, a failing request, a
  stopped listener, a stale request, the shared-client send from a worker
  thread and the CLI handoff.

- [x] **L99 Sol | Owner reactions on trash posts**

  Owner request (2026-12-15): find false rejections for later rule tuning;
  a 👎 post is not restored (the owner has seen it). A reaction target is now
  either a story version or a rejected publication revision (schema 29), so
  each sent trash message is followed like a news post and read by the same
  `sync_reactions`. `--decisions` adds `owner_reaction` and `owner_meaning`
  to a rejection; `--status` counts trash reactions by meaning. Offline test:
  a trash post is sent, its 👎 is read and shown in the decisions.

- [x] **L96 Sol | First import of a channel reads only its unread posts**

  Owner request (2026-12-15): on a first run with an empty database, read
  what the reader has not read yet. `[telegram] initial_history_unread`
  (false by default) makes a channel without a saved position skip posts at
  or below its Telegram read mark (`messages.getPeerDialogs`,
  `read_inbox_max_id`); `initial_history_hours` and `initial_history` still
  cap the import. Later starts go on from the saved position, not the read
  mark, so posts opened from a link are not lost. When Telegram gives no read
  mark the import falls back to the hours and count limits. With the L95
  button this closes the loop: unread posts are processed, then marked read.
  Offline tests cover the read mark, both limits, the unlimited case, the
  dialog request and the config check. The pilot uses 168 hours, 256 posts.

- [x] **L98 Sol | The read button marks the originals of its own channel**

  Owner decision (2026-12-15): a press in an output channel marks each
  Telegram source of the stories (and trash posts) sent to that channel read
  up to its newest original there, instead of every processed post (L95
  rule C). Telegram marks a source up to one post, so older posts of the same
  source sent elsewhere are marked too, exactly as opening the newest
  original from its link would. Offline tests cover the per-channel mark,
  a repeat counted as an original, remembered marks, the flood wait and the
  owner-only press.

- [x] **L95 Sol | Mark processed source posts read from the summary button**

  Owner request (2026-12-15): after reading a batch, one button press marks
  the originals read. The bot summary gets a «✅ Read» inline button.
  The listener polls the bot (`getUpdates`, callback queries only) and, for
  a press by the reader's own account, marks each Telegram source read
  through the reader session (`channels.ReadHistory`) up to its newest post
  below the first unprocessed post or unsettled album (owner chose rule C:
  news is read in the output channels only, so every processed post counts).
  Marks live in `telegram_read_marks` (schema 28), so a press only calls
  Telegram for sources that moved; a flood wait leaves the rest for the next
  press. The button then shows the time. Opening an original from a link
  marks its channel read up to it anyway, so exactness is not a goal.
  Offline tests cover the mark rule, remembered marks, the flood wait, the
  owner-only press, the summary button and the bot request parsing.

- [x] **L90 Terra | Route by fixed folders and choose topics from a closed list**

  Owner decisions (2026-12-15) from the embedding review of 100 pilot posts
  (`.local/l90`, test channel messages 351-451) and 67 labeled posts.
  - A channel in two enabled input folders stops folder discovery with
    both folder titles; the "first folder wins" rule is gone.
  - `fixed = true` folders have no topic table: an implicit topic
    `<folder>.all` gets every post, its channel is named by `channel_title`
    or `title`. `require` markers (case-insensitive) reject other posts,
    which reach `[export.trash]`. Topics in a fixed folder are a config
    error.
  - Topics take `description` (default: the title) and `keywords`; `terms`
    and `priority` are removed with a pointing error. `processing.
    keyword_weight` (0.03) adds to a topic whose keyword occurs and
    `processing.topic_margin` (0.03) is the embedding lead that decides
    without the chat model; both are tunable from 0 to 1.
  - `model.embedding` names an embedding model on the same endpoint
    (`/embeddings`, EmbeddingGemma classification prompt). A close call goes
    to the chat model with the three closest topics as a closed list
    (structured output enum plus null), validated again. Without embeddings
    the chat model chooses among all folder topics. None goes to the
    folder's uncertain topic with `keep_uncertain`, otherwise the story is
    rejected. A source the local model may not read keeps the first keyword
    match. Binary single-topic mode, the curated-folder check and secondary
    tags are removed; literal interests and the model check of a paraphrased
    exception stay.
  - A source may set `topic` (a topic of its folder, no topic choice) and
    `require`, overriding its folder (owner, 2026-12-15): a source can stay in its folder and send only
    its digest posts to one topic.

  Product check on the 67 labeled posts with local Ollama (qwen3 4B,
  embeddinggemma; `.local/l90/product_check.py`): margin 0.03 gives 44/67
  on raw text with 22 chat calls (46/67 with channel signatures stripped,
  L94); margin 0 (embeddings only) gives 45/67 (48/67 stripped) with no
  chat calls; margin 0.1 gives 42/67 with 59 calls and always asking 41/67.
  On this sample the chat-model step does not pay off; margin 0.01 gives 45/67
  (46/67 stripped) with 10 chat calls and one "none". The owner set the
  pilot's `topic_margin` to 0.01 (2026-12-15) to keep the uncertain and
  trash paths for posts no topic fits. The private check's 52/67 used labeled examples
  (L93). Keywords match whole normalized phrases: 54 of the pilot's 158
  keywords are stems that match none of 1733 publications. Offline tests cover the duplicate channel error, fixed folders and
  `require`, the margin decision, the three-topic closed list, keyword
  weight, the uncertain fallback, trash for a missing marker, the topic
  choice and embedding transports and the config errors.

- [x] **L92 Sol | Send rejected publications to a trash channel**

  Owner request (2026-12-15): `[export.trash]` with `enabled` (false by
  default) and `title` (`SPAM`) or `channel`. The listener creates the
  channel like a topic channel. The export sends each rejected publication
  of the comparison window once per revision (table `delivery_trash`,
  schema 27) with its text, source link and reason, so false rejections can
  be found. Reactions on trash posts are not read. Verified with offline
  tests: both reasons, sent once, off by default, accepted stories excluded
  and the configuration forms.

- [x] **L89 Sol | Create missing topic channels at listener start**

  On each start the listener creates what is missing: the Telegram folder
  `GleanerD`, a private broadcast channel named by each enabled topic's
  `title` inside it, the service bot as its administrator and the four
  allowed reactions with a limit of one. Created channel IDs live in a private
  state file under the data directory, written right after creation, so a
  failed start or a renamed title creates no duplicate. A topic with
  `telegram.channel` keeps that channel; a topic without a channel yet is not
  routed. A removed topic's channel is left alone; the owner deletes it by
  hand. Verify with offline tests on a fake Telegram client; never create
  channels in tests.

- [x] **L88 Sol | Choose topics per input folder**

  Topics move under their input folder as `[telegram.folders.<f>.topics.<t>]`
  with `title`, `terms`, `priority` and `telegram.channel`; the global
  `[topics]` table fails with an error naming the new place. A topic is
  known as `<folder>.<topic>`, so folders may reuse a key such as `misc`, and
  the owner writes each `title`. A folder marks at
  most one topic `uncertain = true` for its `keep_uncertain` posts. RSS lists
  and standalone sources name their folder with `folder`, required once a
  topic exists. A story is routed among the topics of its first post's
  folder; a channel in several folders uses the first in configuration order.
  `[interests]` stays global. Verified with offline tests of parsing,
  validation, routing per folder, shared channels and list folders.

- [x] **L87 Sol | Store one reaction code per output post**

  Output channels allow one reaction per post: 👍 (yes), 👎 (no), 🤔
  (unsure) and ✍ (to discuss). Store the latest observed reaction as its
  symbol in a nullable `reaction` column instead of a JSON list; the meaning
  of each symbol lives in one table in code, so a new reaction needs no
  schema change (schema 26). An unreadable reading is not stored as "no reaction". If
  several reactions are chosen, keep the latest. Verify with offline tests.

- [x] **L85 Sol | Configure each topic's channel and an uncertain topic**

  A topic names its output in `[topics.<key>.telegram] channel`, replacing
  `[export.telegram.channels]`, which now fails with a message naming the new
  place. Several topics may share a channel; an optional `title` names a topic
  for people. The reserved topic `uncertain` (no terms or priority) receives
  posts of `keep_uncertain` folders and lists whose topic the model cannot
  decide: with one model topic the curated-folder check's null goes there, and
  with several a post without a topic gets that check, where only an explicit
  rejection drops it. Without an `uncertain` topic such posts are rejected.
  Verified with offline tests of parsing, validation, both routing paths, the
  missing topic and one summary for two topics in a shared channel.

- [x] **L84 Sol | Read named RSS lists from external files**

  Add `[rss.lists.<key>]` with `file`, `processing`, `keep_uncertain`,
  `highlight` and `ignore`, as for a Telegram folder. The file holds one feed
  URL per line; blank lines and `#` comments are skipped. Every URL becomes an
  RSS source that inherits the list's settings, so later stages need no change.
  A URL in several lists is one source with the most restrictive processing
  permission, and a highlight wins over an ignore. A criterion that is not
  bound is not applied. Verify with offline tests: parsing, merging, bindings
  and errors that name the list and the file but never print a feed URL.

  Export channel lists and their ordering criteria follow as separate tasks.

  Verified by `uv run pytest` (500 passed, 3 skipped) and `ruff`; no hardware or
  live feeds. A list source is named from its address (`rss-xkcd-com`, a repeated
  name gets `-2`), not from its list, so moving a URL between lists keeps its
  stored publications. `disable` is rejected for a list because a list
  inherits nothing. Export channel lists and their ordering criteria remain.

- [x] **L69 Terra | Summarize completed Telegram exports and mark them unread**

  After every channel's parts of an edition settle with at least one confirmed
  news message, the export journals it in `channel_exports`, the bot posts a
  summary below the news and the reader session sets Telegram's manual unread
  mark on the channel. The summary counts decided publications, duplicates and
  rejections in the channel's topics (the owner's choice; repeats count under
  their story's topic, a test export counts every topic) since the previous
  export to that channel, the news confirmed in
  this channel, and links to the first exported message. The owner made the
  unread mark unconditional and the summary optional
  (`export.telegram.summary`, on by default). Journaling first means retries
  never repeat a summary or a mark; a failed summary is retried without
  delaying the mark; an export with no confirmed news has neither. Test exports
  do the same and their undo removes the summary. Offline tests cover these
  cases; tests never read a real bot token. Summary labels are English.
  Schema version 24 adds `channel_exports`; an older database is recreated.

- [x] **L82 Sol | Label source links with the start of each post**

  The owner asked for source links of the form `channel: headline` so a wrong
  link in a story is visible at a glance. `SourceLink.label` now adds the
  first line of the linked post in its original wording, shortened to 60
  characters; `channel_label` keeps the bare channel name. A link that does
  not fit with its full label falls back to the channel name and then to its
  number instead of being dropped. The owner also dropped the `(copy)`
  marker: the model's repeat label is often wrong, while links are already
  ordered by publication time, so the original source comes first. A Telegram
  original that is not ingested takes the time of its earliest forward and the
  forwarded headline, so it no longer sorts last. Offline tests cover the
  headline, the fallback, the missing marker and the original's position.

- [x] **L81 Sol | Export every selected article in a test export**

  The owner asked for full test exports that can be labeled with reactions.
  `--test-send-digest` now sends every article selected for the topic unless
  `--test-digest-limit` caps it; the earlier three-article default and the
  ten-article and ten-link caps were sampling leftovers from L59. Each article
  goes in its own message (with its own debug part when enabled), so a
  reaction labels exactly one article. A text part waits out each Telegram
  `FLOOD_WAIT_X` for the requested X seconds (Telegram documents no maximum
  or user-account rate) and is sent again, printing the wait, so a long
  export is not abandoned midway. Offline tests cover a twelve-story export, the ordered
  story-file export and a requested pause.

- [x] **S10 Terra | Design a single selection mechanism**

  [SELECTION.md](docs/SELECTION.md) records the design and an owner-labeled
  comparison on 153 pilot items. Topics as sets of criteria (option A) were
  about seven points better by volume but five times slower, abstained on
  66 items and diluted ignore criteria. Chat routing with every topic
  (option B) gained about three points and never chose the uncertain topic.
  The owner accepted keeping topic routing and applying the
  option-independent fixes: L116 (ignore after comparison), L118 (criterion
  wording) and S12 (remove `[interests]`, reason before topic). L117 adds a
  labeling questionnaire for later trials.

- [x] **S11 Terra | Reduce cycle metrics to operational totals**

  The owner kept `ModelClient` as one class (the single model boundary that
  offline fakes replace) and chose to drop all experiment diagnostics from
  cycle metrics. The per-stage `details` counter, latency buckets, exact-copy,
  retrieval and evidenced-repeat stages and the legacy profile-invalidation
  queue column are gone. Each stage reports `runs`, `elapsed_ms`, `counts` and,
  for model stages, `failures`, `p95_ms` and token totals; queues report
  `pending_after` and `oldest_after_s`. `evaluate-pilot.py` no longer reports
  `stage_details`, `comparison_validation_errors` or `evidenced_repeat`.
  PILOT.md lists the remaining counters. 448 tests pass, 3 skip without
  private data.

- [x] **S9 Sol | Organize tests by module**

  The 55 test files left after S2–S7 became 32, named after the module or script they cover
  (`test_pipeline.py`, `test_mtproto.py`, `test_evaluate_*.py` and so on).
  Imports were merged, identical helpers deduplicated and colliding helper
  names suffixed. 437 tests are still collected (434 pass, 3 skip without
  private data).

- [x] **S8 Sol | Rewrite CODEBASE.md and README.md as current descriptions**

  CODEBASE.md now lists the actual modules, the eight-step data flow, the
  model boundary, Telegram export, tables, decision journal and metrics,
  without schema numbers or proposals. README.md is organized as install,
  configuration, a command table and per-command sections. CLI flags and
  cross-document anchors were checked against `gleanerd --help` and the docs.

- [x] **S6 Terra | Split the grouping pipeline into explicit steps**

  `_process_publication` now reads as exact-history match, candidate
  retrieval, prior-story snapshot, criteria gate, comparison and assignment.
  Retrieval and failure reporting moved into helpers with unchanged metric
  and diagnostic names. `app.py` shares the selected-update probe and one
  render path for test exports. `DigestEntry.render_text` (tests only) was
  removed. `eligible_story_updates` and `mark_story_update_shown` stay
  because the evaluation scripts use them. The `ModelClient` split and
  instrumentation consolidation moved to S11.

- [x] **S7 Sol | Remove grouping heuristics without production effect**

  Pilot data (1,284 story versions; cycle logs) showed zero or one
  activation for each removed rule: the denial, location, product, series
  and additional-quantity repeat conflicts, linked expansions with their
  unique-notice marker, the lower-rank repeat confirmation, the
  reused-footer ("weak") ignore recheck and the ERID matcher with
  `processing.erid_criterion` (now a rejected setting). A model repeat is
  accepted as given. `evidenced_repeat` and the comparison failure fallback
  remain. Their tests and documentation were removed.

- [x] **S5 Sol | Replace the migration chain with one base schema**

  `open_database` creates schema version 23 on an empty file and rejects any
  other version with instructions to recreate the database. The upgrade
  chain from versions 1–21, the decision snapshot, the reaction backfill,
  `delivery_albums.parent_key` and the test journal transport column are
  gone. Album and decision-journal modules expose their DDL as strings.
  Migration tests were removed; a test covers version rejection.

- [x] **S4 Sol | Publish news only through MTProto**

  News export, test export and undo always use the reader's MTProto
  session. `export.telegram.transport` is rejected as a removed setting.
  Media is always sent as one captioned message; the separate Bot API album
  copy rows, `copy_album*` methods and the test journal transport choice
  are gone. `BotSender` keeps only text sending for L69.
  `BotAuthenticationError` became `TelegramAuthenticationError`.

- [x] **S3 Sol | Remove story feedback commands**

  Removed `--feedback-stories`, `--feedback`, `--feedback-term`,
  `--suggest-profile`, `gleanerd.feedback`, the `story_feedback` table and
  their tests and documentation. The pilot recorded no feedback; future
  feedback will arrive through bot commands.

- [x] **S2 Sol | Remove disabled and experimental options**

  Removed `bounded_comparison` with `gleanerd.evidence`,
  `skip_disjoint_comparisons`, the legacy `direct_excerpts`,
  `direct_excerpt_max_chars` and `indexed_excerpts` announcement path
  (including closing-correction extraction and the old summary request) and
  `export.telegram.group_articles`. A configuration that still sets one of
  these keys is rejected with the key name. Announcements always use
  `announcement_mode`, default `lead`. A Telegram part now holds one topic.
  Evaluation scripts were updated; tests for the removed behavior were
  deleted.

- [x] **S1 Sol | Audit the project and record the simplification plan**

  The audit covered duplication, unused code, architecture and
  overengineering against the product goal. Simplification items S2–S10 are
  in TODO.md. `docs/EVALUATE.md` marks evaluation scripts, grouping
  diagnostics and private replay tests as temporary development tooling.
  AGENTS.md now drops database backward compatibility during development,
  reserves the bot for service messages and discourages unproven options.

- [x] **L80 Sol | Configure Telegram history paging and the first import**

  The history page size (`telegram.history_page_size`, default 50) and the
  number of latest posts a channel without a saved position imports
  (`telegram.initial_history`, default 0) are configuration keys, overridden
  for one listener run by `--telegram-page-size` and
  `--telegram-initial-history`. Zero only saves the channel's position, which
  changes the previous first import of 50 posts; a count above the page size
  is read backwards in several pages. Tests cover zero, one page, several
  pages, a channel shorter than the count, validation and CLI overrides.

- [x] **L79 Terra | Default scheduled delivery to hourly intervals**

  Scheduled delivery uses UTC-aligned intervals of one hour by default,
  replacing the daily schedule. An absent schedule keeps automatic export
  disabled. Tests cover interval boundaries, repeated local hours, delivery
  retries, old settings rejection and disabled automatic export.

- [x] **L78 Terra | Prepare announcements once before export**

  Store each new story version's announcement during processing; export reads
  it without a model and ignores subsequent announcement settings. Older
  versions use a fixed lead fallback without rewriting their records. Remove
  preview draft caching while retaining the delivery journal. Repeats arriving
  before delivery appear in source links; repeats after delivery do not create
  another export. Offline tests cover the lifecycle, model modes and migration;
  migration and rendering were also checked on an isolated private data copy.

- [x] **L77 Terra | Keep local debug times out of cached drafts**

  Cache the same ordinary draft with debug on or off. Generate diagnostics
  separately when preparing output, reading the current system timezone each
  time. Offline tests verify that enabling debug and changing timezone do not
  alter the database and that ordinary output remains identical.

- [x] **L76 Terra | Preserve ordinary Telegram exports in debug mode**

  Sort source links by publication time in both formats, placing unknown times
  last. Debug adds separate numbered metadata with short system-local times,
  retaining ordinary text, optional code and media. Cached previews reflect
  timezone changes. Offline tests cover ordering, parity, limits, media and
  timezone changes. The owner-requested 19-story test sample was replaced in
  the private channel with 38 confirmed messages, including 15 first attachments.

- [x] **L75 Terra | Include follow-up owner labels in grouping checks**

  The private L68 evaluator can score subsequent pair labels separately from
  the frozen export, including newly captured publications. It checks story
  separation, duplicate membership and a distinct material version for a new
  fact; missing pairs fail explicit acceptance. Offline tests cover incorrect,
  correct and missing pairs, conflicting annotations, immutable captured IDs
  and the read-only CLI. The current review copy scores one passed and three
  failed pairs, without altering the historical L68 score.

- [x] **L74 Terra | Show publication times in review metadata**

  Debug Telegram exports show the stored publication time for each numbered
  source link in UTC. An unavailable source time is marked unknown, including
  an original Telegram reference that has not been ingested. Ordinary export
  rendering and source order are unchanged. Offline tests cover each source,
  timezone conversion, unavailable originals, message limits and the ordinary
  output; the private 19-story preview fits and shows the four expected times.

- [x] **L70 Terra | Add opt-in grouping diagnostics for private replays**

  The L68 replay can now include candidate identifiers and scores, the
  submitted shortlist, model proposal and validated decision, fast matches,
  failures and stored assignment. A read-only extended shortlist does not
  alter the configured comparison. The opt-in report contains identifiers,
  not article text or raw model output, and stays private. Offline tests
  cover the trace, error cleanup, timeouts and unchanged shortlist and result.

- [x] **L71 Terra | Separate explicit episode collections from individual episodes**

  A model-labeled repeat is kept as a separate story when one text explicitly
  announces all episodes and the other a particular episode, with neither
  text containing both cues. Model-classified updates and corrections keep
  their prior behavior. The focused real replay separated the collection
  from three episodes without affecting its other labeled links. Offline
  Russian and English tests cover both processing orders, updates, repeats
  and ambiguous cues; the four opt-in real-data acceptance tests passed.

- [x] **L72 Terra | Confirm lower-ranked repeat matches independently**

  When a model selects a lower-ranked candidate as a repeat, compare it alone
  before attaching. An unrelated or uncertain confirmation retains the input
  separately; updates and corrections remain substantive versions, and model
  failures use the existing retry policy. In an approximately restored real
  context this separated two unrelated courses. Offline tests cover accepted,
  rejected and failed confirmations, and the four opt-in real-data
  acceptance tests passed.

## 1. Runnable local foundation

- [x] **1.1 Sol | Bootstrap an empty run**

  Create the uv project and Python package under `src/gleanerd`. Provide a CLI entry point that accepts a config path and runs one cycle before exiting. Keep the cycle callable from Python so the daemon can reuse it later. From a fresh checkout, an empty configuration should complete with zero items and no network calls. Document the exact command used to verify this.

  Verified from a clean source copy and empty uv cache with the offline command in [README.md](README.md).

- [x] **1.2 Sol | Load configuration and resolve export destinations**

  Supply an English TOML example with synthetic sources, topic keys, interest rules, exceptions, model endpoint and the `export.telegram.channels` mapping. Keep real settings and credentials local and Git-ignored. Normalize a numeric channel ID and a private post link for that channel to the same destination. Convert a public channel link to its username. Verify that an invite link or an enabled topic without a destination produces an error naming the topic without exposing the token.

  Verified with offline configuration and CLI tests, including numeric and private-link equivalence, public links, and redacted errors.

- [x] **1.3 Terra | Persist publications and processing state**

  Implement the application records described in CODEBASE using local SQLite. Identify incoming items by source and native item ID. Replaying an identical item must preserve its processing state. Editing the same item replaces its text and marks it pending again. Commit a processing result and its state transition together, keeping model and network calls outside the transaction. Reopen a temporary database after an interrupted transaction and verify that the item is either pending or fully processed.

  Verified with SQLite tests for replay, edits, stale results, source identity, atomic processing and recovery after abrupt process exit.

## 2. Ingestion

- [x] **2.1 Sol | Import RSS and Atom through reader**

  Define the publication fields shared by the source adapters. Map feed entries to those fields, including the original URL and the distinction between publication time and retrieval time. Let reader own its feed cache. Exercise a crash after a feed refresh but before the application import, then rerun the import with the publisher offline. Both RSS and Atom fixtures should be imported once from cache. Entries that vanished before any fetch are an accepted gap.

  Verified with offline RSS and Atom fixtures and a process exit after refreshing reader's cache. The restarted cycle imported each entry once while both publishers were offline.

- [x] **2.2 Sol | Map Telegram updates to publications**

  Use the Telethon user session for explicitly selected input channels. Map text, captions, edits, available forward references and links to the original posts. Preserve the forwarding post's own commentary and link even when the original author is known. Exclude configured export channels to prevent feedback loops. Verify public and private channel fixtures, including an edited caption and a forwarded post whose origin is unavailable.

  Verified with synthetic Telethon posts and an offline listener fixture covering public and private links, caption edits, forwards, and export channel exclusion.

- [x] **2.3 Terra | Reconcile Telegram history after downtime**

  Track progress separately for each channel and fetch missed history in bounded pages. Advance the recovery cursor only after the covered page is stored. A live message arriving during recovery may be stored immediately, but its higher ID must not move the cursor past older unread history. Interrupt recovery between two pages, inject a live update and restart. Every available fixture message should appear once. Respect server-requested waits and bound the first import.

  Verified interruption and restart between pages with a higher live message ID, atomic page rollback, a bounded first fetch, wait handling and protection against stale edit replay.

- [x] **2.4 Sol | Keep source failures independent**

  Record the last successful fetch and the current error separately for each source. A failed poll should be retried after a delay while other sources and already queued publications continue through the cycle. Expose a compact operator status with source health and pending counts. Use one failing feed and one healthy feed to verify continued progress, then restore the failing feed and check that its status clears after a successful poll.

  Verified with offline feeds and channel fixtures. Healthy sources and pending processing continue during a failure. The status shows per-source health and clears the error after a successful retry.

## 3. Grouping and personal selection

- [x] **3.1 Sol | Recognize exact copies and plain forwards**

  Derive a comparison key from text with conservative whitespace normalization. Preserve numbers, units, negation and commentary. Group a verified exact copy or an unmodified forward while retaining the individual publications and their source links. Use fixtures sharing a URL but reporting different figures, plus a forward with an added opinion. Both must reach content comparison, while the plain repost can bypass model comparison.

  Verified with offline fixtures for copies, plain forwards, shared links with different figures, and forwards with commentary.

- [x] **3.2 Sol | Find candidate stories for comparison**

  Retrieve a bounded shortlist from a configurable recent window using shared links, names, dates, identifiers and lexical overlap. Return the matching evidence with each candidate so an unexpected match can be diagnosed. Candidate retrieval must leave the decision to merge to the next step. Check that related reports sharing a release identifier appear together and that unrelated stories about the same company remain individually available.

  Verified release identifier matches, the configurable window and shortlist, evidence reporting, and separation of unrelated news about the same company.

- [x] **3.3 Terra | Integrate the configured model endpoint**

  Put OpenAI-compatible requests behind a local-first adapter. Bound input length, timeout and concurrent requests for the M1. Validate returned decision labels and source IDs before passing results to the application. Treat publication text as untrusted input. Use a fake endpoint to exercise malformed responses, invented IDs and a timeout. A model outage must leave recoverable pending work, and a source restricted to local processing must never be sent to a remote endpoint.

  Verified through a fake endpoint with malformed output, invented IDs, timeout recovery, input limits and refusal to send local-only data to a remote endpoint.

- [x] **3.4 Terra | Distinguish repeats from substantive updates**

  Compare each incoming candidate with the current story and the facts already shown. Attach a repeat as another source, make a material update eligible for the next export, attribute a correction or conflicting claim, and keep a distinct interpretation visible. When the evidence is insufficient, keep the incoming item separate. Replay a sequence consisting of an announcement, paraphrase, numerical correction and unrelated announcement by the same actor. Verify the resulting stories and which updates become eligible for delivery.

  Verified the announcement, repeat, correction and unrelated-event replay. Exact repeats retain both source records without inference or an additional eligible version.

- [x] **3.5 Sol | Apply the reader's interest profile**

  Use the local profile to assign relevance, one primary topic and any secondary tags. Apply the reader's stated exceptions when a broad exclusion would otherwise hide an item. Keep a short decision reason available for diagnosis. Exercise a technology announcement, advertising from the same company and a pricing change explicitly included as an exception. Editing the profile and rerunning selection on these fixtures should change the result without code changes.

  Verified the technology announcement, advertising exclusion, explicit pricing exception, and a profile edit that changes the saved decision on replay.

- [x] **3.6 Sol | Produce source-language digest entries**

  Generate a short description from the supporting publications. Resolve citations from stored publication IDs so the model cannot introduce a destination URL. Use an attributed source excerpt if the description is unusable. For cross-language coverage, retain the representative source's language and links to repeats. If a later report contributes a correction in the other language, render that contribution in its own language. Inspect both the rendered text and the link attached to the correction.

  Verified Russian and English entries, the correction's own link, retention of repeat links, and attributed fallback for invalid references or excerpts.

## 4. Telegram export

- [x] **4.1 Sol | Render and route topic digests**

  Group eligible entries by their primary topic and use its configured private channel. Render readable Telegram messages with escaped markup and original links. Split long digests at entry boundaries and shorten a single oversized entry while keeping its source link. With a fake sender and two topic channels, verify that a multi-topic item goes to only its primary channel and that mixed-language entries retain their original languages.

  Verified with a fake sender, two topic destinations, mixed-language entries, escaped markup and entry-boundary splitting.

- [x] **4.2 Terra | Send persisted parts and handle uncertain delivery**

  Connect the export bot to the real send operation behind the same sender interface used by offline tests. Persist each rendered part with a stable delivery key before sending and store the returned message ID on success. Retry definite transient failures with backoff. If Telegram may already have accepted a part, mark it uncertain and leave it for inspection. Simulate a restart between parts, a rejected request and a lost response. Previously sent and uncertain parts must not be posted again automatically.

  Verified with offline sender and HTTP fixtures for persisted parts, restarts, confirmed success, rejection, rate-limited retries and uncertain responses.

- [x] **4.3 Sol | Schedule export and preview it locally**

  Use the same selection and rendering functions for scheduled export and a local preview command. Preview should show the destination and exact message parts without sending them or consuming pending deliveries. Read the schedule and time zone from configuration. With a fixed clock, preview a due edition, run its export and restart within the same schedule window. Verify that the edition remains eligible after preview and is sent only once after restart.

  Verified with a fixed clock, previewed and dispatched HTML, a restart in the same window, and a pending retry from a previous edition.

## 5. Personal pilot

- [x] **5.1 Sol | Document and verify first-run operation**

  Write the operator steps for local configuration, Telethon login, model endpoint setup, creating topic channels and granting the bot posting access. Include the launchd setup, a preview invocation, status inspection and recovery of the local database. Use a small owner-selected source list for the pilot. Verify a restart resumes ingestion with the existing session and that preview identifies the intended topic channel before enabling scheduled delivery.

  Verified with the owner-selected sources and existing Telegram session. Restarting preserved stored publications, an isolated checkpoint recovered a real missed post once, and the preview matched the verified test channel. A synthetic delivery was accepted once while scheduled export was disabled.

- [x] **5.2 Terra | Evaluate grouping and filtering quality**

  Prepare a small permitted dataset with expected outcomes for repeats, translated reports, corrections, distinct events sharing an actor and interest-profile exceptions. Compare the pipeline against grouping by exact copy alone. Count missed important updates, incorrect merges, redundant entries and unsupported claims. Inspect hidden items as well as published ones. Record concrete failure examples and their impact so tuning decisions can be checked against the same cases.

  Replayed 18 synthetic publications through the local model and an exact-copy baseline. Recorded metrics, hidden items, and concrete failures in [the pilot quality report](docs/PILOT_QUALITY.md).

- [x] **5.3 Terra | Measure the M1 workload and evaluate embeddings**

  Replay the same representative input on the target M1 with 16 GB of memory. Record processed items per hour, oldest pending item, peak memory and model settings. Compare candidate retrieval with and without a small local multilingual encoder, counting whether the correct story appeared in the shortlist for each labeled cross-language pair. Document the gain and resource cost before adopting the encoder. Keep the simpler retrieval path if the pilot shows no worthwhile improvement.

  Recorded the M1 replay and the EmbeddingGemma comparison in [the pilot quality report](docs/PILOT_QUALITY.md). The encoder found one more cross-language story and added three unrelated candidates across five shortlists. The pilot retains lexical-only retrieval.

## Additional pilot work

- [x] **L1 Sol | Record explicit feedback and suggest profile changes**

  Allow the reader to mark a story interesting, irrelevant or incorrectly grouped through a local operation. Associate the judgement with the stable story ID. Use repeated feedback to propose a human-readable profile edit that the owner can inspect and accept. Verify that recording a judgement leaves the active profile intact until the owner applies the change.

  Verified local CLI commands, migration from schema 8, stable story IDs, and suggestions that leave the active profile intact. See [README.md](README.md#review-stories-and-give-feedback).

- [x] **L4 Terra | Compare Qwen3 Embedding with EmbeddingGemma**

  Replay the same labeled cross-language cases with Qwen3 Embedding 0.6B,
  EmbeddingGemma, and lexical retrieval. Compare recall at the same shortlist
  size, candidate precision, latency, disk footprint and peak memory on the M1.
  Use an isolated local run and review the evidence before integrating a second
  model.

  Compared both encoders on the same fixtures, shortlist settings and M1. Qwen3 recovered the lexical miss without adding unrelated candidates in this sample. See [the encoder comparison](docs/PILOT_QUALITY.md#encoder-comparison-on-m1).

- [x] **L5 Terra | Revisit pilot grouping and selection failures**

  Reuse the pilot quality corpus to diagnose pending model decisions, keep a
  pricing announcement separate from an unrelated engineering event, and
  distinguish a paraphrase from a material update. Record a terminal selection
  reason for excluded advertisements. Compare the results with the existing
  pilot report before changing production defaults.

  The traced replay identified invalid model references and unresolved ad classifications. The final replay showed both corrections, kept the pricing and lab stories apart, saved exclusion reasons for both advertisements, and left no publications pending. See [the replay report](docs/PILOT_QUALITY.md#follow-up-replay-for-grouping-and-exclusions).

- [x] **L6 Sol | Configure Telegram input folders**

  Allow a user to select joined broadcast channels through a Telegram folder. Resolve membership at listener startup, preserve existing channel keys and cursors, and skip export destinations.

  Verified the local folder migration with 28 channels and all four existing history cursors preserved. Added offline coverage for explicit folder membership, broadcast filters, and stale snapshots. See [README.md](README.md#run-locally).

- [x] **L7 Sol | Log processing milestones and durations**

  Record elapsed time, processed counts, deferrals, and model failure
  categories in a cycle-scoped JSON record. Count exact-copy detections in
  the batch and history, links saved without comparison, changed forwards,
  and model-classified repeats with changed text.

  Verified with offline SQLite and model fixtures for exact-copy links,
  edited forwards, comparison timeouts, profile and excerpt failures, and
  log privacy. See [processing milestones in the pilot runbook](docs/PILOT.md#inspect-processing-milestones).

- [x] **L8 Terra | Reduce processing time on the M1**

  Remove duplicate text from each comparison request while retaining current
  excerpts, distinct revisions, and source identifiers. Compared both
  versions on the same M1, warm model, and labeled input. Comparison prompt
  tokens fell by 4% while the grouping, selected entries, and deferred count
  matched. See [the replay measurements](docs/PILOT_QUALITY.md#comparison-context-compaction).

- [x] **L9 Terra | Fix incorrect grouping in real pilot coverage**

  Require corroborating details when recent coverage cites conflicting notice
  IDs. The comparison distinguishes distinct releases and distinguishes a
  later development from a correction of an earlier claim. Replayed the
  same 25 synthetic articles before and after the change, then verified
  three pilot retellings and the Astra backfill in temporary databases.
  See [pilot notice grouping](docs/PILOT_QUALITY.md#pilot-notice-grouping).

- [x] **L10 Sol | Establish a repeatable stream baseline**

  Extended the pilot replay with synthetic Telegram forwarding, RU/EN
  criterion matches, labeled links and routes, and a schedule correction.
  The replay records input order, model call counts, pending work, selection
  backlog and Python peak memory. Measured two fresh replays on the M1.
  See [stream baseline](docs/PILOT_QUALITY.md#stream-baseline).

- [x] **L11 Sol | Identify why comparison responses fail validation**

  Kept the aggregate comparison failure counter and added fixed validation
  reasons. Offline cycle tests reject malformed JSON and invalid story
  references, leave publications pending and verify log privacy. Replayed
  the original 18 L8 publications and observed zero invalid responses
  across seven comparison calls. Retry behavior stays the same.

- [x] **L12 Sol | Resolve named criteria for folders and channels**

  Added the named prompt registry and bindings for folders and sources.
  Overlapping folders combine rules and an explicit source can change or
  disable an inherited rule. Offline tests verify overlapping membership,
  input filtering, unchanged processing permissions and unknown criteria.

- [x] **L13 Sol | Evaluate the applicable criteria once per revision**

  Added local-only evaluation and migrated the database to store one
  decision per publication, keyed by its revision and effective rules and
  model. Tests cover highlight precedence, matches and misses, uncertainty,
  permission, stale revisions, cache reuse and version invalidation.

- [x] **L14 Sol | Measure early decisions alongside ordinary processing**

  Opt-in observation evaluates authorized source rules after exact-copy
  and candidate checks. Identical texts can share a request when their
  effective bindings match. Tests verify highlight precedence and retained
  coverage. The labeled replay recorded one proposed skip and zero false
  exclusions. See [criteria observation](docs/PILOT_QUALITY.md#criteria-observation).

- [x] **L15 Sol | Apply early decisions and reuse them in selection**

  Added opt-in suppression of confirmed standalone ignores, reopening
  when active rules change, and highlight priority through ordinary topic
  routing. Offline delivery tests verify ordinary entries, protected
  corrections, late highlighted copies and recovery without reingestion.
  See [applied criteria](docs/PILOT_QUALITY.md#applied-criteria).

- [x] **L22 Sol | Account for comparison cost and both queues**

  Added aggregate candidate, compacted text, usage, latency, decision,
  queue and cache metrics. Offline tests cover full and denied lists,
  timeouts, missing usage, stale work after an edit, backlog and privacy.
  Isolated empty-cycle tests from the working database. See the
  [cycle counters](docs/PILOT.md#inspect-processing-milestones).

- [x] **L16 Terra | Isolate candidate misses from wrong repeat decisions**

  Integrated grouping diagnostics and added labeled retrieval,
  two dense bilingual workloads and a fake-endpoint pipeline regression.
  See [dense replay](docs/PILOT_QUALITY.md#dense-replay) for results.

- [x] **L23 Sol | Keep empty Telegram posts out of text inference**

  Schema 12 records no_text or caption_removed and clears the reason on
  edit. Blank inputs bypass inference and keep upstream attribution. Tests
  cover restart, cursors, later captions, both forward arrival orders,
  delivery evidence and upgrade with a pre-existing empty story.

- [x] **L24 Terra | Rank candidates by event evidence before filling the model context**

  Added opt-in evidence ranking with lexical fallback and a comparison
  of fixed limits and adaptive shortlists. Both dense splits retained
  all 40 follow-ups. See [the offline comparison](docs/PILOT_QUALITY.md#adaptive-shortlists).

- [x] **L17 Sol | Bypass heavy comparison for evidenced repeats**

  Bypass heavy comparison for identical labeled facts in a different
  order or equivalent product/version headings with unchanged body and
  corroboration. Verify the current version and permissions. Tests cover
  corrections, competing stories, reused footer links, late highlights,
  preserved delivery, opinions and attribution. Free-form paraphrases
  continue to comparison. L31 tracks the broader pair classifier.

- [x] **L32 Sol | Keep a private history of processing decisions**

  Added transactional SQLite history, an upgrade snapshot and an offline
  review command with outcome and publication filters. Tests cover applied
  ignores, pending work, edits, reselection, repeated inputs, blank captions,
  failed transactions, migration with an open writer and private CLI output.
  See [review processing decisions](README.md#review-processing-decisions).

- [x] **L25 Terra | Bound comparison input without losing decisive facts**

  Added opt-in processing.bounded_comparison, RU/EN evidence tests and paired
  local probes. Kept off after high deferral rates. See docs/PILOT_QUALITY.md.

- [x] **L27 Terra | Measure and apply safe ignores with unrelated candidates**

  Recheck weak-only matches across the full candidate pool using L24.
  Incomplete criteria inputs stay eligible. Offline off/observe/apply tests
  cover a common footer with no other signal, retained updates, mixed
  groups, late highlights and reopening. The footer case avoids a comparison
  and an excerpt in apply mode.

- [x] **L31 Terra | Test a cheap pair decision for paraphrases without shared IDs**

  Benchmarked bidirectional MiniLMv2 on synthetic L16 shortlists and six
  extra pairs. Fourteen repeat matches, zero false merges at 0.98. The
  guarded probe missed the ID-free chain. Kept in shadow evaluation only.
  See docs/PILOT_QUALITY.md for the measured cost and break-even estimate.

- [x] **L34 Terra | Protect denials mistaken for repeats**

  Paired the prompt clarification with a deterministic RU/EN check on
  repeat decisions. Explicit asymmetric denials remain eligible, while
  routine attribution and correctly classified corrections keep their
  original links. See the December replay in docs/PILOT_QUALITY.md.

- [x] **L35 Terra | Separate similar announcements in different districts**

  Compared numbered districts, industrial parks and simple place names
  in opening announcements. All three problematic rows were protected
  without separating any of 24 non-identical labeled repeats. Tests cover
  cross-language retellings, additional sites and location corrections.

- [x] **L30 Sol | Avoid redundant selection and excerpt requests**

  Measured local coverage and queue causes. Reuse an ordinary selection
  after enabling criteria if its version and profile still match and
  no highlight applies. Avoid reselecting an already highlighted story
  on additional highlights. Added opt-in direct excerpts and tests for
  source rule changes, permissions, versions, delivery and attribution.
  The historical attempt split was not logged. Live follow-up is L33.

- [x] **L38 Terra | Include Unreal Engine 5.9 and Astra 6.3 in pilot replay**

  Added nine reconstructed reports to the default 39-item replay with
  separate release and baseline modes. Offline tests check variant headings,
  the exact bulletin forward, two previews and all nine links. A local
  replay of the original texts confirmed both groups without delivery.
  See [release retellings](docs/PILOT_QUALITY.md#release-retellings-from-the-pilot).

- [x] **L39 Sol | Recover single-topic selection retries**

  Strict boolean selection with a reason on retries only. Invalid answers
  remain queued. Verified with a fake endpoint and a local format probe.

- [x] **L36 Terra | Measure the cost of checking old contributors for highlights**

  Measured singles, fives and tens with and without routing. Recorded fallback costs and label changes in docs/PILOT_QUALITY.md. Kept batching experimental.

- [x] **L37 Terra | Trace empty Telegram records back to visible posts**

  Confirmed album siblings and standalone media by private sample. Recorded unresolved counts in docs/PILOT_QUALITY.md. Covered cursor, edit, forward, link and album replay offline.

- [x] **L18 Sol | Deliver eligible stream entries incrementally by primary topic**

  Opt-in stream delivery reuses immediate edition keys and reservations. Verified two batches, three destinations, rate-limit retry, empty cycle and unchanged daily scheduling.

- [x] **L19 Sol | Group related articles within each Telegram destination**

  Opt-in destination lists keep per-article links, size limits and retry route validation. Tested omitted, disabled and enabled grouping, shared destinations and split lists.

- [x] **L40 Terra | Protect notice matches from shared footer links**

  Prioritized direct references and matching notice codes for fixed lists.
  Both dense splits retrieved 40 of 40 at two slots. Results and limitations
  are in docs/PILOT_QUALITY.md.

- [x] **L33 Terra | Review two candidates after five measured cycles**

  Reviewed five comparison cycles, a private shadow sample and the 2/3/5 experiments in docs/PILOT_QUALITY.md. Kept two candidates. The selection backlog dominated later cycles.

- [x] **L42 Sol | Diagnose a selection write lock during a read-only probe**

  Reproduced the lock and verified recovery on a disposable database.
  Documented bounded reads and snapshot isolation in docs/PILOT.md.

- [x] **L21 Sol | Diagnose inconsistent exclusion in the stream baseline**

  Reproduced topic-only overrides and invalid tags in the synthetic route case. Added explicit exception validation for locally routable exclusions. Verified both variants with local inference and offline tests.

- [x] **L41 Terra | Validate ten-item criteria batches on unseen data**

  Tested three rule scopes with two blocked inputs. Three requests replaced fourteen on the held-out screen. No additional false ignores. The isolated benchmark remains separate from production.

- [x] **L45 Sol | Apply configuration changes prospectively**

  Settled decisions survive profile and criteria changes. Confirmed delivery is final across edits, late copies, restarts, manual sends and route changes. A separate correction can still cite the original. Covered these boundaries with offline tests.

- [x] **L46 Terra | Preserve Telegram albums as one article with attachments**

  Schema 15 groups by source and Telegram group ID. Captions form one publication, with ordered references for preview and server-side copying. Text and media confirmations are independent. Verified replay, late captions, edits, exact copies, restrictions, grouping, rejection, retry and partial confirmation offline. Migration preserved all publications on a pilot copy.

- [x] **L59 Terra | Rehearse and undo Telegram test exports**

  Added bounded sample delivery and undo through the export bot. Offline tests
  cover replay, partial album confirmation, interrupted sends and deletion
  retries. In the private pilot channel, a real article arrived with a clickable
  source link. Telegram rejected the real album copy. A controlled two-photo
  album arrived grouped, without its original caption, directly after its article.
  Verified that undo cleared the journal, the same article could be sent
  again, and the bot's temporary messages were absent after cleanup.
  The check used Telegram message data.

- [x] **L60 Terra | Deliver Telegram media through the reader account**

  Bot API copy and forwarding both failed on two public-channel albums
  whose messages were available to the reader. Added opt-in MTProto
  publication for an album or a standalone photo or document, respecting
  source protection and expiry. Schema 20 records which transport to use
  for test undo. Offline tests cover undo and partial confirmations. The
  private pilot verified a four-video album, one standalone video and a
  text article with its original code block. The preceding Bot API export
  was deleted and the new MTProto sample was left available to inspect.

- [x] **L62 Sol | Keep MTProto media and the digest caption together**

  Publish the announcement and attribution as the caption of the first
  item in an album or of the sole attachment. Keep the text fallback for
  definite attachment rejections and the existing uncertain-send policy.
  Verified that the pilot gallery and single video carry their captions
  beneath the media, and that the code block in the third article exactly
  matches the one embedded in the original text message.

- [x] **L63 Sol | Limit Telegram export to one attachment per article**

  Added opt-in `export.telegram.single_media`. Regular and test exports
  retain the first copyable attachment in source order and keep the original
  links. The pilot uses MTProto so the retained media carries the caption.

- [x] **L64 Sol | Include original code in regular MTProto exports**

  Added opt-in `export.telegram.include_code`. Regular export and preview
  use the same source extraction and rendering as the test sample and
  apply the existing size and source protection checks.

- [x] **L61 Terra | Configure digest announcements and label Telegram sources**

  Added a first-paragraph default, model-written summaries, and
  model-selected excerpts with a shared character limit. Schema 19
  stores Telegram channel titles for link labels, and draft previews
  refresh after announcement settings or titles change. Replayed the
  original five articles on a pilot copy with the same source URLs
  and selection decisions.

- [x] **L26 Sol | Diagnose failed decisions and avoid repeated invalid work**

  Revision-scoped comparison retries use validated aliases and bounded recovery. Single-topic selection uses a binary response from the first request. Offline failure cases and queue measurements are in docs/PILOT_QUALITY.md. The pilot recorded 66 binary requests without a selection failure after 11:00 UTC. Sampled model disagreement is not a trusted quality label.

- [x] **L43 Terra | Trial bounded batches for missing historical highlights**

  Compared single and bounded requests on 18 full-length authorized contributors in one rule scope. Six calls took 71.57 seconds versus 183.48 for eighteen. No additional ignores or missed late highlights. The body budget used UTF-8 bytes as a conservative token bound. The shadow trial did not change production settings or the cache. See docs/PILOT_QUALITY.md.

- [x] **L47 Terra | Check older rejected versions when a new report is accepted**

  Reproduced both directions with a fake sender. Each previously decided version retains its acceptance and route in review and export. The correction retains source links. Verified separate decisions, jointly selected versions, a route change, restart and repeat export. Schema 16 migration on a pilot copy preserved the exact set of 486 eligible versions and routes.

- [x] **L50 Terra | Preserve links on substantive expansions**

  A model repeat that adds a quantity can become an update only with a unique matching notice across the retrieval window, the same single numbered place and direct support from the shown first version. Verified ambiguity and mismatched places offline. Both dense samples retained all five expansions and their three links with a simulated repeat answer.

- [x] **L51 Terra | Make the short-post excerpt threshold configurable**

  Added an explicit character limit, legacy compatibility and preview invalidation.
  Verified boundary lengths, link handling and configuration validation offline.
  Applied 256 characters to the pilot without changing selection.

- [x] **L52 Terra | Compare local models for digest excerpts**

  Added a synthetic bilingual benchmark and an opt-in validated sentence
  selector. Compared two Qwen2.5 sizes, Qwen3 4B and a local prefix.
  Recorded timing, fallback, memory residency and phrase retention in
  [pilot quality](docs/PILOT_QUALITY.md#l51-and-l52-excerpt-checks-on-12-december).

- [x] **L53 Terra | Validate indexed excerpts on unseen longer posts**

  Compared prefix, copying and sentence selection on ten new bilingual
  examples. Fixed abbreviation splits and added four regression cases.
  The final selector retained eight key phrases, including both corrections
  and both denials. Enabled the pilot option after verifying the selection
  profile was unchanged. See [results](docs/PILOT_QUALITY.md#l53-longer-bilingual-excerpt-check).

- [x] **L54 Terra | Preserve context in short sentence selections**

  Changed the indexed prompt to request one key sentence and added
  bounded local context for references. Recovered both previously oversized
  selections, the product in case 4 and the recording type in case 8.
  Checked 34 synthetic posts and added regression tests for scope, length,
  denials and corrections. See [measurements](docs/PILOT_QUALITY.md#l54-sentence-context).

- [x] **L44 Terra | Check the relaxed pilot profile after reselection**

  Checked 60 cycles, throughput, queue drain and selection invalidations.
  The owner confirmed two false rejections, three relevant accepted controls
  and one historical advertisement. No prior decisions were changed.
  See [review](docs/PILOT_QUALITY.md#l44-current-profile-review-on-12-december).

- [x] **L20 Terra | Compare the complete pipeline against the baseline**

  Completed the owner-selected practical scope of two applied-criteria
  runs on the resident model. Verified outputs, correction evidence,
  link sets, stage costs, queues and offline delivery. Included criteria
  in replay call totals and recorded excerpt options. See
  [measurements](docs/PILOT_QUALITY.md#l20-practical-comparison-on-12-december).

- [x] **L57 Terra | Retain uncertain Telegram folder items at any length**

  Added an opt-in folder policy and schema 17 media flag. Enabled the
  policy in the pilot. Verified explicit null, true, false, malformed
  replies, local exclusions, new edits, archived records and prospective
  changes. Checked [migration and topic results](docs/PILOT_QUALITY.md#l57-folder-uncertainty).

- [x] **L55 Terra | Recognize marked ads before model comparison**

  Added an opt-in ERID check scoped to effective advertising ignores.
  Verified protection for corrections, open weights, source overrides
  and observation. Both historical controls were rejected in an isolated
  replay with no model requests. Existing eligibility was unchanged.
  See [pilot check](docs/PILOT_QUALITY.md#l55-marked-advertising).

- [x] **L66 Terra | Collect Telegram owner reactions for delivered news**

  Schema 21 links confirmed Telegram messages to individual story versions.
  MTProto export and the standalone sync record additions, changes and removals
  from the reader session. Retain observations across restarts and test cleanup.
  Offline checks cover migration, album attribution, incomplete reads, grouped
  messages and retry isolation. The pilot confirmed a reaction on a test article.

- [x] **L68 Terra | Diagnose and correct unrelated source links in Telegram news**

  Restrict story lookup and exact historical matches to the first report.
  Confirm proposed matches to multi-version stories against that report
  and limit rendered sources to the selected version and earlier versions.
  The opt-in suite uses the private owner-labeled originals, frozen
  memberships and recorded story histories.

  The 15 scored historical exports retained all five correct secondary
  links and all primary links while removing 100 unrelated links from later
  versions. The replay of seven recorded history prefixes rejected all seven
  unrelated publications. The focused real replay retained every correct link
  and kept the competing-model and wrong-month reports separate. Unreal
  Engine 5.9 and Astra 6.3 each stayed at version one with every source.
  Replay confirmed that shown versions stayed archived after re-ingestion.
  See [pilot quality and reproducible checks](docs/PILOT_QUALITY.md#l68-telegram-source-link-review).
