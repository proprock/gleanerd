# Implementation backlog

Read [CODEBASE.md](docs/CODEBASE.md) and [AGENTS.md](AGENTS.md) before starting a task. Each checkbox covers one reviewable change. Follow the dependencies and gates of the assigned item. Sol tasks have a bounded implementation target. Terra tasks involve integration, failure semantics or evaluation. Use offline fixtures for routine checks. Reserve live credentials and hardware measurements for the owner's pilot.

Stages 1 through 4 are complete. See [DONE.md](DONE.md).

## Audit 20261218

[Audit and evidence at 87185e4](report-20261218.md). These are proposed tasks,
not installed features.
Start with A01–A03. A13 can run independently to restore the baseline. Then
protect content and feedback (A04–A12), check evidence (A14–A16) and measure
before optimizing (A17–A19). A20–A23 can wait. Do not start a gated task until
its named decision or data is available. Related L tasks below remain open.

**Execution contract for each item:** paths below are under `src/gleanerd/`
unless rooted at `scripts/`, `tests/` or the repository. Add the failing
synthetic example first for a bug, then make the smallest change that passes.
`Check: foo bar` means run the listed test files, for example:

```sh
uv run --offline --locked pytest -q tests/test_foo.py tests/test_bar.py
```

For code changes also run `uv run --offline --locked` followed separately by
`ruff check`, `ruff format --check`, `ty check` and `pytest -q`. A13 records
existing failures. Do not weaken checks. For docs, verify local links, named commands against source and
`git diff --check`. Update the contract and task status in the same commit.
Use temp SQLite, injected openers and fake senders. No production config edits,
live sends, new dependencies or private replays as part of routine acceptance.

### P0 — Privacy

- [ ] **A01 Terra | Enforce source permission on examples and labeling** ([evidence](report-20261218.md#a01))

  `storage.py:refresh_reaction_examples,topic_example_vectors`, `preferences.py`
  and `scripts/label-candidates.py`. Resolve each reaction example through its
  exact update and publication. Use effective `source_processing` and the local
  client's permission check before using cached vectors or embedding raw text.
  Apply the same guard before `_alternative` directly ranks a historical item.
  Missing provenance on a reaction is not permission. Keep explicitly authorized
  imports distinct. Do not delete the underlying reactions or change news routing.

  **Accept:** capture every fake embedding/chat request for enabled, disabled,
  removed and permission-revoked sources, with cold and warm caches. Neither text
  nor vector from a denied reaction influences ranking; an allowed control still
  contributes. Check: preferences label_candidates model.

- [ ] **A02 Terra | Keep feed query values out of IDs and diagnostics** ([evidence](report-20261218.md#a02))

  `config.py:rss_source_id,_rss_lists`, `sources/rss.py:refresh_feed`, `app.py`.
  Never tokenize query data into source names, tags or channel labels. Keep the
  exact private fetch address and distinguish same-path feeds with a stable
  non-reversible suffix, not list order. Sanitize nested reader errors without
  relying solely on exact URL replacement. Keep query-free names stable where
  possible. Document changed IDs, collision handling and the existing DB reset
  policy; no live rewrite. Ask before changing cross-folder route precedence.

  **Accept:** two query variants, reversed lists, duplicate URL, invalid port,
  userinfo and a nested relative URL error. Capture stderr, status, saved error,
  tags and rendered header: no sentinel, even lowercased. Preserve original
  article links. Update the old `?cat=3` expectation. Check: rss_lists rss
  source_health telegram_export diagnostics.

- [ ] **A03 Sol | Remove server bodies from error messages** ([evidence](report-20261218.md#a03))

  `model.py:_post,_complete,observe_model`, `diagnostics.py:without_query`.
  Report only safe status, model, route, stage, IDs where available and what
  happens next. Do not propagate a raw HTTP body via chained errors, notes or
  fallback output. Keep timeout vs retry vs invalid-response accounting. Handle
  `urlsplit(...).port` failures inside the URL guard.

  **Accept:** fake HTTP 400 and 500 containing unique token, article and reply
  markers never expose them via exception formatting or stderr; retain status
  and stage. Test malformed port, normal redaction and nested causes. Check: model diagnostics processing_metrics.

### P1 — Correctness

- [ ] **A04 Sol | Preserve material numeric qualifiers in literal matching** ([evidence](report-20261218.md#a04))

  `processing/repeats.py:literal_repeat`. Leave whitespace equality and the
  opening-word rule alone. Require compatible signs, percentages and currency
  adjacent to amounts before taking the relaxed historical shortcut. Do not
  force a merge, rejection or correction when that proof fails. Keep link,
  emoji and case variants that do not alter facts. Do not change Telegram's
  forward precedence. Track semantic hashtag and template cases for L73
  separately instead of adding a broad keyword filter.

  **Accept:** both directions, RU/EN, long and short inputs, `+5%/-5%`, Unicode
  minus, `$5/€5`, `5%/5`, changed digits, added negation and closing-link-only
  repost. Through `process_batch` verify a proposed correction can survive as
  its own version with links. Check: repeats literal_repeats pipeline digest.

- [ ] **A05 Terra | Fill the comparison shortlist from eligible roots** ([evidence](report-20261218.md#a05))

  `processing/candidates.py:find_candidates`, `processing/pipeline.py` and
  `processing/comparison.py`. Extract one ranked sequence before final slicing;
  keep the bounded retrieval API for callers. Apply same-channel exclusions and
  permissions, pin a permitted prior edit once, then cap actual model inputs at
  `min(candidate_limit, MAX_CANDIDATES)`. Never send an empty comparison.
  Preserve adaptive scoring, zero lookback, forward and literal shortcuts.
  Do not let an excluded candidate authorize a deterministic merge.

  **Accept:** reproduce the two limit-one cases in the report with a recording
  fake. Beta must be offered, not necessarily joined. Cover both rankers, all
  excluded, forbidden incoming, prior edit, configured limits 1, 5 and 20.
  Assert exact outgoing IDs and no denied text. Check: candidates comparison
  literal_repeats pipeline grouping_diagnostics. Follow with A16 before replay.

- [ ] **A06 Sol | Make tied candidate order repeatable across rebuilds** ([evidence](report-20261218.md#a06))

  After A05, replace UUID tie breaks in both ranking paths with the first
  report's stable source/native identity. Keep direct references, notice and
  evidence priority and prior-edit pinning unchanged. Document the order.

  **Accept:** seed two fresh databases with identical histories and reversed
  synthetic story IDs; compare the ordered source/native pairs at the limit
  boundary, not the UUID strings. Retain tests for non-tied and adaptive
  ordering. Check: candidates pipeline evaluate_l68 (offline cases only).

- [ ] **A07 Sol | Share only equivalent criteria inputs** ([evidence](report-20261218.md#a07))

  `processing/criteria.py:evaluate_criteria`, `processing/pipeline.py` and
  `signatures.py`. Create one `Signatures` per bounded batch, pass it through
  `_observe_criteria` and share freshly evaluated decisions on `(rules_key,
  stripped_text)` only after permission and raw length checks. A stored result
  lacks its old stripped input: reuse for that revision only. Keep the guarded
  write and re-read after concurrent edits; avoid a new persistent cache.

  **Accept:** reproduce the A/B footer example in both orders, with a prewarmed
  DB decision and different bindings. Distinct effective texts get separate
  decisions, identical fresh requests still share once. Verify one recent-lines
  query per participating source in a batch. Check: criteria pipeline preferences.

- [ ] **A08 Terra | Apply ignore once before the uncertain route** ([evidence](report-20261218.md#a08))

  `preferences.py:select_stories,_keeps_uncertain,_choose_topic`. After the
  group's explicit ignore and marker gates, a model null should use the existing
  `keep_uncertain` policy and configured uncertain topic, not another veto by
  one member. Remove redundant rules-key lookups. Preserve keyword-only behavior,
  timeout deferral, no-enabled-topic rejection and the first-source folder rule.
  Do not reopen old selections. Ask separately whether an ordinary late copy
  should rescue an unsent ignore; leave it unchanged pending that decision.

  **Accept:** identical policy on two sources, mixed ignored/unbound copies in
  both orders, 3,001-character input, missing criterion result, all ignored,
  highlight, keep off and no uncertain topic. Assert final stored outcome and
  trash inclusion, not just eligibility before selection. Check: preferences
  pipeline decisions trash. Coordinate long-post cases with L58.

- [ ] **A09 Terra | Attribute thumbs-up examples to the delivered topic** ([evidence](report-20261218.md#a09))

  After A01, `storage.py:refresh_reaction_examples` and `reactions.py`. Resolve
  the confirmed delivery topic using destination, message and `(story_id,
  number)`; do not invert a many-to-one topic map or use a mutable latest topic.
  Match the active route. Leave ambiguous, trash and test targets out. Use
  realistic delivery rows in the fixtures; keep explicit imports untouched.

  **Accept:** two topics sharing one channel work in either configuration order.
  A later version routed elsewhere cannot move an old example. Test removed
  reaction, retained observation after deletion, albums, multiple stories and
  a disabled source. Check: preferences reactions delivery read_button.

- [ ] **A10 Sol | Keep questionnaire options in the story's routing folder** ([evidence](report-20261218.md#a10))

  After A01, align `scripts/label-candidates.py` and `export/labeling.py:_version`
  with `preferences.py:select_stories`. Reuse first-report folder resolution.
  Use the update's actual source for criteria, signature removal, links and
  permission. Do not change previously issued questionnaire snapshots.

  **Accept:** version one from folder A, correction from B with different topic
  and criterion keys. Offered alternatives and numbered replies use A; evidence
  and applicable criteria use B. Denied text never reaches a fake model. Check: labeling label_candidates preferences.

- [ ] **A11 Terra | Isolate embedding failures from independent selection** ([evidence](report-20261218.md#a11))

  After A01/A09, `preferences.py:select_stories,_TopicRanker`, `model.py:embed`.
  Load examples lazily for folders needing ranking. Do not require embeddings
  for empty work, ignored stories, fixed routes, keyword fallback or a single
  candidate. Validate finite numeric vectors and consistent dimensions including
  cached vectors; use response indices when supplied and reject mixed, duplicate
  or missing indices. Turn invalid results into a bounded model failure for
  affected work, not an uncaught `ValueError` or silent reroute.

  **Accept:** no example request for an empty queue. In a mixed batch a failing
  embedding does not block a fixed story; retry succeeds after recovery.
  Fake shuffled, boolean, NaN and mismatched vectors. Retain correct cached
  rankings and avoid repeated failed loads per batch. Check: model preferences
  processing_metrics.

- [ ] **A12 Terra | Bound read marks to the exported evidence — OWNER DECISION** ([evidence](report-20261218.md#a12))

  First agree whether a repeat arriving after export counts (see L98 and
  `test_a_repeat_behind_a_sent_story_counts_as_its_original`). Later material
  versions must not advance an old export. In `storage.py:read_mark_targets`
  and `export/delivery.py:stage_edition`, implement only the agreed design:
  version-bound contributors if late repeats count, otherwise snapshot source
  maxima at reservation and read only confirmed parts. Include album members
  and trash. If a table is necessary change the base schema and version; do
  not touch a pilot database. Keep read-before-delete and monotonic marks.

  **Accept:** e1 includes post 10, unsent correction 30 is added; e1 still
  targets 10. Only e2 can advance to 30. Check the chosen repeat policy,
  retries, multiple destinations, albums, trash, older presses and deletion.
  Check: read_button delivery albums storage.

### P2 — Reliability, evaluation and speed

- [ ] **A13 Sol | Restore the default offline checks** ([evidence](report-20261218.md#a13))

  Format only `tests/test_criteria.py` and `tests/test_telegram_export.py` with
  locked Ruff. In `tests/test_telegram.py:151`, use a typed Telethon fixture or
  a narrowly scoped, explained boundary for the dynamically supplied method.
  Do not disable an entire diagnostic or change the runtime adapter.

  **Accept:** all four code gates above pass, with the original forward-title
  assertion and private L68 opt-in behavior intact. Check: telegram criteria
  telegram_export.

- [ ] **A14 Terra | Handle transient SQLite contention on live Telegram events** ([evidence](report-20261218.md#a14))

  `sources/telegram.py:register_updates,watch_channel`. Share busy/locked error
  classification with L128. Retry the same publication after an asynchronous
  pause on transient contention only. Keep the listener responsive between
  attempts, preserve source edit timestamps and cancellation, and report a
  terminal failure with safe stage, source, error and next action. Do not retry
  arbitrary integrity errors or replay an entire channel on every edit.

  **Accept:** fake a busy write then success for a new post and an edit older
  than the cursor; verify sibling progress, a newer edit winning during the
  wait, cancellation, no duplicate handler and no message body in logs. Use
  fake sleep. Check: telegram source_health storage.

- [ ] **A15 Terra | Make replay context and permission gaps explicit** ([evidence](report-20261218.md#a15))

  `scripts/replay-database.py`, `scripts/evaluate-l68.py:_replay`, `docs/EVALUATE.md`.
  Preflight source coverage after folder resolution, before any request. Count
  missing/forbidden sources and unassessed rows without widening permissions.
  For comparable interval scores, replay available preceding history in order,
  exclude warmup from scored counts and timings, and label incomplete coverage.
  Warn about extra work before private execution. Retain the frozen L68 score
  and report cache hits separately. Do not use a random sample for grouping.

  **Accept:** synthetic first report just before `since`, repeat in range,
  correction at exclusive `until`. Membership in range matches a full replay;
  the prefix is not scored. A missing source cannot improve a passing score.
  Test with an injected fake only. Check: evaluate_l68 model_cache plus the
  new slice regression. No private database is needed for this task.

- [ ] **A16 Sol | Count actual submissions, not possible candidates** ([evidence](report-20261218.md#a16))

  After A05, `processing/pipeline.py:_report_retrieval,_compare`,
  `processing/comparison.py`, `scripts/evaluate-repeat-rules.py`. Derive the
  extended trace from the same ranking. Emit submitted IDs and L121 ages only
  for the authorized, capped comparison request, not the fast match or a
  forbidden incoming post. Preserve joined ages and distinguish a failed call
  from no call. In the static screen count missing memberships as unassessed,
  not `None == None`; label pair counts as checks, not precision. Do not add a
  persistent event stream.

  **Accept:** compare fake request IDs, trace IDs and stored ages at limits 1
  and 20, including a timeout, no-call match, forbidden source and retry. Two
  pending posts cannot score as joined. Check: candidate_ages grouping_diagnostics
  comparison pipeline plus a new script fixture.

- [ ] **A17 Sol | Count exact copies in the batch actually processed** ([evidence](report-20261218.md#a17))

  `app.py:run_cycle`, `processing/pipeline.py:process_batch,ProcessingResult`.
  Return the existing pending-minus-group count from the post-album-flush pass.
  Eliminate the preliminary batch scan in the normal processing path. Keep
  `CycleResult.exact_repeats` for no-client and injected processor callers and
  preserve log meaning. Do not change the batch size or read a second time
  solely to count repeats.

  **Accept:** a spy observes one pending read and grouping pass in a normal
  cycle. Verify a ready album, copies, blanks, deferred items, empty and
  no-model cycles. Check: app albums pipeline processing_metrics.

- [ ] **A18 Terra | Reuse the root query on an exact-history miss** ([evidence](report-20261218.md#a18))

  After A05/A06/A16, reproduce the report benchmark first. In
  `processing/pipeline.py`, `processing/candidates.py` and `storage.py`, reuse
  one per-publication root result for literal lookup and ranking. Keep fast
  forward handling and early literal hits cheap; release SQLite cursors before
  model calls. No stale batch cache: a root created by item N must be visible
  to N+1. Retain first-excerpt handling for edits and evidence for conflicting
  notice IDs. Avoid schema work and index changes here.

  **Accept:** SQL trace shows one root query per ordinary miss; identical ranked
  IDs, links and contributions on synthetic fixtures, including an edited root
  and a same-batch new story. Record medians for 100/500/1,500 roots and a
  memory comparison. Drop the change if the net cost worsens. Check: storage
  candidates literal_repeats pipeline grouping_diagnostics.

- [ ] **A19 Terra | Evaluate routing on held-out events — WAITING FOR LABELS** ([evidence](report-20261218.md#a19))

  After A08–A11 and owner approval for a local sample, extend the existing
  selection study, not production routing. Include agreements, disagreements,
  minority topics, weak embedding winners, long texts (L58) and RU/EN controls.
  Keep each event and all its copies in one split. Exclude evaluation examples
  from the ranking cache. Compare the current L93 formula and top three with
  one change at a time: wider chat choice with explicit uncertain, or a
  calibrated margin. Keep the ignore request independent. No training here.

  **Accept:** document sampling and missing labels, per-topic confusion,
  recall@3, chat accuracy conditional on inclusion, false ignores, uncertain
  rate, calls and uncached time. Include counts and paired disagreements, not
  just percentages. Keep private artifacts local. Without a clear held-out
  gain and owner approval, record a no-change conclusion in `docs/SELECTION.md`.

### P3 — Simplification and contracts

- [ ] **A20 Sol | Remove unused selection plumbing** ([evidence](report-20261218.md#a20))

  Search all tracked callers. Remove unreferenced `storage.is_retry` and the
  ignored `profile_key` parameter of `stories_for_selection`. Update
  `preferences.py` and `scripts/evaluate-pilot.py:_preview_with_backlog`;
  keep `selection_profile_key` for actual writes and historical seeding. Use
  one row-to-`StoryUpdate` mapper for `_story_updates` and the lazy selected
  iterator if the fields and defaults match. No schema change, new public
  abstraction or change to profile invalidation policy.

  **Accept:** no stale calls; unchanged decisions, profile keys, backlog and
  ordered preview after settings changes. Check: storage preferences decisions
  evaluate_pilot digest.

- [ ] **A21 Sol | Retire obsolete one-off migrations — CHECK RECOVERY NEEDS** ([evidence](report-20261218.md#a21))

  Confirm no active recovery depends on the three `scripts/migrate-*.py`
  files targeting 40, 41 and 42. Record the last revision containing them for
  historical reference; remove the scripts, not the current schema/version
  check. Check documentation links, leaving DONE historical. Do not run these
  scripts, migrate a user database or introduce a generic migration library.

  **Accept:** fresh temporary database matches the base version; mismatched
  version still fails with clear recreation instructions. Check: storage.

- [ ] **A22 Sol | Make operator docs describe the same release** ([evidence](report-20261218.md#a22))

  Reconcile `README.md`, `config.example.toml`, `docs/CODEBASE.md`,
  `docs/PILOT.md` and `docs/EVALUATE.md` against the checked-out code. Use the
  report checklist: managed vs explicit channels, labeling prerequisites,
  service bot rights, listener schedule reload, fixed-route prerequisites,
  v1 same-event audit and edit fallback, effective half keyword boost,
  1,200/3,000 limits, reaction examples and trace options. Repair the split
  evaluation table. Mark old upgrades and benchmarks as historical. Keep
  `SELECTION.md` a decision record, not another setup guide.

  **Accept:** check the documented defaults against `load_config` on the
  synthetic example. Trace both channel paths and schedule ownership in source,
  validate local links and diff, and run `check: config preferences`. No pilot
  commands, schema changes or default changes.

- [ ] **A23 Sol | Shorten contributor rules — OWNER APPROVAL REQUIRED** ([evidence](report-20261218.md#a23))

  Review the proposed wording in the report with the owner. Change `AGENTS.md`
  only for approved rows. Distinguish an assigned offline task from a product
  decision, live operation or destructive action. Keep the reader/bot identity
  boundary, source permissions, privacy, test-channel exception, preservation of
  previous samples, evidence and recovery safeguards. Link changing operational
  details rather than copying them. Do not apply proposed rules retroactively.

  **Accept:** walk through an offline audit, a ready bug fix, a multi-task
  assignment, a dirty live checkout, an unavailable remote, a private replay,
  a requested test append and a database reset. For each, the owner can tell
  whether the agent may proceed, must ask or must stop. Verify local links and
  diff only; do not perform these operations.

## 5. Personal pilot

- [ ] **5.4 Sol | Exercise outages and retention — BLOCKED**

  During the pilot, interrupt one source and the model endpoint separately. Observe continued ingestion, recovery of pending items and the status reported to the operator. Exercise retention against an aged temporary dataset and verify that cleanup preserves pending work and delivery keys still needed for replay. Check logs for session data, tokens and message bodies.

  **Unblock when** the full intended source set has been active and its publications have gone through the normal processing pipeline for seven consecutive days. Use that week to measure ingestion volume, processing throughput, backlog and database growth before choosing a retention policy and running the aged-data rehearsal.

  The [outage rehearsal](docs/PILOT.md#outage-rehearsal) verified feed retry, model recovery and initial log hygiene.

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

**Historical context, not a deployment prescription.** L33 retained two candidates in its pilot. L40 recovered buried corrections in labeled retrieval. L56 checks the comparison itself. Use the audit queue above for current dependencies.

Earlier proposal for reducing work (not the current contract; see [CODEBASE](docs/CODEBASE.md) and L116 before moving any ignore or announcement):

1. Save the latest revision under the existing cursor contract. Separate unusable input, collapse exact copies and attach verified forwards. Preserve every source and its effective rules.
2. Retrieve plausible events cheaply. Attach a proven paraphrase without generating a new version. Keep edits, potential corrections and uncertain pairs available for comparison. Similarity alone cannot prove a repeat.
3. Evaluate applicable criteria per source, including for copies that may raise priority. Reconcile results for the group before suppressing anything. An unrelated standalone ignore may stop here. A possible change to a retained story stays protected.
4. Compare only unresolved plausible pairs with the heavy model. An unmatched survivor can start a story directly. Select a topic once per eligible story version, then produce an excerpt only for a version due for delivery.

### Experiments gated on new evidence

- [ ] **L48 Terra | Validate batch criteria disagreements before enabling batching**

  [Mixed-scope results](docs/PILOT_QUALITY.md#l48-criteria-disagreements-and-cycle-costs) are available via `scripts/evaluate-batches.py --cycle`. On 22 synthetic inputs, batching saved 15.72 seconds with one fallback and the same eleven preview entries. On 18 private contributors it saved just 1.94 seconds and missed two apparent promotions. Keep production single-item. L43 retained only totals. The new paired replay has four disagreements, with one ambiguous business services item. Complete independent full-text labeling on a fresh authorized sample before reconsidering deployment. Retain the paired outcomes with local revision references in future trials.

  Independently label the changed answers from L43 with authorized inputs. Check both false ignores and missed highlights. Repeat with mixed rule scopes kept separate and measure total cycle cost including retries. Keep production on single-item decisions until quality and throughput justify the switch.

### Apply source criteria and select survivors

[L12–L15](DONE.md) already provide the [named registry and bindings](config.example.toml), local evaluation, observation and opt-in application. For example, `priority_open_weight_models = "The publication announces a language model with publicly available weights."` belongs in `[criteria]`. Bind it with `highlight` on a folder, use `ignore` for unwanted criteria, and use `disable` or an explicit action on a source to override inheritance. Keep processing permissions independent. Measure active bindings separately from the original pilot baseline.

- [ ] **L28 Terra | Benchmark a local criteria classifier in observation mode — WAITING FOR A BETTER CANDIDATE**

  The isolated benchmark and Qwen comparison are recorded in docs/PILOT_QUALITY.md. All eight complete inputs still needed fallback. Defer persistent cache and model residency experiments unless a better classifier passes this screen.

  Use the [Jev question format](https://docs.typesafe.ai/introduction/quickstart) as a design reference for independent answers. Compare existing local prompts with a small multilingual entailment model such as [MiniLMv2 L6](https://huggingface.co/MoritzLaurer/multilingual-MiniLMv2-L6-mnli-xnli). Test declarative claims separately from arbitrary instructions. Consider [pplx-decider Flash GGUF](https://huggingface.co/perplexity-ai/pplx-decider-flash-gguf-v1.2) only after confirming protocol v3 support and memory headroom alongside the main model. Get agreement before adding dependencies. Keep private inputs local and use only approved inference paths.

  Batch only applicable questions. Cache by revision, effective rules and evaluator version. Measure cold load, warm throughput, memory, model swaps and total cycle cost including fallback. Calibrate per-language decisions on separate examples. Report misses, false ignores, false highlights and abstentions per criterion on held-out RU/EN items, including negative statements and truncated text. Uncertain results stay eligible. Adopt only with a net gain and no lost labeled eligible entry.

- [ ] **L139 Terra | Keep hidden Telegram link addresses for candidate retrieval**

  Evidence 2026-12-20: «Эксплойт» posted «Новая революция в пиратстве на
  айфонах…» (publication 31161) with the repository link behind the words
  «Забираем полезное — здесь». The reader stores `message.message` only, so
  the address (`github.com/khanhduytran0/3uFPSync`) was never saved, and the
  same news from another channel, which names the same repository, was not
  shortlisted as a repeat. Save the target of each text-link entity
  (`MessageEntityTextUrl`) with the publication (schema 46, column `links`, a
  JSON list; `scripts/migrate-45-46.py`), add it to the link signals of
  candidate retrieval and show it nowhere else: the text, comparison keys and
  published excerpts stay unchanged. A same-text re-read fills the column
  without a new revision. Albums keep no hidden links. Check:
  `tests/test_telegram_sources.py`, `tests/test_storage.py`,
  `tests/test_candidates.py` and a migration test on synthetic data.

- [ ] **L138 Sol | Retry channel setup after a Telegram flood wait**

  On 2026-12-20 applying the 🥱 reaction to 29 existing channels stopped at
  `FloodWaitError` after about ten `SetChatAvailableReactionsRequest` calls,
  with waits of 6 s and then about 10 minutes. The listener logged "Output
  channels were not set up" and only the next restart continued, so the owner
  restarted it six times. Make `ensure_topic_channels` wait out a short flood
  wait (up to a bounded limit, for example 60 s) and continue; for a longer
  one, log the wait time, keep the finished channels in
  `telegram-channels.json` and retry the rest after it, without a restart and
  without blocking reading. Check: `tests/test_topic_channels.py` with a fake
  client that raises `FloodWaitError` once, then succeeds, and one that
  demands a long wait.

- [ ] **L137 Terra | Tune `routine_front` with the owner's 🥱 marks — WAITING FOR LABELS**

  L136 collects the marks. Once about 30–50 Front stories carry 🥱 and the
  trash channel has 👎 on false `routine_front` rejections, run
  `scripts/evaluate-reactions.py` on a database copy. The 4B model matched
  about 20% of Front posts on 2026-12-20 and a rewording changed nothing, so
  try examples in the criterion prompt or L112 only if the marks show a net
  gain without losing labeled eligible entries.

- [ ] **L112 Terra | Research a fine-tuned RuModernBERT criteria classifier — WAITING FOR LABELS**

  Stable criteria such as `commercial_promotion` and `routine_front` may be
  decided more accurately and much faster by a small supervised classifier
  than by the chat model. [RuModernBERT-base](https://huggingface.co/deepvk/RuModernBERT-base)
  has 150M parameters (about 600 MB of weights), was pretrained on Russian
  and English text and reads up to 8,192 tokens. Unlike the zero-shot screen
  in L28, it is fine-tuned on the owner's labels.

  Collect several hundred labeled posts per criterion from the owner's marks
  in the trash and topic channels and from the criteria comparisons on pilot
  copies, including the per-criterion questionnaire labels from L127.
  Fine-tune locally on the training split only. Keep whole events apart
  across training, validation and held-out evaluation. Compare with the configured
  chat model on the same held-out posts: misses, false ignores, latency and
  memory alongside the main model. Get agreement before adding training or
  inference dependencies. Keep private inputs and labels out of git. Adopt
  only with a net gain and no lost labeled eligible entry.

- [ ] **L29 Terra | Recover missed cross-language candidates selectively**

  Added bounded append and rerank probes. The five stored translations include only one empty list. A broader ambiguous sample, revision cache and authorized vector replay remain open.

  After A05 and A15, reuse the [encoder comparison](docs/PILOT_QUALITY.md#encoder-comparison-on-m1) and the nebula case. Test local embeddings on ambiguous or empty lexical lists with cached authorized history vectors keyed by revision and model. Compare adding candidates with reranking a bounded union. Keep the edit target and strong lexical evidence.

  Report recovered events, unrelated additions, displaced correct candidates, extra heavy calls and memory. Verify a translated repeat keeps both original links and a translated correction remains a separate contribution in its own language. Never merge on cosine similarity alone. Include both RU-to-EN and EN-to-RU, negations, similarly named events and a correction with changed numbers. Preserve both original excerpts and links.

### Follow-up checks

- [ ] **L73 Terra | Resolve remaining L68 grouping errors**

  **Baseline at `87185e4` (2026-12-18):** includes the conditional one- or
  two-order audit from `fix/l73-grouping`, not a statement about deployment.
  [Earlier probes](docs/PILOT_QUALITY.md#l73-grouping-comparison-probes) and
  [latest scores](docs/PILOT_QUALITY.md#l73-same-event-audit-in-one-report-order)
  supersede the intermediate branch notes. The Python course reposts of 6 and
  8 hours, Kaspersky/Gostev commentary and a digest joined to one of its items
  remain open. The new-fact case is L83. Keep prior pilot cutover restrictions:
  no rebuilt database for service use or restart of paused automatic imports
  without owner acceptance.

  After A04–A06, A15 and A16, replay the authorized controls with grouping
  diagnostics. Classify each error as missing root, excluded candidate,
  comparison decision, same-event veto or rendered attribution. Reproduce
  same-channel series, roundup/item, different-opening retellings and a
  same-channel correction independently. Include identical bodies with different
  forward origins in one batch and separate batches; swap report order and put
  conflicting facts beyond the 1,200-character prefix. Do not change the final
  forward rule or add a new threshold on the strength of a single example.

  **Accept:** compare one change at a time against the same baseline. Report
  positive links out of five (last conditional run: four), unrelated joins
  (zero), release controls (both), follow-ups (three of four), missing cases,
  calls and new versions separately. Preserve prior positives and both controls,
  target all five positives without unrelated joins. Keep partial results open.
  Before cutover run the full authorized database copy, owner-labeled suite and
  independent controls; keep all private cases and artifacts out of Git.

- [ ] **L83 Terra | Keep a new-fact retelling as a version of its story**

  The same-event audit now makes the Nano Banana parallax post (920) its own
  story instead of a hidden repeat of the release (338), so follow-up pair
  338/920 fails as a separate story. The owner labels it a new fact: it should
  join the release story and add a material version with its own facts and
  media, without creating spurious versions for plain retellings. Earlier
  probes in L73 (single-candidate recovery, a new-fact prompt) failed this
  balance; start from the opt-in grouping trace. Separate event identity from
  novelty: require one story, an additional material version, its new fact in
  the excerpt, its eligible media and the original source links in preview.
  A hidden repeat or a new standalone story both fail. Include plain paraphrase
  and translated-repeat controls that must not create another version. Score
  missing evidence as unassessed, never success.

- [ ] **L56 Terra | Keep corrections attached to the right event**

  Reproduce the [L20 mismatch](docs/PILOT_QUALITY.md#hundred-reports-with-history)
  with synthetic corrections for different districts. Check whether
  conflicting event identifiers can disqualify an incorrect match without
  losing legitimate corrections. Verify both histories and all source links.
  The intended history was already first. In `tests/test_pipeline.py`, cover
  both candidate orders, similar districts with separate events and a real
  correction of the identifier itself. Check rendered links and contribution,
  not just rank. Run `tests/test_candidates.py` and `tests/test_digest.py` too.
  Do not veto every changed identifier or widen K as a substitute for evidence.

- [ ] **L58 Terra | Investigate missed longer reports in the IT folder**

  The L57 prompt retained the longer L44 item in a local probe. Coordinate
  with A08/A19. Separate missing criteria above 3,000 characters
  from evidence lost after the 1,200-character selection prefix. Check
  fresh rejections and a sample of retained uncertain posts on independent
  labels. Include unrelated reports the model may retain too readily.
  Compare against prior topic decisions without overwriting them. Preserve explicit advertising
  exclusions and avoid reopening prior decisions.

- [ ] **L67 Terra | Use Telegram reaction history to evaluate selection rules**

  Review observed reactions by rule, topic and source after collecting a pilot
  sample. Count each story once per analysis and keep test posts separate.
  Compare reaction data with explicit feedback before proposing rule changes.

  `scripts/evaluate-reactions.py` and its offline test are present. After A09
  review an authorized sample. Separate questionnaire judgments, explicit
  reactions and unmarked trash deletion agreements. Do not count the latter
  as explicit per-criterion training labels. L49 covered the first observed
  false rejection.
