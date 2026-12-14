"""Measure excerpt choices on labeled synthetic inputs without opening the pilot DB."""

import argparse
import json
from dataclasses import replace
from pathlib import Path
from statistics import median
from time import monotonic

from gleanerd.config import load_config
from gleanerd.digest import prepare_announcement
from gleanerd.metrics import observe_cycle
from gleanerd.model import configured_model
from gleanerd.storage import StoryUpdate


def run(config, client, cases, *, review=False):
    results = []
    excerpts = []
    failures = 0
    with observe_cycle(emit=False) as stages:
        for i, (lang, needle, text) in enumerate(cases, 1):
            start = monotonic()
            update = StoryUpdate(str(i), 1, 1000 + i, text, "original", "synthetic")
            excerpt = prepare_announcement(config, client, update)
            elapsed = monotonic() - start
            if len(excerpt) > 280 or excerpt.removesuffix("…") not in text:
                raise ValueError(f"Unsupported excerpt for synthetic case {i}")
            results.append((i, lang, needle in excerpt, elapsed))
            if review:
                stage = stages.get("model_excerpt")
                count = sum(stage.failures.values()) if stage else 0
                excerpts.append(
                    {
                        "case": i,
                        "hit": needle in excerpt,
                        "failed": count > failures,
                        "text": excerpt,
                    }
                )
                failures = count
    model = stages.get("model_excerpt")
    return {
        **({"review": excerpts} if review else {}),
        "first_s": round(results[0][-1], 2),
        "later_median_s": round(median(r[-1] for r in results[1:]), 2),
        "total_s": round(sum(r[-1] for r in results), 2),
        "misses": [i for i, _, hit, _ in results if not hit],
        "failures": dict(model.failures) if model else {},
        "prompt_tokens": model.details["prompt_tokens"] if model else 0,
        "completion_tokens": model.details["completion_tokens"] if model else 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(".local/config.toml"))
    parser.add_argument("--model")
    samples = parser.add_mutually_exclusive_group()
    samples.add_argument(
        "--context", action="store_true", help="Use the L54 context cases."
    )
    samples.add_argument(
        "--holdout", action="store_true", help="Use the longer L53 cases."
    )
    parser.add_argument(
        "--review", action="store_true", help="Include synthetic excerpts."
    )
    parser.add_argument(
        "--mode", choices=("excerpt", "summary", "lead"), default="excerpt"
    )
    args = parser.parse_args()
    base = load_config(args.config)
    config = replace(
        base,
        sources={"synthetic": {"processing": "local"}},
        announcement_mode=args.mode,
        announcement_max_chars=280,
        model={**base.model, "name": args.model} if args.model else base.model,
    )
    client = configured_model(config) if args.mode != "lead" else None
    if args.mode != "lead" and (not client or not client.settings.local):
        parser.error("Use a configured loopback model.")
    fixture = "excerpt_holdout.json" if args.holdout else "excerpt_cases.json"
    if args.context:
        fixture = "excerpt_context.json"
    path = Path(__file__).resolve().parents[1] / "tests/fixtures" / fixture
    cases = json.loads(path.read_text())
    report = run(config, client, cases, review=args.review)
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
