# Pilot grouping and filtering evaluation

The initial [synthetic corpus](../tests/fixtures/pilot_quality.json) consisted
of 18 publications across nine events, including seven repeats, five
cross-language pairs, two corrections and two advertisements. The titles, links and article
bodies are fictitious. Phase 1 establishes what the reader would already have
seen. Phase 2 introduces both corrections and the pricing exception. The
later notice-grouping cases occupy phases 3 through 5.

Replay the corpus against the configured loopback model:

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

On the M1, the baseline (`48340df`) and the compact comparison each replayed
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

On the M1, the baseline (`e3ca61a`) and the notice-grouping change replayed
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
./.venv/bin/python scripts/evaluate-pilot.py --mode pipeline   --output .local/stream-baseline.json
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
