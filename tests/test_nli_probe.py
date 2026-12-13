import runpy
from pathlib import Path


def test_nli_observation_abstains_on_missing_input_and_neutral_answers():
    probe = runpy.run_path(str(Path(__file__).parents[1] / "scripts/evaluate-nli.py"))
    decide = probe["decide"]
    assert decide(None, 0.9) is None
    assert decide((0.01, 0.98, 0.01), 0.9) is None
    assert decide((0.95, 0.04, 0.01), 0.9) is True
    assert decide((0.01, 0.04, 0.95), 0.9) is False


def test_pair_probe_blocks_changed_claims_even_with_perfect_entailment():
    probe = runpy.run_path(str(Path(__file__).parents[1] / "scripts/evaluate-nli.py"))
    decide = probe["pair_decision"]
    yes = (1.0, 0.0, 0.0)
    assert decide("Trains resumed.", "Rail service restarted.", yes, yes) == "repeat"
    assert (
        decide("Trains resumed.", "Rail service restarted.", yes, None) == "undecided"
    )
    for change in (
        "Trains did not resume.",
        "Возобновились 3 рейса.",
        "The agency denied it.",
        "Correction. Trains resumed.",
        "I think trains resumed.",
    ):
        assert decide("Trains resumed.", change, yes, yes) == "undecided"


def test_pair_probe_allows_reordered_same_counts_but_blocks_changes():
    decide = runpy.run_path(str(Path(__file__).parents[1] / "scripts/evaluate-nli.py"))[
        "pair_decision"
    ]
    yes = (1.0, 0.0, 0.0)
    assert decide("Route 4 has 12 stops.", "12 stops on route 4.", yes, yes) == "repeat"
    assert (
        decide("Route 4 has 12 stops.", "13 stops on route 4.", yes, yes) == "undecided"
    )
