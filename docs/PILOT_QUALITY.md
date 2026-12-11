# Pilot grouping and filtering evaluation

The [synthetic corpus](../tests/fixtures/pilot_quality.json) contains 18
publications across nine events, including seven repeats, five cross-language
pairs, two corrections and two advertisements. The titles, links and article
bodies are fictitious. Phase 1 establishes what the reader would already have
seen. Phase 2 introduces both corrections and the pricing exception.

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
