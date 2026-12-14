# Evaluation infrastructure (temporary)

> Development only. This infrastructure exists while grouping and selection
> quality is still being tuned. It is not part of the product contract and may
> be removed once the pilot reaches its quality target. Scripts may import
> internal functions; changing those internals may require updating a script.

None of these tools sends Telegram messages. Private inputs and reports stay
under `.local/` and out of version control.

## Scripts

| Script | Purpose | Needs a local model |
|---|---|---|
| `scripts/dense_cases.py` | Generates synthetic bilingual workloads with a labeled prior week. Used by `evaluate-pilot.py --dense`. | No |
| `scripts/evaluate-pilot.py` | Replays the synthetic pilot corpus through processing and selection in a temporary database. | Yes |
| `scripts/evaluate-batches.py` | Measures isolated selection and criteria batching experiments (`--cycle` for mixed scopes). | Yes |
| `scripts/evaluate-excerpts.py` | Measures announcement excerpt choices on labeled synthetic inputs. | Yes |
| `scripts/evaluate-retrieval.py` | Measures cross-language candidate retrieval with a local encoder. | Yes (encoder) |
| `scripts/evaluate-nli.py` | Isolated shadow probe of a small entailment model for criteria. | Yes (NLI runtime) |
| `scripts/evaluate-l68.py` | Replays the private owner-labeled L68 Telegram exports. `--diagnostics` adds grouping events to the report. `--save-db PATH` keeps the replayed database for a test export to the owner's review channel. | Yes |

`scripts/sign-in-telegram.py` is an operational helper, not evaluation.

## Grouping diagnostics

`gleanerd.processing.diagnostics` records opt-in grouping events: retrieved
candidates, the authorized shortlist, model proposals, fast matches,
failures and saved assignments. Only `evaluate-l68.py --diagnostics` turns it
on. Events contain identifiers but no publication text or raw model output.
Ordinary cycles do not record them.

Cycle metrics (`gleanerd.metrics`) print operational stage timings and
counters at the end of each regular cycle (see
[PILOT.md](PILOT.md#inspect-processing-milestones)). They carry no experiment
diagnostics; scripts measure their own outcomes from replay results.

## Private regression tests

```sh
uv run --locked pytest --l68-data .local/l68
```

The directory holds the frozen export, original publications, owner labels,
release originals and `historical-context.json`. Its parent directory
supplies `config.toml` with the local model. Without the option these tests
are skipped.

## Results

Recorded measurements and experiment conclusions live in
[PILOT_QUALITY.md](PILOT_QUALITY.md).
