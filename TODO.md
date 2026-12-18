# Implementation backlog

Read [CODEBASE.md](docs/CODEBASE.md) and [AGENTS.md](AGENTS.md) before starting a task. Each checkbox covers one reviewable change. Work through stages 1-5 in order. Sol tasks have a bounded implementation target. Terra tasks involve integration, failure semantics or evaluation. Use offline fixtures for routine checks. Reserve live credentials and hardware measurements for the owner's pilot.

Stages 1 through 4 are complete. See [DONE.md](DONE.md).

## Simplification

The December audit found the accepted scope (deduplicate, filter, classify,
route) buried under disabled experiments, narrow heuristics, parallel
transports and instrumentation. Each item below is one commit on
`codex/simplify`. Backward compatibility of the database and configuration
is not required.

## 5. Personal pilot

- [ ] **5.4 Sol | Exercise outages and retention — BLOCKED**

  During the pilot, interrupt one source and the model endpoint separately. Observe continued ingestion, recovery of pending items and the status reported to the operator. Exercise retention against an aged temporary dataset and verify that cleanup preserves pending work and delivery keys still needed for replay. Check logs for session data, tokens and message bodies.

  **Unblock when** the full intended source set has been active and its publications have gone through the normal processing pipeline for seven consecutive days. Use that week to measure ingestion volume, processing throughput, backlog and database growth before choosing a retention policy and running the aged-data rehearsal.

  The [outage rehearsal](docs/PILOT.md#outage-rehearsal) verified feed retry, model recovery and initial log hygiene.

## Listener reliability and logs

- [ ] **L128 Terra | Keep the listener running when one channel's write fails**

  On 16 December the Telegram listener stopped completely. In `watch_channel`,
  `record_fetch_success` (`sources/telegram.py`) committed through
  `write_transaction` and raised `sqlite3.OperationalError: database is
  locked`. The error was not caught, so the `TaskGroup` in `_watch`
  (`app.py`) cancelled every channel. The connection in `storage.py` sets no
  explicit `timeout`, so Python's default 5 seconds applies. Replays of L73
  and the five-minute cycle shared the database at that time; the cause is
  inferred from the log timing and needs a reproduction.

  Planned change, pending owner approval: set an explicit busy timeout for
  the listener connection, and handle write failures per channel. Log the
  channel by title and ID, then retry it on a later pass. Add a test with a
  second connection holding the write lock, using a temporary database and
  no network or live services.

  **Unblock when** the owner approves the approach.

- [ ] **L129 Terra | Give every log line a timestamp and one common format**

  Lines in the listener log (`.local/logs/local.gleanerd.telegram.log`), the
  cycle, export and replay logs carry no timestamp, so a restart or failure
  cannot be placed in time. Use one line format for all of them: an ISO 8601
  timestamp with time zone, then level, stage, and channel or source (title
  and ID, as AGENTS.md requires), then the message. Agree the exact set and
  order of fields with the owner before implementing. Keep session data,
  tokens and message text out of every line, and check the `launchd`
  stdout and stderr paths too.

  **Unblock when** the owner agrees the field set and order.

## Later, when requested

- [ ] **L2 Terra | Add a Reddit or Threads source adapter — DEFERRED**

  Select one platform at a time and verify the permitted access method, available history and rate limits for the intended use. Keep authentication, pagination and cursor handling inside the adapter. Map results to the existing publication contract. Replay a platform fixture twice and verify a single stored publication with its original link, using the existing processing and export paths.

  Resume once permitted platform access is available and the owner selects a source for verification.

- [ ] **L3 Terra | Expose reads for discovery and newspaper generation — WAITING FOR A CONSUMER**

  When the first independent consumer exists, agree on the minimum data it needs from stories, source links, profile and feedback. Expose that subset through a documented read interface using stable IDs and an incremental cursor where needed. Verify that a consumer can resume after interruption and cannot read credentials or change ingestion state. The independent consumer owns search, newspaper formatting and Kindle delivery.

  The intended morning newspaper is a separate consumer. It selects the most interesting stories collected by the crawler, lays out a Kindle edition and emails it to the device. Its ranking, schedule and delivery state are independent of the Telegram stream.

## Filtered Telegram news stream

The primary output is a continuing stream of distinct, relevant news entries with original links, each routed to its configured topic channel. Keep every eligible entry. For example, a labeled batch of 100 publications might yield 60 entries across three channels. The labels determine the count.

- [ ] **L65 Terra | Verify numeric unread badges from a separate publishing identity**

  Telegram exposes manual unread marks separately from the numeric counter.
  The pilot's current account sees its own MTProto posts as outgoing and
  showed an unread count of zero. A test undo cannot rewind the server's
  read position. Verify publication and repeat publication from a distinct,
  owner-approved publishing identity while the reader leaves the channel closed.

### Processing order and priorities

The [five pilot batches](docs/PILOT_QUALITY.md#five-pilot-batches-and-a-shortlist-experiment) spent 90.5% of wall time on comparison and 9.0% on semantic selection. The immediate goal is fewer expensive decisions and less text per decision. Faster SQLite scans alone could save little at this scale. The [L15 replay](docs/PILOT_QUALITY.md#applied-criteria) still made all 12 comparisons. L27 now also handles a reused footer as the sole link to unrelated events. Moving the same model call earlier would add work on many articles.

**Next, check L20 correction links and monitor folder selection.** L33 retained two candidates. L40 recovered buried corrections in labeled retrieval. Validate actual comparisons separately. Use the L21 sponsored transport control to distinguish semantic exceptions from highlights.

Proposed decision order for each bounded batch:

1. Save the latest revision under the existing cursor contract. Separate unusable input, collapse exact copies and attach verified forwards. Preserve every source and its effective rules.
2. Retrieve plausible events cheaply. Attach a proven paraphrase without generating a new version. Keep edits, potential corrections and uncertain pairs available for comparison. Similarity alone cannot prove a repeat.
3. Evaluate applicable criteria per source, including for copies that may raise priority. Reconcile results for the group before suppressing anything. An unrelated standalone ignore may stop here. A possible change to a retained story stays protected.
4. Compare only unresolved plausible pairs with the heavy model. An unmatched survivor can start a story directly. Select a topic once per eligible story version, then produce an excerpt only for a version due for delivery.

### Remove avoidable work before generation

- [ ] **L48 Terra | Validate batch criteria disagreements before enabling batching**

  [Mixed-scope results](docs/PILOT_QUALITY.md#l48-criteria-disagreements-and-cycle-costs) are available via `scripts/evaluate-batches.py --cycle`. On 22 synthetic inputs, batching saved 15.72 seconds with one fallback and the same eleven preview entries. On 18 private contributors it saved just 1.94 seconds and missed two apparent promotions. Keep production single-item. L43 retained only totals. The new paired replay has four disagreements, with one ambiguous business services item. Complete independent full-text labeling on a fresh authorized sample before reconsidering deployment. Retain the paired outcomes with local revision references in future trials.

  Independently label the changed answers from L43 with authorized inputs. Check both false ignores and missed highlights. Repeat with mixed rule scopes kept separate and measure total cycle cost including retries. Keep production on single-item decisions until quality and throughput justify the switch.

### Apply source criteria and select survivors

[L12–L15](DONE.md) already provide the [named registry and bindings](config.example.toml), local evaluation, observation and opt-in application. For example, `priority_open_weight_models = "The publication announces a language model with publicly available weights."` belongs in `[criteria]`. Bind it with `highlight` on a folder, use `ignore` for unwanted criteria, and use `disable` or an explicit action on a source to override inheritance. Keep processing permissions independent. Measure active bindings separately from the original pilot baseline.

- [ ] **L28 Terra | Benchmark a local criteria classifier in observation mode**

  The isolated benchmark and Qwen comparison are recorded in docs/PILOT_QUALITY.md. All eight complete inputs still needed fallback. Defer persistent cache and model residency experiments unless a better classifier passes this screen.

  Use the [Jev question format](https://docs.typesafe.ai/introduction/quickstart) as a design reference for independent answers. Compare existing local prompts with a small multilingual entailment model such as [MiniLMv2 L6](https://huggingface.co/MoritzLaurer/multilingual-MiniLMv2-L6-mnli-xnli). Test declarative claims separately from arbitrary instructions. Consider [pplx-decider Flash GGUF](https://huggingface.co/perplexity-ai/pplx-decider-flash-gguf-v1.2) only after confirming protocol v3 support and memory headroom alongside the main model. Get agreement before adding dependencies. Keep private inputs local and use only approved inference paths.

  Batch only applicable questions. Cache by revision, effective rules and evaluator version. Measure cold load, warm throughput, memory, model swaps and total cycle cost including fallback. Calibrate per-language decisions on separate examples. Report misses, false ignores, false highlights and abstentions per criterion on held-out RU/EN items, including negative statements and truncated text. Uncertain results stay eligible. Adopt only with a net gain and no lost labeled eligible entry.

- [ ] **L127 Terra | Name the matched criterion in labeling questions about ignore**

  The L117 questionnaire labels the topic or `ignore`, not which criterion
  justified an ignore, so its labels cannot train a per-criterion classifier
  (L112). For a question or assistant decision whose shown or alternative
  answer is `ignore`, show the criteria that matched and store the owner's
  answer per criterion: the label confirms the shown criteria unless the
  owner replies with another criterion number. Decide the reply format with
  the owner before implementing.

- [ ] **L112 Terra | Research a fine-tuned RuModernBERT criteria classifier — WAITING FOR LABELS**

  Stable criteria such as `commercial_promotion` and `routine_front` may be
  decided more accurately and much faster by a small supervised classifier
  than by the chat model. [RuModernBERT-base](https://huggingface.co/deepvk/RuModernBERT-base)
  has 150M parameters (about 600 MB of weights), was pretrained on Russian
  and English text and reads up to 8,192 tokens. Unlike the zero-shot screen
  in L28, it is fine-tuned on the owner's labels.

  Collect several hundred labeled posts per criterion from the owner's marks
  in the trash and topic channels and from the criteria comparisons on pilot
  copies. Fine-tune locally on a held-out split. Compare with the configured
  chat model on the same held-out posts: misses, false ignores, latency and
  memory alongside the main model. Get agreement before adding training or
  inference dependencies. Keep private inputs and labels out of git. Adopt
  only with a net gain and no lost labeled eligible entry.

- [ ] **L29 Terra | Recover missed cross-language candidates selectively**

  Added bounded append and rerank probes. The five stored translations include only one empty list. A broader ambiguous sample, revision cache and authorized vector replay remain open.

  If L16 confirms missed translations, reuse the [encoder comparison](docs/PILOT_QUALITY.md#encoder-comparison-on-m1) and the nebula case. Test local embeddings on ambiguous or empty lexical lists with cached authorized history vectors keyed by revision and model. Compare adding candidates with reranking a bounded union. Keep the edit target and strong lexical evidence.

  Report recovered events, unrelated additions, displaced correct candidates, extra heavy calls and memory. Verify a translated repeat keeps both original links and a translated correction remains a separate contribution in its own language. Never merge on cosine similarity alone.

### Follow-up checks

- [ ] **L73 Terra | Resolve remaining L68 grouping errors**

  S7 removed the collection-versus-episode guard and the lower-rank
  confirmation described below: neither activated on pilot data. Recheck
  the KasperskyOS episodes against plain model comparison before adding a
  new guard.

  The full copied-database replay retained four owner-labeled unrelated links
  and lost one of five positive links. In an isolated replay, the configured
  Qwen 4B model called three distinct KasperskyOS episodes repeats of a series
  roundup; an explicit series example added to the prompt did not change those
  results. A different installed model returned invalid responses. A rebuilt
  approximate pre-decision state put the correct Nano Banana candidate first;
  the model linked it alone but rejected it when a second candidate was added.
  The existing first-report audit also matched each separate series episode
  to the roundup, so adding that same audit is not a sufficient fix.
  A more explicit comparison prompt separated only one of the three episodes.
  An isolated type classifier recognized the roundup and three episodes, but
  a paired classification mislabeled the Nano Banana release as an episode;
  these small probes do not justify adding a production guard.
  The small replay does not reconstruct every original batch or model call.

  An explicit collection-versus-episode guard now prevents the three observed
  roundup matches in the focused replay. Confirming a lower-ranked repeat on
  its own also separated the two courses in an approximate restored context.
  The lost Nano Banana new-fact link still requires a separately tested solution.
  EmbeddingGemma, multilingual MiniLM NLI, and a multilingual cross-encoder
  were screened on owner labels and independent controls. None safely resolves
  the remaining errors as a threshold-only decision; the reranker rejected
  real Astra source pairs at a threshold that looked good on the smaller set.

  A constrained single-candidate probe attached the missed Nano Banana source
  in an approximate restored context, but labeled its owner-marked new fact as
  a repeat. A separate new-fact prompt also marked two owner-labeled repeats as
  new facts. Do not deploy this recovery until it preserves substantive facts
  and media without routinely creating spurious story versions. The existing
  rebuilt copy predates both completed fixes and remains unsuitable for cutover.
  In a subsequent private review, the owner identified an unrelated item from
  the same channel and two distinct episodes still grouped as copies. The
  owner also reaffirmed that a Nano Banana retelling adds a new fact. Keep
  these cases separate from chronological origin claims.

  Use the opt-in grouping trace to investigate the missing new-fact and media
  contribution without inflating versions. Compare fixes without losing the
  five positive links; rerun the full copied-database replay, owner-labeled
  suite and independent controls before using a rebuilt database. Keep
  automatic imports paused until acceptance succeeds.

  The same-event audit now checks every candidate match, not only later
  versions. The full replay cut owner-labeled unrelated links from five to
  three, split most absurd merges of the private review and kept both release
  controls. It lost one positive link and split a few same-event pairs (see
  PILOT_QUALITY.md). Its 35 multi-source stories await owner review in the
  test channel. Still open: KasperskyOS episodes and pair 1195/1197. The Nano
  Banana new fact moved to L83.

  In the owner review of those 35 stories, 8 of 9 rejected stories join
  posts of one channel: a series, several angles of one theme or a roundup.
  KasperskyOS and 1195/1197 are the same pattern. A same-channel ban would
  split 12 accepted stories (course reposts, the SDK 2.0 announcement), and a
  lexical threshold or a same-channel prompt hint did not separate them. The
  audit answer depends on the order of the two reports.

  The audit now requires the same event in both report orders. In the full
  replay it split six of the nine rejected stories (pair 1195/1197 passes)
  but formed one new same-channel pair, and three of 26 accepted stories lost
  a source (Nano Banana 922, an Alice roundup, course reposts). Owner-labeled
  positive links fell from four to one, all in the Nano Banana case. Its 32
  multi-source stories await owner review in the test channel.

  Literal reposts, forwards and a same-channel split now decide without the
  model (see "Literal repeats, forwards and same-channel series" and "Full
  pilot copy with deterministic repeats" in docs/PILOT_QUALITY.md). On L68
  all nine rejected stories are split and time fell from 76 to 44 min; six
  of 26 accepted stories lost a source. On the full pilot copy every pair the
  rules decide is joined or kept apart. Open: four hesitations the owner
  marked as repeats, and a roundup post joined with one of its items.

  Status (2026-12-17, branch `fix/l73-grouping`): the same-event audit asks
  one report order when the first report is not shorter than the incoming
  one, else both (see [L73 audit](docs/PILOT_QUALITY.md#l73-same-event-audit-in-one-report-order)).
  It joins the Altman and SQLite retellings and keeps the Astra release whole;
  not merged. Still open: the Python course reposts of 6 and 8 hours, the
  Kaspersky/Gostev commentary, and the Habr hourly digest joined with one of
  its items (a prompt sentence did not help).

- [ ] **L83 Terra | Keep a new-fact retelling as a version of its story**

  The same-event audit now makes the Nano Banana parallax post (920) its own
  story instead of a hidden repeat of the release (338), so follow-up pair
  338/920 fails as a separate story. The owner labels it a new fact: it should
  join the release story and add a material version with its own facts and
  media, without creating spurious versions for plain retellings. Earlier
  probes in L73 (single-candidate recovery, a new-fact prompt) failed this
  balance; start from the opt-in grouping trace.

- [ ] **L56 Terra | Keep corrections attached to the right event**

  Reproduce the [L20 mismatch](docs/PILOT_QUALITY.md#hundred-reports-with-history)
  with synthetic corrections for different districts. Check whether
  conflicting event identifiers can disqualify an incorrect match without
  losing legitimate corrections. Verify both histories and all source links.

- [ ] **L58 Terra | Investigate missed longer reports in the IT folder**

  The L57 prompt retained the longer L44 item in a local probe. Check
  fresh rejections and a sample of retained uncertain posts on independent
  labels. Include unrelated reports the model may retain too readily.
  Compare against prior topic decisions without overwriting them. Preserve explicit advertising
  exclusions and avoid reopening prior decisions.

- [ ] **L67 Terra | Use Telegram reaction history to evaluate selection rules**

  Review observed reactions by rule, topic and source after collecting a pilot
  sample. Count each story once per analysis and keep test posts separate.
  Compare reaction data with explicit feedback before proposing rule changes.

  Status (2026-12-16): the tool is done, `scripts/evaluate-reactions.py`
  (branch `codex/l67-reaction-report`), with an offline test. Remaining: the
  review itself once the pilot has a sample; the pilot had one reaction (a 👎
  on an `ignore commercial_promotion` trash post, fixed by L49).
