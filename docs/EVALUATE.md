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

| `scripts/evaluate-repeat-rules.py` | Checks the deterministic repeat rules (literal repeat, forward, same-channel split) on every pair of a database copy and lists pairs that disagree with its stories. | No |
| `scripts/evaluate-reactions.py` | Counts the owner's reactions on a pilot database copy by topic, selection rule and source (trash posts by rejection reason), each story once by its latest reaction, test posts apart. `--labels FILE` lists reactions that contradict explicit labels. Also prints a routine report for 🥱 marks against the `routine_front` criterion. | No |
| `scripts/evaluate-candidate-ages.py` | Counts how old the stories were that live processing submitted to the model or joined (`candidate_ages`), by role and window (<24h, 1-3d, 3-7d, >7d), by retrieval and by publication time. | No |
| `scripts/label-candidates.py` | Lists recent unlabeled story versions whose topic a second method decides differently (embedding against a chat request, and back; ignore against the topic choice), with the owner's reactions, recorded ignore matches and applicable criterion answer options, for the assistant to prepare a labeling questionnaire. Run it on a database copy. | Yes |
| `scripts/replay-database.py` | Replays a private database copy, or a continuous `--since`/`--until` slice of it, through grouping. | Yes |
| `scripts/model_cache.py` | `--model-cache PATH` for both replays: answers identical model requests from a local file. | — |

`scripts/sign-in-telegram.py` is an operational helper, not evaluation.

## Verification tiers

Check a hypothesis at the cheapest tier that can refute it, and widen only
when it survives:

1. **Static, no model.** A deterministic rule is checked on every pair of the
   largest database copy with `evaluate-repeat-rules.py` (about a minute for
   1,600 publications).
2. **Development slice with the cache.** A model or prompt change is checked
   on the L68 replay, or on a continuous time slice of a database copy, with
   `--model-cache`. Only requests the change alters reach the model, so a
   rule change replays in minutes. Accept an improvement, revert a regression.
   Never sample publications at random: grouping compares each one with the
   preceding week, and a sample loses that history.
3. **Full replay at the finish.** The whole database copy, without the cache
   or with a fresh one, measures quality and processing time before an owner
   review or a release. Cached runs report `model_cache_hits` and
   `model_cache_misses`; their elapsed time is not processing time.

The cache keys the exact request (endpoint, model, instructions, data, token
limit). A prompt or model change therefore misses the cache by itself. Keep
one cache file per model and delete it when the model's serving settings
change.

## Grouping diagnostics

`gleanerd.processing.diagnostics` records opt-in grouping events: retrieved
candidates, the authorized shortlist, model proposals, fast matches,
failures and saved assignments. Only `evaluate-l68.py --diagnostics` turns it
on. Events contain identifiers but no publication text or raw model output.
Ordinary cycles do not record them.

Cycle metrics (`gleanerd.metrics`) append operational stage timings and
counters to `.local/logs/processing-metrics.jsonl` at the end of each regular cycle (see
[PILOT.md](PILOT.md#inspect-processing-milestones)). They carry no experiment
diagnostics; scripts measure their own outcomes from replay results.

A replay compares only sources the config enables. After folders change, a
source of the archived data may be disabled and its posts are never sent to
the model, which makes a replay look cleaner than it is. Run replays with a
config copy in which every archived source is enabled (`processing = "local"`).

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
