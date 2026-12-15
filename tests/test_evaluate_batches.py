import runpy
from pathlib import Path

import pytest

probe = runpy.run_path(str(Path(__file__).parents[1] / "scripts/evaluate-batches.py"))


@pytest.mark.parametrize("bad", [None, ["unknown"], ["promo", "promo"], "promo"])
def test_bad_row_leaves_only_that_item_for_fallback(bad):
    parsed = probe["parse"]({"answers": {"1": bad, "2": ["promo"]}}, 2, False)
    assert parsed == {2: (("promo",), None)}


def test_foreign_references_reject_the_batch():
    assert not probe["parse"]({"answers": {"1": [], "7": ["promo"]}}, 2, False)


def test_combined_answers_check_route_and_criteria_separately():
    parsed = probe["parse"](
        {"answers": {"1": [["weights"], "tech"], "2": [[], "foreign"]}}, 2, True
    )
    assert parsed == {1: (("weights",), "tech")}


def test_route_error_preserves_valid_criteria():
    class Client:
        def match_criteria(self, source, rules):
            return ("weights",), False

        def choose_topic(self, *args):
            raise probe["ModelError"]("bad route")

    source = probe["ModelSource"](1, "A release.", "local")
    assert probe["_one"](Client(), source, probe["RULES"], True) == (
        ("weights",),
        "invalid",
    )


def test_held_out_checks_respect_permissions_scopes_and_fallback_ids():
    from types import SimpleNamespace

    from gleanerd.model import ModelSource

    class Client:
        settings = SimpleNamespace(local=True)

        def allows(self, permission):
            return permission == "local"

        def _complete(self, stage, prompt, data):
            assert data["publications"] == {"1": "one", "2": "two"}
            assert set(data["criteria"]) == {"weights"}
            return {"answers": {"1": ["weights"], "2": ["promo"]}}

        def match_criteria(self, source, rules):
            assert source.id == 32
            assert set(rules) == {"weights"}
            return (), False

    items = [
        (ModelSource(30, "private", "disabled"), ("weights",), ()),
        (ModelSource(31, "one", "local"), ("weights",), ("weights",)),
        (ModelSource(32, "two", "local"), ("weights",), ()),
        (ModelSource(33, "unbound", "local"), (), ()),
    ]
    results, stats = probe["held_out"](Client(), items, 10)
    assert results == {31: ("weights",), 32: ()}
    assert stats["fallback"] == 1


class _RecordingClient:
    def __init__(self):
        from types import SimpleNamespace

        self.settings = SimpleNamespace(local=True)
        self.batches = []
        self.singles = []

    def allows(self, permission):
        return permission in {"local", "remote"}

    def _complete(self, stage, prompt, data):
        texts = data["publications"]
        self.batches.append((data["criteria"], tuple(texts.values())))
        return {"answers": {key: [] for key in texts}}

    def match_criteria(self, source, rules):
        self.singles.append((rules, source.text))
        return (), False


def _item(number, text, permission="local", name="weights"):
    return probe["ModelSource"](number, text, permission), (name,), ()


def test_custom_rules_are_scoped_for_batches_and_singles():
    client = _RecordingClient()
    items = [_item(1, "one"), _item(2, "two", name="promo"), _item(3, "three")]
    rules = {"weights": "Only public releases.", "promo": "Only sponsored posts."}
    probe["held_out"](client, items, 10, rules=rules)
    assert client.batches == [({"weights": rules["weights"]}, ("one", "three"))]
    assert client.singles == [({"promo": rules["promo"]}, "two")]


def test_authorized_permissions_still_have_distinct_batches():
    client = _RecordingClient()
    items = [
        _item(1, "one"),
        _item(2, "two", "remote"),
        _item(3, "three"),
        _item(4, "four", "remote"),
    ]
    probe["held_out"](client, items, 10)
    assert {texts for _, texts in client.batches} == {("one", "three"), ("two", "four")}


def test_byte_limit_counts_utf8_and_keeps_oversize_single_out_of_retries():
    client = _RecordingClient()
    items = [
        _item(i, text) for i, text in enumerate(("яя", "яя", "я", "я", "яяяяя"), 1)
    ]
    results, stats = probe["held_out"](client, items, 10, byte_limit=8)
    assert set(results) == {1, 2, 3, 4, 5}
    assert [texts for _, texts in client.batches] == [("яя", "яя"), ("я", "я")]
    assert [text for _, text in client.singles] == ["яяяяя"]
    assert stats["fallback"] == 0


def test_duplicate_eligible_ids_across_scopes_fail_before_io():
    client = _RecordingClient()
    items = [_item(1, "one"), _item(2, "two"), _item(1, "three", name="promo")]
    with pytest.raises(ValueError):
        probe["held_out"](client, items, 10)
    assert not client.batches and not client.singles


def test_action_metrics_distinguish_missed_highlights_from_false_ignores():
    expected = {
        1: ("promo", "weights"),
        2: ("promo",),
        3: (),
        4: ("weights",),
        5: ("promo",),
    }
    results = {1: ("promo",), 2: (), 3: ("weights",), 4: None, 5: ("promo",)}
    report = probe["action_metrics"](expected, results)
    assert report["false_ignores"] == [1]
    assert report["missed_highlights"] == [1, 4]
    assert report["false_highlights"] == [3]
    assert report["missed_ignores"] == [2]
    assert report["uncertain"] == 1


def test_cycle_controls_use_distinct_ids_and_all_three_scopes():
    items = probe["_cycle_items"]()
    assert len({s.id for s, _, _ in items}) == len(items) == 22
    assert {frozenset(names) for _, names, _ in items} == {
        frozenset({"promo"}),
        frozenset({"weights"}),
        frozenset({"weights", "promo"}),
    }


def test_cycle_experiment_isolated_with_partial_fallback(capsys, tmp_path, monkeypatch):
    import json

    from gleanerd.config import Config
    from gleanerd.model import ModelClient, ModelDecision, ModelSettings

    class Client(ModelClient):
        def _complete(self, stage, instructions, data, **kwargs):
            assert set(data["criteria"]) <= {
                "priority_open_weight_models",
                "commercial_promotion",
            }
            if stage == "model_batch":
                return {
                    "answers": {key: [] for key in data["publications"] if key != "1"}
                }
            assert stage == "model_criteria"
            return {"matched": [], "uncertain": False}

        def compare(self, incoming, candidates, **kwargs):
            return ModelDecision("unrelated", None, (incoming.id,))

        def choose_topic(self, source, topics):
            return next(iter(topics)), "Selected"

    monkeypatch.chdir(tmp_path)
    pilot = Config(
        topics={"sample": {"keywords": ["technology"]}},
        criteria={
            "priority_open_weight_models": "weights",
            "commercial_promotion": "ads",
        },
    )
    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fake"))
    probe["_cycle_probe"](client, pilot)
    single, batch = map(json.loads, capsys.readouterr().out.splitlines())
    assert single["fallback"] == 0 and batch["fallback"] == 4
    assert single["pending"] == batch["pending"] == 0
    assert single["accepted_ids"] == batch["accepted_ids"]
    assert (
        single["missed_highlights"]
        == batch["missed_highlights"]
        == [1, 4, 9, 13, 14, 21]
    )
    assert not list(tmp_path.iterdir())


def _promotion_probe(cases, predictions, *, exclude=()):
    from gleanerd.config import Config
    from gleanerd.model import ModelClient, ModelError, ModelSettings

    seen = []

    class Client(ModelClient):
        def match_criteria(self, source, criteria):
            seen.append((source.id, source.text))
            return predictions[source.text], False

        def choose_topic(self, source, topics):
            if "technology" in source.text.casefold():
                return next(iter(topics)), "Technology."
            raise ModelError("Synthetic routing failure")

        def _complete(self, stage, instructions, data, **kwargs):
            raise AssertionError(f"Unexpected inference at {stage}")

    config = Config(
        topics={"tech": {"keywords": ["technology"]}},
        interests={"exclude": list(exclude)},
        criteria={
            "priority_open_weight_models": "Public weights.",
            "commercial_promotion": "Explicit promotion.",
        },
    )
    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    report = probe["promotion_report"](client, config, cases)
    assert seen == [(1, text) for _, text in cases]
    return report


def test_promotion_report_separates_news_ads_and_simultaneous_highlights():
    news = "Browser technology update fixes a crash and improves advertising controls."
    ad = "Technology course. Buy today for half price."
    both = "Technology advertising partner offers public model weights and a discount."
    report = _promotion_probe(
        [("normal", news), ("ignore", ad), ("highlight", both)],
        {
            news: (),
            ad: ("commercial_promotion",),
            both: ("commercial_promotion", "priority_open_weight_models"),
        },
    )
    for metric in (
        "false_ignores",
        "missed_ignores",
        "missed_highlights",
        "false_highlights",
        "missing_entries",
        "unwanted_entries",
        "pending",
    ):
        assert report[metric] == []


def test_promotion_report_distinguishes_profile_exclusion_from_false_ignore():
    text = "Browser technology update fixes a crash and improves advertising controls."
    report = _promotion_probe([("normal", text)], {text: ()}, exclude=("advertising",))
    assert report["false_ignores"] == []
    assert report["missing_entries"] == [1]
    assert report["pending"] == []


def test_promotion_report_measures_action_errors_and_preview_separately():
    release = "Technology release with public model weights."
    ad = "Technology course. Buy our subscription now."
    report = _promotion_probe(
        [("highlight", release), ("ignore", ad)],
        {release: ("commercial_promotion",), ad: ("priority_open_weight_models",)},
    )
    assert report["false_ignores"] == report["missed_highlights"] == [1]
    assert report["missed_ignores"] == report["false_highlights"] == [2]
    assert report["missing_entries"] == [1]
    assert report["unwanted_entries"] == [2]
    assert report["pending"] == []


def test_promotion_report_counts_a_deferred_topic_as_pending():
    text = "A browser update fixes tab recovery and adds ad controls."
    report = _promotion_probe([("normal", text)], {text: ()})
    assert report["pending"] == [1]
    assert report["missing_entries"] == [1]
    assert report["false_ignores"] == []


def test_ad_industry_news_is_not_an_expected_entry_or_a_sales_pitch():
    text = "Advertising industry spending rose in the last quarter."
    report = _promotion_probe(
        [("off_topic", text)], {text: ()}, exclude=("advertising",)
    )
    assert not report["missing_entries"]
    assert not report["missed_ignores"]
    assert not report["unwanted_entries"]
