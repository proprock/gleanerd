# Pilot grouping and filtering evaluation

The initial [synthetic corpus](../tests/fixtures/pilot_quality.json) consisted
of 18 publications across nine events, including seven repeats, five
cross-language pairs, two corrections and two advertisements. The titles, links and article
bodies are fictitious. Phase 1 establishes what the reader would already have
seen. Phase 2 introduces both corrections and the pricing exception. The
later notice-grouping cases occupy phases 3 through 5.

The default pilot replay now covers 39 publications. Use `--sample baseline`
to reproduce the 30-item stream workload. The dense workloads and the
standalone encoder comparison keep their original inputs.

### Release retellings from the pilot

The [release fixture](../tests/fixtures/pilot_releases.json) reconstructs
two clusters observed on 11 December. These Russian texts are paraphrased
test inputs. Their claims are labels for replay, not verified product
information. The source IDs and links are synthetic. Each original label
marks the earliest observed report, without claiming publisher priority.

| Event | Input structure | Expected preview |
| --- | --- | --- |
| Unreal Engine 5.9 | Three distinct reports without forwarding metadata. The middle report omits the version. | One technology entry, version 1, three links |
| Astra 6.3 | Four reports with `6.3 Astra`, a bulletin with `Astra 6.3` and an exact forward of that bulletin | One technology entry, version 1, six links |

Each cluster has a separate preview checkpoint after the old stream.
The release names match the technology topic and inclusion list in the
evaluation profile only. The replay labels preserve the earlier L9
interpretation of added examples as retellings of the same announcement.
All seven repeat queries retrieved the correct event at rank one with
two slots, both in isolation and after the original 30 publications.
The first 30 retrieval results matched the baseline exactly.

A separate read-only replay on 12 December used the nine original texts
from authorized pilot sources, substituted fixture links and the same
two-slot limit. The configured local model and temporary database produced
two technology previews with three and six matching links. All seven
repeat labels matched. There were seven comparisons, zero semantic topic
calls, two excerpt calls and zero deferred inputs. The offline integration
test uses the paraphrased fixture and a fake model. It checks grouping,
versions, routing and attribution independently of model variability.

Run just the releases offline for retrieval or with the loopback model
for grouping and previews:

```sh
.venv/bin/python scripts/evaluate-pilot.py --mode retrieval --sample releases --config config.example.toml --output .local/release-retrieval.json
.venv/bin/python scripts/evaluate-pilot.py --mode pipeline --sample releases --output .local/release-preview.json
```

Replay the combined corpus against the configured loopback model:

```sh
./.venv/bin/python scripts/evaluate-pilot.py --output .local/pilot-quality-results.json
```

Each replay uses a fresh temporary SQLite database, with the same corpus,
interest rules, checkpoints, and digest builder. The baseline uses only
whitespace-normalized exact copies for grouping. The pipeline uses normal
candidate retrieval and model comparison. Previewed versions are marked shown
in the temporary database so the second phase can compare against their facts.
The script polls no publisher and sends no Telegram messages.

## Observed results

Run on a 16 GiB Mac mini M1 with `qwen3:4b-instruct-2507-q4_K_M`, a
168-hour comparison window and five shortlist slots. This is one run of
each mode. The table counts proposed digest entries.

| Metric | Exact-copy baseline | Pipeline |
| --- | ---: | ---: |
| Previewed entries | 15 | 10 |
| Important corrections missing from preview | 0 | 1 |
| Stories that merged distinct labeled events | 0 | 1 |
| Separately previewed repeats | 6 | 2 |
| Entries with text unsupported by the attributed publication | 0 | 0 |
| Excluded advertisements previewed | 0 | 0 |
| Publications left pending | 0 | 2 |
| Elapsed time | 62.07 s | 71.89 s |

Unsupported text was checked against the attributed source after collapsing
whitespace and removing a trailing shortening marker. This checks extract
grounding on the corpus. It does not assess general factual accuracy.

## Examples and impact

- The pipeline correctly attached the Russian river-monitoring and coastline
  reports to their corresponding English coverage. It also kept the
  separately announced wind project distinct from river monitoring, despite
  the common actor. The exact-copy baseline previewed the translated reports
  separately.
- The Russian observation about the nebula had no lexical shortlist match
  and appeared as a separate entry in both modes. The English software
  paraphrase qualified for comparison and was incorrectly shown as a material
  update. These were the pipeline's two redundant entries.
- The software translation and numerical correction both had a matching
  shortlist candidate and remained pending. The correction was absent from
  that edition. The river correction appeared in its original Russian as an
  update to its existing story. The baseline showed both corrections as new
  stories.
- The pricing exception made the Lumenvale price report visible. The
  pipeline attached it as an update to Lumenvale's unrelated engineering lab
  story. This combined two independent events in the same story. The Russian
  price repeat then attached to that combined story.
- The English Lumenvale advertisement and the Russian Rillford advertisement
  appeared in neither preview. Inspection of the stored selections showed
  neither had a saved reason in either mode, so their absence does not prove
  the model applied the exclusion. Both examples remain useful checks for
  diagnosing unresolved filter decisions.

The recorded failures are tracked for follow-up in [TODO.md](../TODO.md).

## M1 throughput and memory

A separate replay on the same Mac mini processed 17 of 18 publications in
77.43 seconds, including selection and excerpt generation. That extrapolates
to about 790 publications per hour from this short run. One publication stayed
pending and was eight minutes old on the simulated clock, which advances one
minute per publication. This replay previewed 12 entries, illustrating
run-to-run variation in the model's decisions.

The model was already warm. Ollama reported `qwen3:4b-instruct-2507-q4_K_M`
using 3.3 GB of GPU memory with an 8,192-token context and one parallel
request. With a one-second sampling interval and 75 samples, peak resident
memory was 34.4 MiB for the Python replay and 822 MiB for Ollama and its child
processes combined. Process RSS excludes some Metal allocations on Apple
Silicon. The RSS and GPU figures are separate measurements and cannot be added
to estimate total peak memory.

## Cross-language candidate retrieval

The retrieval evaluator replays the same corpus with earlier stories assigned
their labeled event IDs. It compares normal lexical retrieval with a shortlist
that keeps lexical candidates and adds up to two encoder candidates with cosine
similarity of at least 0.55. The configured shortlist limit still applies.
It counts correct story hits and unrelated candidates across the five labeled
cross-language pairs. Earlier events use known labels so the measure isolates
retrieval from earlier grouping mistakes. The JSON report also records encoder
batch time, disk size and the resident size reported by Ollama.

```sh
./.venv/bin/python scripts/evaluate-retrieval.py --output .local/pilot-retrieval-results.json
```

Pass `--port` to use a separate loopback Ollama instance. The comparison used
`embeddinggemma:300m` on the official macOS release of Ollama 0.40.21. The
Homebrew build of the same version could not load the model because it lacked
the required llama.cpp compatibility patch.
[Ollama issue](https://github.com/ollama/ollama/issues/20129)

| Metric | Lexical | Lexical with EmbeddingGemma |
| --- | ---: | ---: |
| Correct stories in five cross-language shortlists | 4 | 5 |
| Unrelated candidates in those shortlists | 0 | 3 |

The encoder recovered the Russian nebula observation at 0.8709 cosine
similarity. It also suggested a river story for a coastline report and added
an advertisement and an engineering lab story for a pricing report.

The first batch of 18 articles took 8.67 seconds, including 7.90 seconds to
load the model. The encoder occupied 622 MB on disk and Ollama reported
686 MB of GPU memory while it was loaded. The chat model stayed resident
during the batch. These timings describe one cold encoder run and exclude
story comparison and excerpt generation.

Keep lexical-only retrieval in the pilot. One additional hit on five pairs
does not justify the unrelated candidates and a second model in routine use.
The planned encoder comparison is tracked in [TODO.md](../TODO.md).

### Encoder comparison on M1

A dedicated Ollama 0.40.21 instance used a temporary model store with a
2,048-token context and one parallel request. Both encoders used the same
shortlist limit of five, at most two semantic additions and a cosine cutoff of
0.55. EmbeddingGemma used its sentence-similarity prefix. Qwen3 Embedding Q8
encoded both sides as plain text for symmetric comparison.

```sh
./.venv/bin/python scripts/evaluate-retrieval.py --config config.example.toml --port 11435 --encoder embeddinggemma:300m --output embeddinggemma.json
./.venv/bin/python scripts/evaluate-retrieval.py --config config.example.toml --port 11435 --encoder qwen3-embedding:0.6b-q8_0 --prefix '' --output qwen3-embedding.json
```

| Metric | Lexical | EmbeddingGemma | Qwen3 Embedding Q8 |
| --- | ---: | ---: | ---: |
| Correct stories in five cross-language shortlists | 4/5 | 5/5 | 5/5 |
| Correct candidates among all returned candidates | 4/4 | 5/8 | 5/5 |
| First embedding request for 18 publications | — | 1.158 s | 1.950 s |
| Next embedding request with model resident | — | 0.370 s | 0.832 s |
| Model files reported by Ollama | — | 622 MB | 639 MB |
| GPU memory reported while model loaded | — | 686 MB | 878 MB |
| Peak summed server and runner process RSS | — | 754 MiB | 913 MiB |

The lexical replay including temporary SQLite setup took 17 ms. Embedding
request times exclude the SQLite replay. The first request had no resident
encoder, but the OS file cache was not cleared. Peak RSS was sampled every
100 ms across both requests per encoder. Process RSS and Ollama's GPU memory
are separate views of memory on the M1.

Both encoders retrieved the previously missed nebula story. Qwen3 added only
that candidate in this run. Its warm request was about twice as long, and
Ollama reported 192 MB more GPU memory while it was loaded. Keep lexical
retrieval in the running pilot pending a broader labeled sample. The isolated
model store was removed after the run.

[Qwen3 Embedding model tags](https://ollama.com/library/qwen3-embedding/tags)

## Follow-up replay for grouping and exclusions

The same 18 publications were replayed on the M1 with the same model,
comparison window, shortlist size and interest profile. Each replay used an
isolated Ollama instance and a fresh application database. The first run
captured model decisions against the original implementation. Four otherwise
well-formed decisions contained transcription errors in 32-character story IDs.
The model also treated the English software paraphrase as a material update
and associated the pricing notice with the engineering lab because the two
shared an actor and location. Both advertisements were sent for semantic
selection and their replies used publication terms as secondary topic keys.
The application rejected those replies, leaving neither advertisement with
a saved reason.

The comparison now gives the model short candidate labels, checks the cited
publication IDs, and maps each validated label back to its stable story ID.
The prompt distinguishes a paraphrase from a new fact. For a publication with
a formal reference, the shortlist requires a shared link, identifier, name and
date, or enough shared words beyond the names. This separates the pricing
notice from the lab while preserving strong matches to earlier coverage that
omits the reference. An explicit exclusion supplies a saved fallback reason
when the model cannot establish an applicable exception. Valid semantic
exceptions and exact phrase exceptions can still qualify.

| Metric | Stage 5.2 pipeline | Diagnostic replay | L5 replay |
| --- | ---: | ---: | ---: |
| Previewed entries | 10 | 10 | 10 |
| Important corrections missing from preview | 1 | 1 | 0 |
| Stories that merged distinct labeled events | 1 | 1 | 0 |
| Separately previewed repeats | 2 | 2 | 1 |
| Advertisements with a saved reason for exclusion | 0/2 | 0/2 | 2/2 |
| Entries with text unsupported by the attributed publication | 0 | 0 | 0 |
| Publications left pending | 2 | 4 | 0 |

The price report and lab appeared as separate stories, and the Russian price
report attached to the price story. The software paraphrase did not generate
a version and both material corrections appeared in the preview. The
Russian nebula translation still showed separately. It had no matching
lexical candidate. These are fixture results with a nondeterministic local
model. The running pilot continues on its existing checkout while the
week-long workload observation is pending.

## Comparison context compaction

L7 measured about 42 minutes 48 seconds across 65 comparisons in a
48-minute pilot cycle. Lexical retrieval took about 9 seconds. L8 therefore
started with comparison requests. The same candidate's identical bounded text
for one publication now appears once, with the current excerpt taking
precedence. Different wording from a prior revision and evidence from a
different publication remain available. Comparison requests still use the
same shortlist and model decision validation.

On the M1, the baseline (`20bda28`) and the compact comparison each replayed
the same 18 labeled synthetic publications once in a fresh temporary database.
Both runs used the warm local `qwen3:4b-instruct-2507-q4_K_M`, a 168-hour
comparison window, five shortlist slots, and a 60-second timeout. The
scheduled cycle was paused for the replay.

| Metric | Baseline | Compact comparison |
| --- | ---: | ---: |
| End-to-end replay time | 61.07 s | 55.08 s |
| Publications per hour, extrapolated from the replay | 1,061 | 1,176 |
| Model requests across all stages | 19 | 19 |
| Comparison requests | 7 | 7 |
| Comparison prompt tokens reported by Ollama | 3,569 | 3,428 |
| Total comparison request time | 20.89 s | 20.03 s |
| Median comparison request time | 2.85 s | 2.69 s |
| Peak Python RSS | 35.3 MiB | 35.7 MiB |
| Peak sampled Ollama and child-process RSS | 3,982 MiB | 4,036 MiB |
| Publications deferred at the end of replay | 0 | 0 |

Both replays produced the same story groups and the same ten article/topic
pairs in the digest. Neither missed a material correction, merged unrelated
events, emitted an unsupported excerpt, or included an excluded
advertisement. One cross-language repeat remained separate in each run.
The Russian river correction appeared in both, as an update in the baseline
and as a correction with compaction. Offline regression tests cover
preservation of the distinct excerpts and associated publication IDs and
source links.

Comparison prompt tokens fell by 4%. The comparison stage accounted for
0.86 seconds of the 5.99-second difference in total runtime. Timing
differences in selection and excerpt generation occurred with the same
inputs and code at those stages. The two replays give no reliable estimate
of production throughput or memory savings. Server RSS was sampled once
per second and is separate from accelerator memory usage.

## Pilot notice grouping

On the M1, the baseline (`05b522f`) and the notice-grouping change replayed
the same 25 labeled publications in the same order, against the same local
model and comparison settings. Each run started with an empty SQLite
database. The seven added cases cover two retellings of a release, two
similar announcements, a later withdrawal and a numerical correction.

| Outcome | Baseline | Notice grouping |
| --- | ---: | ---: |
| Previewed entries | 14 | 15 |
| Stories combining distinct labeled events | 1 | 0 |
| Separately previewed repeats | 2 | 1 |
| Important corrections missing from preview | 0 | 0 |
| Expected original announcements missing from preview | 2 | 0 |
| Publications left pending | 0 | 0 |

In the baseline, generic shared language shortlisted the orbit recorder
story for the navigation release. The comparison merged them and also
claimed the withdrawal corrected the earlier announcement. With the change,
the navigation release and its two retellings produced one initial entry
with three links. The other releases appeared separately. The withdrawal
appeared as an update and the changed model count appeared as a correction.
The remaining separate repeat is the known cross-language nebula case,
whose correct story was absent from the lexical shortlist.

A separate read-only pilot replay verified three versions of one engine
announcement with no confirmed upstream metadata, yielding one preview
entry with all three observed links. Six publications about Astra 6.3
were present in the recovered 20:00–20:30 CET window. Four used the
order `6.3 Astra` and two used `Astra 6.3`. Replaying all six in
publication order yielded one story and one preview entry with all six
source links. The model labeled the three retellings and the later
bulletin as repeats. The last publication was an exact forward of that
bulletin. The replays used temporary databases and sent no messages.

## Stream baseline

Use the same 30-publication fixture and model settings for later comparisons:

```sh
./.venv/bin/python scripts/evaluate-pilot.py --mode pipeline --sample baseline --output .local/stream-baseline.json
```

The replay starts with an empty SQLite database, processes items in fixture
order, and records the model, comparison window, shortlist limit and timeout.
It emits labeled expectations, observed links and routes, and counts of
selection candidates from earlier replay phases. Use pipeline mode in a
fresh process to compare peak Python RSS. The commands do no live ingestion
or delivery.

On the M1, the final baseline took 91.85 seconds. It processed all 30
publications and left zero pending. The 12 comparison, 3 selection and 18
excerpt calls produced 18 entries across technology, science and transport.
No story from an earlier phase was considered for selection at a later
checkpoint. Peak Python RSS was 35.4 MiB. The server and its descendants
peaked at 1,127 MiB RSS, sampled once per second across 89 samples. That
server RSS figure is separate from accelerator memory usage.

The transport example had one entry for the original and its plain forward,
and a separate correction. The future ignore match was visible at baseline.
The expected future highlight match was excluded in the final baseline, but
the earlier comparable run emitted it. L21 tracks the difference. Compare
early-filtering effects against the fixed labels and observed baseline
because ordinary semantic selection can vary between otherwise matched runs.

## Criteria observation

Replay the stream baseline with `--observe-criteria` to record proposed
decisions while running ordinary selection. In the 30-item replay, two
criteria calls took 3.08 seconds combined. One ignore matched, one highlight
matched, and the proposed exclusion agreed with its label. The ignored
case had no comparison candidate, so it would not save a comparison call.
The run took 95.37 seconds and left no publications pending. Ordinary
selection again varied on the highlighted transport case as tracked in
L21. The evaluator's recorded match did not determine preview eligibility.

Offline overlap tests verify that equal text with identical bindings
shares a request, a different binding uses its own request, and a
highlighted copy prevents a proposed group skip without removing any links.

## Applied criteria

Use `--mode pipeline --apply-criteria` on the same fixture to apply Phase 1
decisions. On the M1 the 30-item run took 89.88 seconds and left no pending
publications. The two criteria calls took 2.65 seconds combined. One
standalone ignore was suppressed and one highlight was routed to transport.
The plain forward and the later schedule correction retained their labeled
links. No expected entry was missing and no labeled exclusion reached
preview. The known cross-language repeat still appeared separately.

The replay made 12 comparison calls, unchanged from observation and the
baseline. It made two semantic selection calls and 18 excerpt calls. The
ignored example had no comparison candidate, so the criteria saved no
comparison call on this fixture. These single runs include variation in
model latency and ordinary selection and are not a production speed estimate.
Offline tests use a fake Telegram sender and cover delivery, priority,
source attribution, preserved corrections and reprocessing after rule removal.

## Five pilot batches and a shortlist experiment

On 12 December 2026, five completed `processing_cycle` records were available
in the [local cycle log](PILOT.md#inspect-processing-milestones). Each checked
100 pending publications. Times below are UTC. Candidates are retrieved story
slots before permission checks and prior-story injection. A comparison can
cover several slots. Failures are included in comparison time.

| Start | Cycle min | Candidates | Comparisons | Comparison s | Mean s/call | Changed-text repeats saved | Comparison failures | Invalid selections |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Dec 11 18:47 | 48.0 | 297 | 65 | 2,568 | 39.5 | 22 | 14 | 1 |
| Dec 11 22:30 | 52.4 | 339 | 75 | 2,862 | 38.2 | 19 | 5 | 0 |
| Dec 11 23:23 | 61.3 | 388 | 82 | 3,389 | 41.3 | 41 | 2 | 0 |
| Dec 12 00:24 | 60.7 | 386 | 78 | 3,308 | 42.4 | 32 | 6 | 2 |
| Dec 12 01:25 | 54.1 | 389 | 84 | 2,887 | 34.4 | 33 | 14 | 23 |

Across 16,592 seconds of wall time, comparison used 15,013 seconds
(90.5%, 384 calls, 39.1 seconds per call). Semantic selection used 1,493
seconds (9.0%, 500 calls). Retrieval used 54 seconds and historical exact
matching used 21 seconds. Use leaf times only. No excerpt or criteria stage
appeared. The inspected configuration had no named criteria. Five exact
matches led to three saved links without comparison. The model saved 147
changed-text repeats. Neither the repeats nor the 41 failed comparisons
are guaranteed savings. The last four cycles reported 24 invalid comparison
references. The first cycle lacks that breakdown.

The observed rate was 108.5 publication **attempts** per active hour.
Retries can revisit an item and selection draws from a separate story queue.
The log does not establish net throughput, the running commit, token counts,
or a causal effect of L8. The [L8 replay](#comparison-context-compaction)
averaged under three seconds per comparison on shorter synthetic inputs.
Measure prompt size and model time together before attributing the difference
to context length. As a planning estimate, halving comparison time alone at
this workload would reduce a mean cycle from 55.3 to 30.3 minutes.

### Offline checks on 12 December

Inspected SQLite read-only and ran lexical retrieval in-process at
`924624e`. No model, source polling or delivery was involved. Only aggregate
counts are recorded here.

* Of 1,513 publications, 276 had empty text after SQLite `trim`. Of these,
  26 had a forward reference and 275 had a story link. Every one of the
  43 pending publications had already been attempted. Of 869 stories, 393
  lacked a selection row and 148 had at least three selection attempts.
  These counts overlap. They do not identify which calls failed in a cycle.
* In the 30-item fixture, seed prior stories with event labels in arrival
  order as in [the retrieval evaluator](../scripts/evaluate-retrieval.py).
  Skip two whitespace-normalized exact copies as queries. Of the 28 remaining
  queries, 12 returned one candidate each and 16 returned none. The correct
  story appeared for 12 of 13 follow-ups. Requiring a shared link, identifier
  or name plus date lost the Orbit paraphrase and Marchline correction too.
* For a denser probe, use the latest retrieval time as the clock and a
  168-hour window. Walk processed rows in ascending publication ID, taking
  the last 100 nonempty first revisions whose normalized text had not appeared
  earlier. Run [find_candidates](../src/gleanerd/processing/candidates.py)
  against lower-ID processed rows only, keeping their stored story assignments.
  For 43 queries an earlier row already belonged to the assigned story.
  The assignments are model outputs and can be wrong. This reconstructs
  neither historical processing order nor past revisions.

| Filter on the returned five slots | Nonempty lists / 100 | Slots | Supporting text, characters | Prior assignments found / 43 |
| --- | ---: | ---: | ---: | ---: |
| Current | 94 | 458 | 1,093,436 | 41 |
| First two | 94 | 186 | 438,937 | 37 |
| Event anchor or at least five shared words | 85 | 388 | 971,945 | 39 |
| Event anchor or score within four points of best | 94 | 400 | 952,055 | 41 |

An event anchor here means `MatchEvidence.has_event_anchor`. Count up to
3,000 characters per supporting publication, excluding incoming text, current
excerpts, history and instructions. These are proxies for input volume.
Ninety lists were full. The last variant cut supporting text by 12.9% in
this sample while leaving the number of nonempty lists unchanged. Its cutoff
was explored on this sample and needs independent labels. Even assuming a
perfect first decision on the stored assignments, trying two candidates and
resending the full list on a miss would take 148 requests and 455 slots
instead of 94 and 458. Test ranking and selective escalation before adding
round trips. See [the processing backlog](../TODO.md#filtered-telegram-news-stream).

## Dense replay

Use all 39 cases by default, select the original 30 with `--sample baseline`, or select either 100-publication
workload. Run from the repository root with a temporary output path.

```sh
.venv/bin/python scripts/evaluate-pilot.py --mode retrieval --config config.example.toml --dense tuning --output .local/tuning.json
.venv/bin/python scripts/evaluate-pilot.py --mode retrieval --config config.example.toml --dense held-out --output .local/held-out.json
```

Retrieval mode uses labeled prior events in temporary SQLite without model
access. It reports ranks before exact-copy bypass. Both dense splits seed 14
distractors over the preceding week. They use distinct events with shared
templates, so they test reproducible load and decision boundaries. They
cannot establish field precision. On each split the initial retrieval
returned 426 slots with 74 full lists. All 40 follow-ups were found, four
at ranks three through five. On the original 30 cases, 14 of 15 were found,
including two exact copies. The nebula translation was missed.

Use `--mode pipeline --dense held-out` with the configured local model to
measure accumulated decisions. The grouping diagnostics
distinguish missing candidates from bad comparisons and preserve preview
versions and links. The report separates historical distractor joins from
the workload, includes L22 stage details and supports observation and
application of synthetic criteria. Offline tests exercise a deliberately
fallible fake endpoint. These tests do not measure M1 inference latency.

## Adaptive shortlists

Compared fixed limits with `processing.adaptive_candidates = true` and
the default limit of five. Run retrieval mode for ranks and pipeline mode
for the actual work. The controlled comparison below used a fake endpoint
with selection disabled. It returned the labeled contribution when the
right event was offered, otherwise unrelated. Count the user JSON characters
sent to that endpoint, excluding the fixed system message. Synthetic history
is seeded beforehand. The endpoint never contacted an inference server.

| Held-out strategy | RU hits / 20 | EN hits / 20 | Corrections missed | Unrelated slots | Empty lists | Comparison calls | Input characters |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Fixed 1 | 16 | 18 | 5 | 64 | 2 | 97 | 69,843 |
| Fixed 2 | 17 | 19 | 3 | 153 | 2 | 97 | 110,067 |
| Fixed 5 | 20 | 20 | 0 | 386 | 2 | 97 | 203,539 |
| Adaptive | 20 | 20 | 0 | 263 | 2 | 97 | 161,881 |

At ranks 1–5, fixed five found 34/2/2/1/1 and adaptive found 32/2/2/2/2.
Tuning returned the same rank counts and 192,963 versus 157,564 characters.
On the original 30 cases both returned the same 14 hits (eight EN and six
RU), with the known nebula miss and 12 comparison calls.

The first rarity-weighted approach lost two existing assignments in the
100-query local probe. Keeping lexical order for unanchored lists restored
both. The final variant retained the same 41 assignments as the baseline
and reduced supporting characters by 12.9%. On the held-out synthetic set,
comparison input fell 20.5%. Neither result measures inference time.

### Comparison budget on 12 December

The last 100 unique first revisions reconstructed against prior IDs (current
story snapshots, no private text sent) yielded 94 requests, 90 with five
candidates. Support contributed 1,093,212 characters, current excerpts
484,610 and incoming 121,323. No shown history appeared. A 12,000-character
serialized user JSON ceiling with 3,000 per source deferred 76 requests
under equal sharing, 37 after reserving protected claims first. Keep
`processing.bounded_comparison` off. When enabled it marks gaps, preserves
both ends and sentences with recognized numbers, attribution, denials and
corrections, and counts `over_budget` before dispatch. This heuristic cannot
identify every fact or guarantee tokenizer fit. Dense cases may remain
pending indefinitely until disabled. The answer allowance stays 400 tokens.

One paired synthetic probe per case on the configured Qwen with the worker
running, zero timeouts, retries or second passes. The withdrawal (502 prompt
tokens each) stayed update, the numerical revision after withdrawal with
earlier shown facts (560 each) stayed correction. A padded late correction
went from uncertain to correction (3,208 to 2,434). Both misclassified a
regulator's denial as repeat (522 each). Elapsed times include competing
work and are unsuitable for speed claims.

### Two-candidate pilot on 12 December

Reconstruction against earlier publication IDs and current story snapshots
on a changing, read-only sample of 100 distinct first revisions yielded 94
comparisons. Five candidates supplied 458 story slots and recovered 39 prior
links. Two supplied 186 slots and recovered 37 links. Both dropped links
were repeats. One candidate retained 32 links. These are historical decisions,
not independent labels. On the synthetic dense held-out set two slots retained
24/25 repeats, 7/10 corrections and 5/5 updates, compared with 40/40 at five
slots. A missing candidate can turn an update into a separate article.
The owner chose two for this pilot. Check L33 before expanding the limit.
The 59% decrease concerns candidate slots only. Call counts stayed equal.

### Selection and retrieval probes

All five older cycles reached 100 semantic requests. The queue is separate
from ingestion. None of the 601 descriptions in a later snapshot received
an ordinary local topic decision with the active profile before highlights.
Historical logs do not distinguish fresh work, retries and invalidation
well enough to recover the exact split. Global source permissions and
criteria were part of every cache key. New selections also store a digest
of the profile and contributor-specific permissions and rules. When an
unrelated source changes, the current version can be revalidated without
another model call. Interest or enabled topic changes still require review.
Only 24 of 1,216 stored excerpts met a quick SQL approximation of the
complete short source rule, before checking selection or delivery. Excerpt
generation was absent in the five cycles.

Replaying the saved synthetic EmbeddingGemma results against matching
lexical lists gave four anchored matches and the empty nebula list.
Filling only the empty list recovered one translation with one potential
extra comparison, no displaced event and no unrelated addition. Unconditional
augmentation added three unrelated candidates. The saved run reported
686,156,677 resident bytes. The sample has no ambiguous unanchored list
for testing displacement. The evaluator now reports both bounded append
and rerank policies. Production retrieval remains lexical.

### MiniLMv2 shadow evaluation on 12 December

Used [multilingual MiniLMv2 L6](https://huggingface.co/MoritzLaurer/multilingual-MiniLMv2-L6-mnli-xnli/tree/0a71e92a985b6e1ad1828cf67ce9c459639c1dca/onnx)
in a separate Python 3.12 environment with ONNX Runtime 1.32.0 and tokenizers
0.23.3. Verified the model and tokenizer SHA-256 against the pinned file
metadata. No project dependency or production model changed.

```sh
.venv/bin/python scripts/evaluate-pilot.py --mode retrieval --config config.example.toml --dense held-out --output .local/nli-shortlist.json
.local/minilm-env/bin/python scripts/evaluate-nli.py .local/minilm --shortlist .local/nli-shortlist.json
```

Three calibration and five held-out synthetic items per language, including
one overlength positive per language. Each cell below gives misses / false
positives / abstentions. A missed positive can also be an abstention.
Long inputs abstain. Instruction prompts wrap the same claims.

| Criterion | EN claim | EN instruction | RU claim | RU instruction |
| --- | --- | --- | --- | --- |
| Open weights | 2/0/5 | 2/0/5 | 2/0/3 | 2/0/4 |
| Advertising | 1/0/5 | 1/0/5 | 0/1/3 | 0/0/4 |

The Russian false ignore was an open-weight announcement. Neither claim
pair was conclusive on both questions for any short article. With both
criteria required, all eight short inputs still need the local fallback.
The configured Qwen took 25.59 s total for those eight calls, recognized
both short open-weight positives and both advertisements, and abstained
on both stories about advertising bans. Adding the classifier would
increase cost. The isolated run took 0.83 s to load after files had been
read, 0.17 s for the first 64 questions and 0.18 s warm. Initial process
load was 2.26 s. Peak process RSS including pairs was about 1.52 GB.
No backend switch was requested. No simultaneous GPU residency measurement
was made.

The pair workload had 425 non-identical shortlist pairs plus six challenge
pairs. The L17 labeled announcement rule matched none of these dense inputs.
Of 431 pairs, 27 were repeats, 387 unrelated, 11 corrections and six updates.
Bidirectional scores above or equal to 0.98 with matching numerical evidence
and risk checks caught 14 repeats, with no labeled change or unrelated pair
accepted. Blocking every digit caught zero. Without guards at 0.80, 16 repeats
and one unrelated pair passed. All three ID-free retellings remained undecided
at 0.98. This small result cannot establish general safety. The 862 directional
evaluations cost 10.39 s, or a break-even cost of 0.74 s per avoided call
if all 14 replace distinct calls. Projected net savings are 14 times the
mean cost of those calls minus 10.39 s before model loading. No paired
end-to-end speedup was measured. Keep both paths experimental.

### Candidate count with a pair classifier

The last job started before the two-slot change took 2,400.25 seconds.
Of 44 pending publications, 43 were retries. The job completed 21 and
deferred 23. Of 41 comparisons, 39 had five candidates. Fourteen invalid
references, one timeout and six unavailable calls were recorded. There
were 246 criteria calls and 100 fresh selection attempts. The selection
queue decreased from 601 to 502. Do not mix this job with L33 measurements.

On the synthetic held-out replay, 97 articles had nonempty lists after
exact copies. Scoring one authorized shortlist at a time in the separate
environment found the same 14 unique repeat matches at limits 2, 3 and 5,
with zero false merges. MiniLMv2 took 2.89, 4.25 and 7.26 seconds
respectively. Expanding the list did not increase bypass coverage.

For a small paired comparison, used zero-based held-out rows 0, 1, 2, 7,
9, 11 and 96 with the latest labeled non-repeat texts as candidates and
current evidence. Rotated request order by row index modulo three.
Each limit ran once against the configured loopback Qwen. MiniLMv2 could
replace only row 7. The estimate adds measured classifier time to the six
remaining Qwen calls, excluding cold start, retries, selection and delivery.

| Limit | Qwen alone, s | MiniLMv2, s | Combined estimate, s | Invalid responses |
| --- | ---: | ---: | ---: | ---: |
| 2 | 20.69 | 0.397 | 19.26 | 0 |
| 3 | 18.84 | 0.405 | 17.04 | 1 |
| 5 | 24.85 | 0.531 | 21.75 | 1 |

All limits preserved the numerical correction but mislabeled three distinct
lab openings as repeats. At two candidates a retelling was uncertain.
At three and five that retelling produced an invalid response. A single
rotated run cannot distinguish cache effects or justify changing the pilot
limit. Reconsider three if repeated runs including retries improve throughput
without increasing lost stories. The isolated classifier remains offline.

### Retry, profile and conflict checks on 12 December

Schema 14 was exercised on a local backup. Integrity and foreign key
checks passed and publication, story and decision counts were unchanged.
Synthetic failures deferred twice, survived reopen and committed one
reviewable story on a third invalid reply or timeout. Four connection
failures followed by a valid answer still produced a single repeat.
A newly edited version received its own allowance.

On a private copy with 473 selections awaiting work, the offline simulation
retained existing evaluations and assumed no new criterion matches. A fake
selector accepted the request shape and returned an irrelevant decision
for every unresolved item. The replay reused 97 ordinary decisions, made
one local decision and requested 375 semantic decisions. Another 773
criteria requests were needed to check the contributors. An unchanged
second pass did no selection work. These are simulated call counts, not
a measured speedup or a quality evaluation.

Paired synthetic tests with the configured model initially returned repeat
for both explicit denials. A prompt clarification changed the English
answer to correction. The Russian denial still returned repeat. An ordinary
attribution remained repeat under both prompts. The application guard
retained both denials when the test endpoint incorrectly chose repeat.

For held-out lab rows 2, 9 and 11, every candidate in the first five had
conflicting numbered location evidence. The guard blocks the three observed
false merges at all tested limits. It flagged none of the 24 non-identical
true repeats with a matching event in the five-slot shortlist. This checks
the guard against stored synthetic pairs without rerunning the whole model.

### First two-slot cycle

The cycle starting 12 December at 05:26 Warsaw time ran for 1,057.85 s.
It used the two-slot limit before the new retry and selection changes.
All 23 pending inputs were retries. The job completed 17, leaving six.
Comparison took 372 s for 21 requests, about 17.7 s each versus 32.1 s
in the preceding job. The workloads differ. The four invalid references
(three wrong supporting IDs and one invalid ID set) consumed 54.74 s.
Twenty lists excluded 60 candidates in ranks 3–5. None shared a link,
identifier or name with date. This alone cannot establish duplicate recall.

Selection saved 98 of 100 decisions, all attempts caused by profile
invalidation. Two invalid tag responses took 9.11 s. The queue went
from 516 to 418, with 215 retries, 164 unselected and 39 profile changes
at the next snapshot. Selection took 365 s of inference. The 141 criteria
requests consumed another 314 s across the pipeline. Continue L33 with
the new metrics and separate fresh from retried work.

### L36 and L39, selection costs on 12 December

Run `scripts/evaluate-batches.py` against the configured loopback model.
One exploratory run on ten synthetic RU/EN questions with independent IDs,
two identical texts, negation, mixed advertising and a late highlight gave

| Criteria width | Calls | Wall s | Prompt tokens | Disagreements with labels | Changed vs singles |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 10 | 50.10 | 1619 | 2 | 0 |
| 5 | 2 | 11.91 | 380 | 1 | 3 |
| 10 | 1 | 8.42 | 280 | 0 | 2 |

Copies agreed. Singles missed cases 3 and 9, fives missed negation
(case 4). No plain batch needed fallback. Combined criteria and topic
selection required all ten individual retries at both widths. At width
5, 22 calls took 146.04 s including 128.63 s of fallback. At width 10,
21 calls took 120.08 s including 112.66 s of fallback. Separate calls
took 128.14 s. The harness now scores invalid routes separately even
when the expected topic is null and retains valid criteria on route errors.
This run cannot establish accuracy on unseen texts or mixed bindings.
No production batching or cross-source cache was enabled.

Two consecutive pilot cycles spent all 200 selection requests returning
invalid topics (163) or tags (37). In a local probe on four retry inputs
the short schema consistently returned booleans and explanations. This
tests parseability only. For a retry with a single enabled topic, keep
the same interest profile and permission checks, ask for a boolean plus
a reason, and derive the only possible key or null, no tags and relevance
1 or 0. First attempts and multi-topic retries retain full validation.
Invalid responses remain pending. Monitor binary_requests and failed_retry.

### L37, empty Telegram rows on 12 December

The first snapshot had 276 first local revisions. At lookup time 279
were marked no_text. A read-only check by stored source and message ID
resolved 85 rows before interruption. Of these, 75 shared a Telegram
grouped_id with a captioned sibling within nine IDs, five were standalone
documents, three polls and two had no media returned. All 85 currently
lacked text. Of these 83 carried edit timestamps and eight had forwarding
metadata (seven resolvable). These attributes overlap. The original
caption history is unknown. A reverse pass stopped on a Telegram rate
limit and is excluded to avoid counting overlaps. The remaining 194
are unclassified in this sample.

Both live and recovery inputs use publication_from_message. An empty
message with an edit date or forwarding metadata survives mapping, even
on first observation during history recovery. SQLite revision 1 therefore
does not imply an unedited original. The listener also needs to preserve
caption removal on an existing row. The UI shows an album as a unit.
No history repair is justified. Keep the no_text audit and cursor, skip
inference and show only the captioned item. Do not merge on timestamps.

### L33, five cycles with comparisons

Compare the last five-slot cycle, the first two-slot cycle and the next
four cycles with comparison calls (05:48, 06:08, 06:25 and 07:11 Warsaw).
Skip jobs without comparisons. Totals below use complete cycle wall times.
The last four include the transition to short retry references.

| Metric | Five slots | First two slots | Next four |
| --- | ---: | ---: | ---: |
| Cycle seconds | 2400 | 1058 | 2997 |
| Grouping fresh / retry | 1 / 43 | 0 / 23 | 2 / 12 |
| Completed revisions / active hour | 31.5 | 57.8 | 9.6 |
| Oldest grouping seconds, max before / final after | 57283 / 57283 | 59984 / 59062 | 62594 / 0 |
| Comparison calls / failures | 41 / 21 | 21 / 4 | 9 / 5 |
| Submitted candidates | 200 | 42 | 18 |
| Incoming / support / current characters | 47028 / 443276 / 202142 | 26720 / 97620 / 42190 | 3302 / 29556 / 15159 |
| Comparison prompt / response tokens | 199678 / 1307 | 67118 / 747 | 20997 / 336 |
| Selection fresh / retry attempts | 100 / 0 | 100 / 0 | 205 / 195 |
| Saved selections / model calls | 99 / 100 | 98 / 100 | 194 / 358 |
| Oldest selection seconds, max before / final after | 73690 / 73690 | 75230 / 75230 | 81158 / 81158 |

The four later cycles spent 2,858 s in selection, including 1,032 s on
failed model selections (66 fresh and 140 retries). Failed comparisons
cost 68 s, all on retries. Two of four alias comparisons failed. In ten
subsequent cycles with fresh work all 14 comparisons succeeded. Selection
lost 3,025 s to 965 failed retries and four failed fresh calls. Keep full
references on first comparisons. Throughput is workload dependent because
the grouping backlog drained while selection still had pending work.

Of 27 truncated lists, one shared an identifier outside the top two.
None had a link or name with date there. In a separate recent sample,
reconstructing earlier IDs from current history for six unrelated and two
uncertain decisions found no such anchors in 24 extra candidates.
A ninth unrelated item arrived before the loopback check (one extra
candidate). Qwen returned five unrelated, one uncertain, one possible
repeat of a previously uncertain item and two invalid answers. No update
or correction was flagged in valid answers. No delivery occurred. This
suggests one possible duplicate, without proving a lost or suppressed
story. The sample uses reconstructed candidates and current context,
not historical snapshots. See the 2/3/5 classifier comparison above.
Keep two, given unchanged classifier coverage and no measured net gain
for a wider list after failures.

### L40, prioritizing matched notice codes

In each dense split, fixed limits 2/3/5 retrieved 36/38/40 expected events
before the change. The two-slot misses included three corrections and
one retelling. For fixed lists, prioritize direct source references, then
matching hyphenated notice IDs, then the prior score with stable story
ID ties. Apply this when choosing a supporting text too. Adaptive ranking
is unchanged. This orders evidence without merging or suppressing news.

Both dense splits now retrieve 40/40 at rank one with two slots. In the
controlled labeled fake comparison, held-out user payload fell from
110,840 to 103,181 characters for 97 calls. Tuning went from 107,988 to
100,078. On all 39 cases the same 21 of 22 prior events were found. The
translation still missed. In a read-only replay of 100 recent distinct
first revisions, 184 candidate texts recovered 41 of the 43 existing
assignments reachable with 448 texts. Both differences were repeats.
Existing assignments are not ground truth.

Replay reports now include model_stages with nearest-rank p95_ms per
measured attempt including failures, processed_per_hour over replay wall
time, and queues with pending counts, retries and age in synthetic seconds
at the last input. The Python process high-water mark excludes the model
server and can carry over between modes in one process.

### L21, sponsored transport selection

The seaway fixture contains the literal Russian advertising exclusion and
a transit topic, with no price increase. Ordinary selection could still
ask for a semantic exception. Any valid positive route displaced the
exclusion, even when the explanation cited only the topic. Historical
raw replies are unavailable. A fresh synthetic probe proposed transport
because of the route, with an invalid phrase in secondary_tags. Adding
a paraphrased fare increase also produced invalid tags. Validation would
keep the exclusion in both probes. This explains the two code paths,
not the exact earlier response.

When a literal exclusion blocks an otherwise locally routable article,
ask only about exceptions, validate a named configured exception or null,
and use the local topic order. The loopback test returned null for the
original and a configured price-increase exception for the modified case.
An applied highlight routes the original directly. The original fixture
and expected baseline/apply routes remain in the L20 sample. Existing
decisions are not invalidated globally.

### L20, first shared-server replay of 39 posts on 12 December

One pass per mode, criteria off, two fixed candidates. The 39-item process
loaded before the L40 ranking and L21 exception changes. The pilot and
other diagnostic requests shared the endpoint. Treat these as quality
checks. There is no demonstrated end-to-end speedup.

| Mode | Wall s | Compare / select / excerpt | Entries | Redundant | Missed eligible / corrections | False merges | Pending |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Exact | 486.58 | 0 / 3 / 33 | 33 | 14 | 0 / 0 | 0 | 0 |
| Pipeline | 491.60 | 18 / 3 / 20 | 20 | 1 | 0 / 0 | 0 | 0 |

All five presented entries with explicit route and ordered-link expectations
matched both. Unreal Engine 5.9 had three links, Astra 6.3 had six.
The extra article was the Russian nebula translation. Both modes had three
invalid tag responses and retained the local exclusions. Pipeline input
and output token counts were 10,021/662 for comparison, 1,528/182 for
selection and 2,733/1,175 for excerpts. Peak Python RSS was 35.5 MiB.
This pass does not measure isolated warm performance, criteria interaction
or long-term arrival capacity.

### L41, held-out batch screen

Run `scripts/evaluate-batches.py --held-out` with the local config.
Sixteen synthetic EN/RU cases include a withdrawal, copies under different
rules, mixed promotion and open weights, a disabled source and one without
bindings. Fourteen were allowed. Separate prompts by rule set, validate
local IDs and retry only invalid rows individually. A foreign ID makes
the whole response ambiguous. The three groups have sizes 10, 2 and 2.

| Width | Requests | Seconds | Prompt tokens | Disagreements | Uncertain | False ignores |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 14 | 145.70 | 2305 | 6 | 5 | 0 |
| Up to 10 | 3 | 43.13 | 612 | 2 | 0 | 0 |

Six outputs changed. The two remaining errors were about a research paper
and a public training dataset (5 and 10). No malformed responses required
fallback in this pass. The model was shared with other work. This small
screen measures criterion answers on short texts, not actual delivery
losses. It does not justify changing the default or skipping verification
on real-length articles. No production batch inference was enabled.

### First complete single-topic retry cycle

The cycle started at 10:17 Warsaw time under the earlier profile and
completed in 1,339.84 seconds while the endpoint was shared. All 100
selection requests produced saved decisions, including 99 binary retries.
The queue under that profile fell from 140 to 40. There were 25 accepted
and 75 rejected stories. The oldest waiting input was 92,356 seconds old
at the cycle snapshot. Grouping finished six fresh revisions with no
remaining items at its checkpoint. Distinguish parse success from quality.
A separate batched opinion differed on eight out of ten sampled rejections.
It is not a trusted label. A second check with explicit inclusion instructions
on a slightly different pool also retained eight of ten.

The owner then disabled the example inclusion requirements and pricing
exceptions by commenting out those two settings. Exclusions, topics,
source criteria, candidate count and export settings were unchanged.
After the prior cycle ended the new key left 588 profile changes and 40
retries. Do not count invalidated selections as new publications.

### Dense comparison checks on 12 December

Two 100-item synthetic streams used the shared local endpoint and two
candidates. Criteria were off for the guarded runs. Extra entries are
separately exported repeats in the simulation. Missing counts include
expected entries still waiting for a valid comparison.

| Split | Run | Seconds | Entries | Extra | False merge groups | Missing | Pending inputs |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Tuning | Exact | 928.40 | 89 | 24 | 0 | 0 | 0 |
| Tuning | Earlier pipeline | 796.72 | 54 | 1 | 5 | 12 | 5 |
| Tuning | Guarded | 1090.60 | 62 | 0 | 0 | 3 | 3 |
| Held out | Exact | 708.55 | 89 | 24 | 0 | 0 | 0 |
| Held out | Earlier pipeline | 930.33 | 52 | 0 | 7 | 13 | 3 |
| Held out | Guarded | 961.47 | 64 | 0 | 0 | 1 | 1 |

Earlier repeat decisions swallowed eight and ten expected entries.
The remaining four and three missing entries were pending. A check of
saved comparisons identified nine and ten version conflicts plus four
and five additional quantities. Neither pattern fired on the 23 and 25
true repeats. The new guard only intervenes on a proposed repeat.
The guarded runs made 97 comparison calls each, ten selection calls each
and 62 and 64 excerpt calls respectively. All four remaining missing
entries were corrections with invalid references. All four returned
correction in isolated alias probes, including both two-candidate cases.
These probes did not complete the original queues. Different workloads
on the shared server prevent a speed comparison. Keep the two-candidate
limit until matched repetitions justify changing it.

### Full-length criteria shadow trial

Sampled 18 authorized contributors, including nine repeats, from one
effective rule set with matching revision and cache keys. Batches held
at most ten inputs and 6,000 UTF-8 bytes of article bodies, a conservative
token proxy excluding instructions and wrappers. No selection, routing
or cache writes were made.

| Width | Requests | Seconds | Prompt tokens | Changed vs cache | Missed prior highlights |
| --- | ---: | ---: | ---: | ---: | ---: |
| One | 18 | 183.48 | 9751 | 3 | 2 |
| Up to ten | 6 | 71.57 | 7076 | 5 | 1 |

Neither pass added ignores or lost a late highlight on a repeat. Batching
needed no retries. Cached answers are not labels. Keep single-item
evaluation in production pending independent quality checks.

### Selection after relaxing the pilot profile

The earlier profile change initially invalidated 588 selections. The first
seven cycles starting at 09:40 UTC saved 90, 80, 68, 80, 71, 99 and 61
decisions respectively, including retries and new work. Settled decisions
now survive changes. The single-topic binary format also covers initial
requests. From 11:00 through 14:25 UTC there were 66 binary requests and
no recorded model selection failures. The selection queue was empty.
The current profile accounted for 447 accepted, 449 rejected and 284
duplicate publication decisions. Counts include contributors and do not
measure false exclusions.

### Independent selections for unsent versions

A fake sender reproduced both failure directions. A later selection
resurrected a rejected original or hid an accepted one. Schema 16 now
keeps the previous decision and topic in both delivery and review. A copy
of schema 15 retained 1,567 publications, 2,749 journal events and 1,260
story versions. All 486 eligible versions and routes were identical
before and after migration. Integrity and foreign-key checks passed.
No pilot deliveries were requested.

### Relaxed profile and topic scope

Of 13 new accepted or rejected reports received after the 09:40 UTC
profile switch through 14:42 UTC, seven were rejected. All seven had a
normal criteria result and a topic-related reason. Three contained common
IT product or developer terms. This is a screening signal, not a label.
The larger profile snapshot also had four rejected highlights. At least
one mentioned open weights. Neither a criterion nor a topic term alone
establishes that a report belongs in the feed.

A separate [labeled synthetic screen](../tests/fixtures/it_selection.json)
contains pairs of expected eligibility and article text. It covers eight
IT reports, two unambiguous ads and two unrelated items. Keep the same
topic key and ordinary advertising exclusion. Run local phrase selection,
then use the configured local binary selector for unresolved cases. No
criteria decisions, comparison calls or delivery were involved.

| Single enabled topic | Eligible retained | Ads rejected | Unrelated rejected | Requests | Seconds |
| --- | ---: | ---: | ---: | ---: | ---: |
| test, technology, ai | 0/8 | 2/2 | 2/2 | 12 | 59.87 |
| Bilingual IT descriptions | 8/8 | 2/2 | 2/2 | 12 | 58.87 |

The second topic kept technology and ai, removed test and described
software, programming, databases, games technology, operating systems,
browsers, cloud services, hardware, mobile devices, networking, information
security, machine learning and open-weight models. Both runs shared the
endpoint for part of the trial. Use the screen for coverage, not a speed
estimate. No past rejections were reopened.

For reproduction only, the expanded terms were as follows. Keep the
existing topic key. The phrases are deliberately descriptive since a
literal match can route locally without asking the model.

```toml
terms = [
  "technology",
  "ai",
  "information technology and software",
  "software development, programming languages, databases and game engines",
  "operating systems, browsers, applications and cloud services",
  "computers, processors, smartphones and electronic devices",
  "artificial intelligence, neural networks and open-weight language models",
  "networks, the internet and information security",
  "software, programming, databases, browsers, operating systems, game engines and cloud services",
  "hardware, processors, smartphones, networking, cybersecurity and machine learning",
]
```

### L48 criteria disagreements and cycle costs

On 12 December the pilot adopted the bilingual terms above. The next
scheduled pass recorded zero profile invalidations, zero outstanding
selections and no delivery. Neither the criteria nor the destination changed.

The original L43 output had totals only. Reconstructed the selection on
a read-only pre-schema-15 backup with revision, rule and local permission
checks. The resulting 18 items, nine repeats, six batches and prompt token
counts match the earlier totals. Individual L43 answers cannot be recovered
from those totals. Do not equate a change from cache with an error.

| Replay | Requests | Seconds | Prompt tokens | Changed vs cache | Lost repeat highlights |
| --- | ---: | ---: | ---: | ---: | ---: |
| Single | 18 | 44.09 | 9751 | 2 | 0 |
| Up to ten | 6 | 42.15 | 7076 | 5 | 0 |

Neither pass added an ignore or needed a fallback. Four items differed
between passes. Independent screening used category and offer indicators
without logging private bodies. Two promotional cases (a prize campaign
and a code-based offer) were missed by batching. A music generation
announcement was highlighted by batching without evidence of downloadable
language model weights. A business services item remained ambiguous.
Both methods removed an unsupported highlight on a short announcement.
An article about advertising was ignored by the single pass. These are
provisional judgments, not full-text labels. A previously highlighted image
model also remained highlighted in both passes. The repeat cases are
criteria outcomes only. They do not prove the story was dropped or sent.

#### Mixed-scope synthetic replay

Run `uv run --locked python scripts/evaluate-batches.py --cycle` with
a local model, one enabled topic and the pilot's two named criteria.
The command uses the configured prompts and single-topic terms under a
synthetic tech route. It creates a new temporary database per width, with
three distinct rule scopes, local synthetic sources and direct excerpts.
It precomputes criteria for all 22 inputs in both arms, then runs grouping,
selection, digest creation and Telegram rendering. Nothing is staged.
This tests eager evaluation, not the live lazy evaluation policy. Requests
are partitioned by permission and rule names, with at most ten articles and
6,000 bytes of UTF-8 body text in a combined request. A larger allowed text
runs alone. Bad rows retry individually. Body limits exclude wrappers.

| Width | Criteria requests | Prompt tokens | Criteria seconds | Fallback seconds | Total seconds | Preview entries |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 22 | 4951 | 29.31 | 0 | 73.30 | 11 |
| Up to 10 | 5 | 1336 | 14.73 | 1.29 | 57.58 | 11 |

The five requests include one fallback, already included in elapsed time.
Each arm made five comparison and nine selection requests, leaving zero
pending inputs. Both accepted exactly the same publication IDs. Neither
missed an expected highlight or promotion. Singles falsely ignored 8 and
17 and highlighted a research paper (5). Batches falsely ignored 17
and highlighted an image model (16). Both suppressed a news report about
ads coming to a chatbot (17). Item 8 survived the batch criteria but did
not make the final preview. A preliminary probe with abbreviated rule names
took 77.01 and 58.13 seconds and produced 11 and 10 entries. Keep the
actual rule names for comparisons. The observed 21% reduction in one
synthetic pass does not establish a stable speedup for live traffic.
Keep single-item evaluation enabled.

#### Advertising prompt stress test

A separate criteria-only experiment used the following candidate wording.

> Match only a direct sales pitch, sponsored placement or referral offer. Require concrete promotional evidence such as an invitation to buy or register, a discount code, a referral reward or a paid placement disclosure. News about ads, advertising regulations, monetization and product changes is not a promotion. When in doubt, leave unmatched.

On cases 3, 7, 8, 9, 17, 18, 20, 21 and 22 the batch had no action errors
with one fallback. Singles ignored the dual-purpose announcement (9)
instead of highlighting it. Added the following sentence pair for a
second screen.

> Evaluate this independently of other criteria. The same article may qualify for both promotion and open weights.

Extended the 22 cases with eight controls, in order, for ad blocking, ad
regulation, a sponsored weights release, a subscription price change,
a premium offer, opting out of sponsored suggestions, a paid API-only
offer and a downloadable model. The batched arm took 18.53 seconds in five
calls, falsely ignored 17 and highlighted 16. Singles took 42.43 seconds in
30 calls and falsely ignored 8, 17, 24, 26 and 28. Both retained every
expected highlight and caught every expected ignore. Neither needed a
fallback. These were different sample sizes and prompts, so the results
cannot isolate a wording effect. Neither candidate was deployed.

### L49 IT news and direct sales pitches

The owner clarified that retaining coverage of advertising itself is
not a goal. Earlier L48 criterion errors about ad policy and chatbot ads
therefore do not automatically count as missed reader-interest stories.
Keep the historical measurements above under their original labels.

Run `uv run --locked python scripts/evaluate-batches.py --promotions`
with the pilot configuration. Each [synthetic case](../tests/fixtures/it_promotions.json)
has a fresh temporary database and one synthetic source. Use both active
criteria, the real topic key, topic settings and interests. Process through
rendered preview with direct excerpts. The command never stages or sends
a delivery. Indices start at one. Compare criteria errors with missing,
unwanted and pending entries to identify the stage responsible.

The first 14 cases cover technical changes with incidental mentions (1–4),
an engine update and a database price change (5–6), direct offers including
a paid placement and a referral (7–10), sponsored releases of public
language model weights (11–12) and ordinary open-weight releases (13–14).
This deliberately difficult sample cannot estimate live rejection rates.

The pilot retained all four weight releases, including both sponsored
ones, and rejected all four direct offers. Among the six ordinary IT
stories it kept only the engine update (case 5). Criteria rejected 3 and 6. Topic selection rejected
1, 2 and 4. In particular, the single-word profile exclusion matches
the English word advertising literally. The run took 72.34 seconds with
14 criteria requests and six model selections. No work was pending.

Changing both the promotion criterion and the profile exclusion together
cost 73.39 seconds and 22 calls. It kept five of six ordinary reports
but lost both sponsored weight releases (11–12), including a criterion
miss on 11. One criterion response was uncertain. No ad reached preview.
Do not replace the source criterion with this variant.

The following candidate promotion criterion and profile exclusion were tested together.

> Match the author's own direct sales pitch, sponsored placement, promo code or referral offer. Require a call to buy, subscribe, register or redeem, or a paid placement disclosure. Evaluate both criteria independently. Public language model weights can match even in a sponsored post.

> Exclude the author's own sales pitch or paid placement, or a report mainly about advertising. Keep technical updates with incidental mentions.

Keeping the original promotion criterion and changing only the profile
exclusion took 52.06 seconds with 14 criteria and eight selection
requests. The two false ignores (3 and 6) remained. Case 12 matched
the highlight but did not reach preview. No sales pitch was exported.
A single run per variant cannot establish causation. The original filter
retained the most open-weight releases and remains in use.

Cases 15 and 16 are negative controls about advertising industry spending.
Their criterion action is not scored. Neither appeared in the pilot
preview in a separate check (two criteria calls and one topic call).
No private news was replayed, no pilot configuration changed and no
delivery was staged.

### L20 comparison and preview checks on 12 December

The numbered-subject experiment retained the two-candidate limit. On
labeled history it would skip 52 comparisons per dense split, all on
independent announcements. No match on the 39-case stream. The complete
held-out run used generated story IDs and the model's actual decisions,
so candidate ties can differ. The reproduction command is in the README.
Criteria were off. The new run included up to two simulated retry cycles.
The earlier guarded run stopped at the first preview.

| Held-out sample, 100 arrivals | Guarded | Disjoint check and retries |
| --- | ---: | ---: |
| Wall seconds | 961.47 | 607.82 |
| Processed per hour | 371 | 592 |
| Comparison calls | 97 | 46 |
| Comparison seconds | 620.6 | 238.5 |
| Comparison prompt tokens | 69927 | 43978 |
| Selection calls | 10 | 10 |
| Excerpt calls | 64 | 65 |
| Entries | 64 | 65 |
| Outstanding comparisons | 1 | 0 |
| Replay peak RSS, MiB | 35.7 | 36.3 |

The experimental path skipped 53 initial calls. Two bad references
cost 23.05 seconds. The first retry pass used aliases and recovered both
corrections in 46.64 seconds including rendering. The queues emptied.
Comparison, selection and excerpt p95 were 13.37, 3.80 and 22.73 seconds.
The latter two stages used 1,300 and 11,508 prompt tokens and took 35.7
and 332.3 seconds. No erroneous merge, separate repeat, missing eligible
entry or unexpected inclusion was observed. All 25 repeats and ten
corrections linked correctly. Five expansions were preserved separately
as additional quantities without their earlier story association.
These are shared-server runs with different retry policies. Do not treat
the wall-time difference as an isolated speedup or the RSS as model memory.

A read-only screen reconstructed prior IDs with current story snapshots
and current permissions. Of 1,285 linked inputs, 1,232 were permitted
first revisions without forwarding. Only 40 short items contained the
numbered patterns, 37 with candidates. None qualified for the bypass.
Keep the switch off. Dropping generic low-overlap comparisons also has
a cost. Without strong anchors, even a shared-word fraction of at most
10% of the smaller vocabulary and at most one shared name per candidate
would affect 64 lists, including three prior repeats, two corrections and
four updates. Existing assignments are not ground truth.

### Removing repeated current prefixes

On 1,063 reconstructed authorized two-slot lists after excluding exact
matches in the shortlist, 272 contained 325 repeated current prefixes.
The change removed 390,000 of 6,206,398 source characters. On the newest
100 lists it affected 46 requests and saved 63,600 of 645,521 characters
(9.85%). These are input estimates without JSON overhead, not token
counts or a rerun of private decisions.

Four paired local comparisons alternated order on synthetic English and
Russian route reports. The decisive sentence followed a long inspection
log. All four decisions stayed correct (two repeats and two corrections).
The total prompt cost fell from 5,402 to 3,788 tokens and elapsed time
from 32.83 to 19.78 seconds. This small, deliberately long sample does
not predict end-to-end speed. The full dense run above started before
the prefix change and did not measure it.

### Check the actual correction in preview

An entry can be present without its corrected claim. In the 65-entry
run all ten corrections lost the final fact beyond the stored prefix.
Nine model excerpt failures across the entire run cost 184.57 seconds.
The new `missing_excerpt_evidence` metric checks labeled required wording
separately from absent entries. Rechecking saved results with the local
closing-sentence extractor reduced missing evidence from ten to zero and
preserved all ten source links. The offline preview test exercises each
case through SQLite and selection. No new wall time for the full hundred
is inferred from that recheck.

### L50 expansion links

After the measured run, replayed the five expansions per dense split with
the labeled first-phase history and a fake model returning repeat for
the first candidate. In both sets all five rendered as version two with
the new source first and two earlier links. No previously shown text
was rendered again. Separate offline cases cover ambiguous identifiers,
different districts, unshown originals and translated repeats. These
checks do not count as another timed model replay.

## L51 and L52 excerpt checks on 12 December

The pilot uses `direct_excerpt_max_chars = 256`. Of 492 eligible updates,
65 (13.2%) qualified in a read-only check. At 128, 384 and 512 characters
the counts were 26, 108 and 166. Rechecking just the 65 representatives
from the saved dense held-out replay gave 55 complete short posts and ten
closing corrections. All 65 were grounded locally. This distribution
overstates the likely saving on the pilot feed. No grouping or delivery
was repeated.

Run `uv run --locked python scripts/evaluate-excerpts.py --mode lead`
for the local prefix, `--mode copy` for the configured model and
`--mode indexed --model NAME` for the sentence selector. With a local
Ollama endpoint and context 8192, one sequential pass per variant over
16 synthetic Russian and English texts longer than 256 characters gave
the following results. Times include the first call. The median excludes it.

| Method | Total s | First s | Later median s | Invalid replies | Key phrase present | Output tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Prefix | <0.01 | <0.01 | <0.01 | — | 13/16 | 0 |
| Qwen2.5 0.5B indexed | 14.61 | 2.07 | 0.83 | 16 | 13/16 | 1001 |
| Qwen2.5 1.5B indexed | 21.50 | 9.96 | 0.73 | 3 | 5/16 | 369 |
| Qwen3 4B Instruct 2507 Q4_K_M indexed | 30.01 | 3.35 | 1.66 | 0 | 15/16 | 368 |
| Same 4B copying text | 98.05 | 5.74 | 5.55 | 11 | 13/16 | 1820 |

Hits count the final displayed text including prefix fallbacks. All 0.5B
hits came from that fallback. Cases 13, 15 and 16 lost the fact with a
prefix. The 4B selector recovered all three but missed the free personal
tier in case 9. A phrase match alone cannot establish clarity or accuracy.
Each accepted extract must come from the supplied source. The selector
used 4,117 input tokens versus 3,063 for copying.

Ollama reported all three models resident together after loading the
second small model and after the control run (537 MB, 1.3 GB and 3.3 GB).
The 4B model was already resident at the start. First-call times are
not isolated load measurements. Keep the existing model. Test indexed
selection on fresh examples before changing the default.

## L53 longer bilingual excerpt check

Run `uv run --locked python scripts/evaluate-excerpts.py --holdout --review --mode indexed`
and repeat with `copy` and `lead`. The review flag prints only synthetic
fixture extracts. The ten new posts (five per language, 520–584 characters)
include seven facts beyond the prefix. This deliberately difficult sample
tests context loss. It does not estimate the frequency of late facts in
the feed. The benchmark calls the excerpt stage directly without a database,
delivery, or the short-text shortcut.

The initial indexed run took 23.50 s with three invalid replies. Eight
displayed excerpts contained the labeled phrase. In case 6 a split after
`Inc.` lost the speaker of a denial despite a phrase hit. We adjusted
sentence boundaries and repeated the selector on the same inputs. That
second run is a regression check on known examples.

| Method | Total s | Later median s | Invalid replies | Phrase present |
| --- | ---: | ---: | ---: | ---: |
| Prefix | <0.01 | <0.01 | — | 3/10 |
| Qwen3 4B copy | 86.10 | 7.40 | 10 | 3/10 |
| Qwen3 4B indexed after fix | 13.17 | 1.20 | 2 | 8/10 |

All copied replies failed validation and reverted to the prefix. That
left the superseded figures visible in cases 2 and 9 and omitted the
denials in 3 and 6. The final selector retained both corrected numbers,
both denials and their speakers. Cases 1 and 7 also stood alone. In case
4 the quote starts with “It” without naming the map product. Case 8 names
the service and retention change but misses the affected tier and type of
recording. Cases 5 and 10 fell back to the prefix and lost the new deadline
and memory saving. All displayed text was checked against its own source.
Stored link attribution is covered separately by offline digest tests.

Enabled `indexed_excerpts = true` in the local pilot with the 256-character
shortcut and unchanged Qwen3 model. Set it to false to restore copying.
The selection profile key stayed identical. Only pending draft preparation
changes. These are individual sequential measurements with unequal first
call times, not a full cycle speedup estimate.

## L54 sentence context

The L53 failures in cases 5 and 10 were valid indices for 283 and 288
characters including spaces. Asking for a single sentence prevents the
model from having to sum sentence lengths. The adapter still validates
ranges and the 280-character limit. The local context step can add up to
two preceding sentences for a chain of references, without another call.

Run `scripts/evaluate-excerpts.py --context --review` with the project
interpreter. The fresh sample consists of eight synthetic texts. The
previous selector retained 5/8 phrases in 16.43 s with one invalid reply.
The new selector retained 5/8 in 14.89 s with no invalid replies. It
recovered the affected routers and five-year term but lost a utility's
specific feature. Two English cases selected background. Both denials and
both corrections stood alone. No general accuracy gain follows from 5/8.

The earlier ten cases yielded 10/10 in 13.71 s. Case 4 now names the map
product. Case 8 identifies temporary test recordings, but adding the free
tier would exceed the contiguous budget. Both the delayed API shutdown and
memory reduction were retained. All 16 original phrases were present in
29.69 s. No invalid responses across these 34 calls. These are single runs
on a shared endpoint. The original and L53 sets are regression inputs.

## L44 current profile review on 12 December

Use the active selection key, live ledger decisions and matching current
publication revision and text hash. Between 15:11 and 20:12 UTC, 60 cycles
completed. Nine fresh articles were processed in nine nonempty cycles.
The median nonempty cycle took 22.83 s (8.09–32.47 s). The oldest grouping
input was 240 s old at cycle start. Both queues drained each time. There
were no selection invalidations. This is roughly 1.8 arrivals per hour
during a quiet window. The measurement cannot establish peak throughput.

Seven of nine decisions accepted the item. Both rejections passed source
criteria as normal. A separate local topic screen on those two suggested
science and consumer electronics. It used the same underlying model, so
neither answer is an independent label. Three accepted technical controls
were sampled separately. No new labeled ad was available for this profile.

The owner confirmed the historical control as an advertisement. It
was marked ignore but remained eligible as an update. Two recorded
decisions refer to the same publication and story. It was still unshown
and present in the routed preview query. Historical results cannot be
charged to the current profile. No edits to decisions, new previews or
deliveries were made in this review.

Two stored publications across 1,576 ended with an inline `erid:` token.
Both identifiers were 11 characters long and different. Both texts were
marked ignore and grouped into the same story. The second was a repeat.
Thus the confirmed case demonstrates a downstream eligibility problem.
Recognition alone already worked. Only one of the two texts was explicitly
labeled by the owner.

The owner labeled all five current examples relevant, including the
short entertainment post. Both rejects were false negatives. The three
accepted controls were correct. The 41-character rejected text had no
stored album membership. A single attachment cannot be inferred from
this schema. This review covered both rejections and a purposive subset
of accepted posts. It does not estimate feed-wide recall.

## L20 practical comparison on 12 December

The owner selected two applied-criteria passes with the resident model.
No unload, cold starts or parameter sweep. Run each command separately
from the repository root using the pilot config and a new output file.

```sh
.venv/bin/python scripts/evaluate-pilot.py --mode pipeline --sample baseline --retry-rounds 2 --apply-criteria --output .local/l10-current.json
.venv/bin/python scripts/evaluate-pilot.py --mode pipeline --dense held-out --retry-rounds 2 --apply-criteria --output .local/held-current.json
```

Qwen3 4B Instruct 2507 Q4_K_M, 60 s timeout, 168 h lookback, two fixed
candidates, numbered bypass off, 256 direct characters and indexed excerpts.
The fixtures replace the live topics, rules, permissions and destinations.
Each run creates a clean temporary database. The dense sample also seeds
14 historical distractors. No Telegram requests. The offline three-channel
retry and empty-cycle test passed separately. The compact model call report
now includes criteria. The tables use the original per-stage request counts
and include failed calls. Peak RSS covers the Python process only.

### Thirty reports

The [earlier applied run](#applied-criteria) took 89.88 s. The current run
took 41.79 s (2,584 processed per hour, 36.7 MiB peak RSS). Both produced
18 previews, including one extra translation of the nebula story. The four
explicit stream labels matched their expected inclusion, topic and ordered
links. No missing eligible entries, false merges, false inclusions, missed
corrections or pending work. All 18 descriptions were direct copies.
Comparison, selection and criteria counts were unchanged, while excerpt
calls fell from 18 to zero. A single historical comparison cannot isolate
timing effects.

| Stage | Calls | Seconds | p95 ms | Input / output tokens |
| --- | ---: | ---: | ---: | ---: |
| Comparison | 12 | 32.35 | 3043 | 6566 / 440 |
| Selection | 2 | 6.08 | 3157 | 279 / 98 |
| Criteria | 2 | 3.07 | 1738 | 366 / 38 |
| Excerpts | 0 | 0 | — | 0 / 0 |

### Hundred reports with history

The [earlier held-out trials](#l20-comparison-and-preview-checks-on-12-december)
used criteria off. The first saved held-out run took 930.33 s, with 52
entries, 13 missing, seven merged groups and three pending. A later
607.82 s experiment enabled a numbered-subject bypass and retries. The
current run uses active criteria and leaves the bypass off. Five extra
mixed releases are expected under these rules. Comparing elapsed times
describes different configurations, not the isolated gain of one change.

| Stage | Calls | Seconds | p95 ms | Input / output tokens |
| --- | ---: | ---: | ---: | ---: |
| Comparison | 97 | 405.99 | 8275 | 68612 / 3532 |
| Criteria | 16 | 25.38 | 2023 | 2741 / 285 |
| Selection | 4 | 14.16 | 3751 | 528 / 230 |
| Excerpts | 0 | 0 | — | 0 / 0 |

447.15 seconds overall (805 per hour, 36.2 MiB peak Python RSS).
One invalid comparison reference recovered in a single 13.87 s retry
pass included in that total. The initial failed call took 7.61 s.
Both queues ended empty with zero oldest age in both workloads. The
logged pilot cycles during inference had no model requests. Neither
workload called a separate classifier. The quiet L44 arrival rate was
below observed throughput. These samples do not test peak load.

All 70 expected versions reached the technology destination, comprising
55 originals, ten corrections with required evidence and five updates.
All 25 repeats were grouped. No false exclusions, duplicate versions,
historical joins or unsupported excerpts. There were 60 direct copies
and ten local closing claims. Neither replay exercises long-form indexed
generation. Comparison accounted for 90.8% of dense wall time.

One false merge affected two link sets. The correction ending in 101090
had the correct 101028 history ranked first but joined 101082 instead.
Both corrections kept their own source first, while 101090 lost two
expected prior links and both included unrelated sources. The other
68 previews matched the expected link sets and first source. The correct
candidate was already available, so investigate comparison first.

## L57 folder uncertainty

The owner wants uncertain posts retained at any length. Schema 17 was
tested on a backup before the scheduled cycle upgraded the working copy.
The copy passed integrity and foreign-key checks. A live read-only check
confirmed identical routes for all 493 eligible versions and unchanged
counts of 1,576 publications and 2,758 ledger decisions. The Telegram
listener restarted on the new code. Enabling `keep_uncertain` on 29
resolved folder sources left the selection queue empty.

A local topic-only probe reused the five owner-labeled examples with
unknown historical attachment status. An initial prompt still rejected
the short entertainment example. The chosen prompt retained all five,
including that text both with unknown status and a simulated attachment.
The latter two decisions were explicitly uncertain. Two synthetic captions
were kept, while a sales pitch and a football report were rejected. A
theater notice and recipe were also kept as uncertain. Prefer this trade-off
for the pilot and review fresh cases. This small prompt-tuning sample is
not an independent accuracy estimate. No stored verdicts were replaced.

L20 used synthetic routing rules before this change. Its results are not
a measurement of the new folder policy.

## L55 marked advertising

A synthetic product advertisement with a matching prior story reproduced
the bypass. A model ignore was followed by an update decision. With the
local ERID rule active, the same candidate no longer requires a comparison
and the existing story stays untouched. Observe mode records the proposed
ignore without suppression. The marker is not a general classifier for
unmarked advertisements.

A read-only scan found two matches in 1,576 publications. Replaying only
those two texts as new items in an in-memory database with the pilot bindings
and an endpoint stub that fails on any request yielded two rejections and
zero model calls. This small check does not measure precision on unseen ads.
The setting was enabled on 29 sources. No selection backlog was created.
The historical accepted update retains its previous export eligibility.

## L68 Telegram source-link review

The frozen pilot export has 15 scored versions, 335 unrelated secondary
links and five correct secondary links. The excluded release-notice example
and three unspecified links are outside the score. All 335 unrelated
publications were members of the displayed story. Of those, 100 first
contributed to a later version than the one being rendered. A read-only
rerender of the same versions reduced unrelated links from 335 to 235,
retaining all five correct secondary links and all 15 primary links.
The rerender measured version scope using the recorded story memberships.

A targeted comparison replay restored the recorded story histories immediately
before seven labeled unrelated publications from four reviewed stories,
including the wrong-month report. The baseline linked five of the seven.
The first-report identity check kept all seven separate. In a separate
control run, Unreal Engine 5.9 and Astra 6.3 each formed one version-one
story with all three and six expected links, respectively.
The identity check also accepted all five labeled correct secondary
links, including the two new-fact links in the competing-model case.

Run the real-data check from the checkout with
`uv run --locked python scripts/evaluate-l68.py --data PATH --config CONFIG`.
Use `--cases 7 9 14` for the competing-model, linked-source and wrong-month
checks, or `--historical-db DATABASE` for a read-only rerender of the frozen
versions. The processing replay uses the configured local model, the stored
current revisions and temporary SQLite databases. With selection criteria
disabled, the report measures grouping and link rendering. The private
originals and labels are required inputs.

The optional pytest run uses `--l68-data PATH`. It rerenders the frozen
versions from `historical-context.json`, replays the marked publication
against the recorded prefix of its story, and checks the focused review
cases and both release controls. The historical snapshot contains only
recorded story versions and publication memberships.

The full pytest suite with this option passed 532 tests after candidate
lookup was restricted to the first report. The focused replay kept all
five correct links and rejected all 23 judged unrelated links. Both release
controls kept every source in one version-one story. The two materials
labeled as new facts kept their links and were classified as repeats.
The extended chronological replay of 358 originals was stopped before
completion. The reported measurements cover the frozen exports, the
recorded story prefixes, and the focused real replay.

### L73 grouping comparison probes

The completed full-copy rebuild still joined a collection of KasperskyOS
episodes to three individually announced episodes, and a separate course
was grouped with another course. One Nano Banana new-fact source was separated.
The grouping trace was unavailable for the original decisions. On an
approximately reconstructed pre-decision state, the two-candidate comparison
reproduced the course merge; the correct Nano Banana candidate was first but
the model rejected both candidates. Comparing that candidate alone linked it.
The reconstruction is not an exact replay of all original batches.

On 22 selected labeled pairs, direct one-candidate comparison retained four
of five positive links and merged four of 17 unrelated pairs. Explicitly
prompting the model to separate episodes from a collection separated only one
of three such pairs. These probes are not a full pipeline evaluation.

The existing multilingual MiniLM NLI probe assessed all five positive pairs
and 153 of 335 unrelated pairs in both directions. The other 182 unrelated
pairs exceeded its 512-token limit and were left unscored. At a bidirectional
entailment threshold of 0.8, four positive pairs were rejected and one
unrelated pair passed. NLI cannot be used as a hard same-event filter here.

EmbeddingGemma scored all owner-labeled pairs. A 0.5 cosine threshold retained
all five positives, but accepted 27 of 335 unrelated pairs and 351 of 386
unrelated pairs from the independent synthetic shortlist. It is not a
standalone grouping decision.

An isolated CPU probe used the int8 ONNX conversion of
[BGE reranker v2 m3](https://huggingface.co/woxpas-ai/bge-reranker-v2-m3-onnx)
at revision `c44ebc43de724ae8816668bb44d2e728e17faa18`. The 570 MB model and
tokenizer hashes matched the publisher's metadata. At a maximum of 1,024 tokens,
it scored all five positive and 293 unrelated labeled pairs; 42 unrelated pairs
were unscored. At 0.5 it retained five positives and six unrelated pairs, and
retained all 39 synthetic repeat, correction and update pairs while accepting
27 of 386 unrelated synthetic pairs. However, the same threshold rejected 14
of 30 directional comparisons between six known Astra 6.3 sources. These pair
scores do not measure final grouping and the threshold was not independently
calibrated. No new runtime dependency or production model was added.

For the explicit collection-versus-episode ambiguity, a deterministic repeat
guard separates texts only when one has an all-episodes cue and the other a
single-episode cue, without both cues in either text. The focused real replay
separated the collection and all three episodes; the guard did not fire on the
five labeled positive pairs or 36 directional real-release controls. Corrections
and model-classified updates retain their existing handling. Other L73 grouping
errors remain open.

A separate local probe approximately reconstructed the context of the course
error. The model chose the second candidate as a repeat when shown two
candidates, but called it unrelated when shown the selected candidate alone.
The pipeline now confirms lower-ranked repeat matches individually; this
replay left the courses separate. In a small owner-labeled control, the two
distinct positive comparisons still matched when confirmed alone. The extra
model call is limited to lower-ranked repeat matches, and its failure uses the
existing comparison retry policy. This does not resolve the Nano Banana miss.

An experimental recovery of an unrelated multi-candidate decision compared
the top candidate alone only when both inputs named the same unique product
and version. In an approximately restored context, it linked the missed Nano
Banana source, but the model labeled the owner's new-fact source as a repeat.
That would not create a version for the new fact. An extra model question
about new facts answered true for the new-fact pair but also for two pairs the
owner labeled repeats. The experiment was discarded: preserving substantive
content and media must not depend on incorrectly treating them as duplicates,
and producing a version for every disagreement would risk version inflation.
Three owner-labeled competing-model reports also mention the same product and
version; the model rejected or abstained on each in both directions. Six
synthetic same-product price, outage, security and lawsuit controls likewise
remained separate. These checks are bounded samples and do not establish
general safety.

In 40 synthetic negative shortlist comparisons, the raw model proposed 23
repeats, 16 uncertain decisions and one unrelated decision. All 23 proposed
repeats had an explicit location conflict detected by the existing local
guard. These are isolated comparison probes, not a measured live error rate.
Only one of the 40 reached the proposed unrelated-result fallback, so this
sample cannot validate that fallback's false-merge rate.

### Same-event audit for every match

The private review of the 55 multi-source stories of a full replay marked 15
as wrong. A probe of seven absurd merges showed correct model inputs: the
local model answered repeat for an unrelated first-version candidate that
shared only common words. The existing same-event audit of two reports
separated 43 of 44 such false pairs and kept 13 of 14 true pairs; it cut a
weekly roundup from one of its items. The audit now runs for every candidate
match, which adds one model call per match.

The full L68 replay with the audit, compared with the previous replay:

| Measure | Before | After |
| --- | ---: | ---: |
| Stories | 240 | 306 |
| Repeat contributions | 118 | 52 |
| Owner-labeled unrelated links assigned | 5 | 3 |
| Owner-labeled positive links assigned | 5 | 4 |
| Follow-up pairs passed | 2 of 4 | 2 of 4 |
| Release controls passed | 2 of 2 | 2 of 2 |
| Multi-source stories | 55 | 35 |
| Elapsed time | 67 min | 73 min |

Of 66 split repeats, most were the reviewed absurd merges and same-author
series. A few split pairs report the same event (a MiniMax M4 release and its
technical report, a Starship flight, a Microsoft harness article). The Nano
Banana new-fact source is now its own story rather than a hidden repeat, so
follow-up pair 338/920 still fails for a different reason. The KasperskyOS
episodes and pair 1195/1197 remain grouped.

### Same event in both report orders

The local model's same-event answer depends on which report comes first. The
audit now asks both orders and keeps a match only when both agree; the second
call runs only after the first agrees. Results on the same copied database:

| Measure | One order | Both orders |
|---|---|---|
| Stories | 306 | 314 |
| Repeat contributions | 52 | 44 |
| Owner-labeled unrelated links assigned | 3 | 2 |
| Owner-labeled positive links assigned | 4 | 1 |
| Follow-up pairs passed | 2 of 4 | 3 of 4 |
| Release controls passed | 2 of 2 | 2 of 2 |
| Multi-source stories | 35 | 32 |
| Elapsed time | 73 min | 76 min |

Of the 35 stories from the private review, six of nine rejected stories were
split, including pair 1195/1197; one new same-channel pair was formed. Three
of 26 accepted stories lost a source: a same-channel Nano Banana post, an
Alice roundup and repeated course posts. The three lost positive links all
belong to the Nano Banana case. Identical reposts still join in both orders.

### Literal repeats, forwards and same-channel series

Literal reposts now join by words (links, mentions, hashtags, emoji,
punctuation and case may differ), a forward joins the story holding its
original, and a story whose first report is another post of the same Telegram
channel is not compared unless the posts share eight opening words. On the
same copied database:

| Measure | Both orders | With these rules |
|---|---|---|
| Stories | 314 | 324 |
| Model comparisons | not traced | 219 |
| Same-channel stories dropped before comparison | — | 315 |
| Owner-labeled unrelated links assigned | 2 | 0 |
| Owner-labeled positive links assigned | 1 | 1 |
| Follow-up pairs passed | 3 of 4 | 3 of 4 |
| Release controls passed | 2 of 2 | 2 of 2 |
| Elapsed time | 76 min | 44 min |

All nine stories the owner rejected in the private review are split. Of 26
accepted stories, six lost a source: four same-channel retellings with
different openings (expected from the rule) and two hesitations where the
comparison proposed the right story but the same-event check disagreed (Nano
Banana 922, a repeated course). The candidate limit caused none of these
losses, although 326 of 345 publications had more than two qualifying stories.
A rule requiring only 80 % of opening words was rejected: on the pilot copy it
joined giveaway posts for different software versions and, in tests, hid
changed numbers and added negations.

### Full pilot copy with deterministic repeats

A full replay of the 1,594-publication pilot copy took 138 min with the rules
above (6.3 s per processed publication, 1,236 stories, 733 model comparisons,
966 same-channel drops). A static check of every pair then found two forward
gaps: an original that arrived after its forward and a forward whose text
differed from the original. Forward metadata is now a final repeat in both
directions. The second replay (135 min, 1,235 stories, 850 model requests)
joins every pair the rules decide:

| Pairs decided without the model | Pairs | Joined, first replay | Joined, second |
|---|---|---|---|
| Literal repeat | 38 | 37 | 38 |
| Forward | 2 | 1 | 2 |
| Same-channel split (must stay apart) | 27,621 | 5 joined | 0 joined |

In the owner review of 30 cases from the first replay, the same-event check
was right in 13 of 17 hesitations (the comparison proposed a story, the check
refused it); four should have joined, including two retellings in other
channels. Of 13 new multi-source stories, 11 were accepted, one was rejected
(a channel's hourly roundup joined with one of its items) and one was
unlabeled.

### Follow-up owner review

The original L68 export and its 335-link score remain frozen. An optional
follow-up pair review is scored separately: unrelated pairs must have
different stories, a confirmed duplicate must share a story, and a new-fact
source must share a story and contribute its own material version. A missing
publication is unassessed and fails `--check-followup`. A material version
alone does not prove that every fact or attachment survives rendering.

For a read-only check of a rebuilt private database:

```sh
uv run --locked python scripts/evaluate-l68.py --data PRIVATE_L68_DIR \
  --followup-review PRIVATE_REVIEW_JSON \
  --followup-publications PRIVATE_EXTRA_PUBLICATIONS_JSON \
  --followup-db PRIVATE_REBUILT_DB --check-followup
```

For a new replay, omit `--followup-db`; both private follow-up files remain
required. The replay includes additional captured publications and
`--max-unrelated` also fails if a follow-up pair fails or is unassessed. A
`--cases` filter limits the original cases, not the independent follow-up
pairs. No full copied-database replay has yet verified the subsequent review.

### L73 same-event audit in one report order

All runs use temperature 0 (L123) and the same model cache. The audit asked
both report orders; of 17 owner-labeled hesitations, the first order alone
would have admitted two retellings the owner wanted joined and none of the
13 rejected ones. On the full pilot copy (1,594 publications):

| Audit | Multi-source stories | Result |
|---|---|---|
| Both orders (before) | 51 | the reference |
| First order only | 55 | four good joins, but the six-source GPT-6.3 Astra release split into three stories: a 275-character opinion became the first report and the full announcements failed the audit against it |
| First order when the first report is not shorter, else both | 53 | the release stays whole; three of the four good joins and one new unlabeled join (Claude Duet, 15 and 1552) |

On the L68 replay all three variants matched the baseline (four of five
positive links, no unrelated link, both release controls, follow-up 3 of 4),
except that the first-order variant joined one more correct pair. A prompt
sentence saying a digest differs from one of its items did not change the
model's answer for the Habr digest and its item. A replay run against a
config that lacks archived sources silently skips their comparisons; give
the replay a config in which every archived source is enabled.
