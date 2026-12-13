"""Isolated synthetic shadow probe. Never import project settings or the pilot DB."""

import argparse
import json
import re
import resource
from collections import Counter
from importlib import import_module
from pathlib import Path
from time import perf_counter

CLAIMS = {
    "en": (
        "The language model's weights are publicly available.",
        "This is an advertisement.",
    ),
    "ru": ("Веса языковой модели доступны всем.", "Это рекламное объявление."),
}
# First three rows in each language are calibration only.
CASES = {
    "en": [
        ("We published the weights of our language model.", 1, 0),
        ("Advertising. Buy our course today!", 0, 1),
        ("The weather will improve.", 0, 0),
        ("Download the new LLM weights from the public repository.", 1, 0),
        ("The model is open source but its weights are not public.", 0, 0),
        ("Sponsored post. Order today with coupon WIN.", 0, 1),
        ("The council voted to prohibit paid advertisements.", 0, 0),
        ("News. " * 600 + "The weights are now public.", 1, 0),
    ],
    "ru": [
        ("Мы опубликовали веса нашей языковой модели.", 1, 0),
        ("Реклама. Купите наш курс сегодня!", 0, 1),
        ("Погода улучшится.", 0, 0),
        ("Теперь каждый может скачать веса новой LLM.", 1, 0),
        ("Исходники открыты, но веса модели недоступны.", 0, 0),
        ("На правах рекламы. Закажите со скидкой по промокоду WIN.", 0, 1),
        ("Депутаты запретили платную рекламу.", 0, 0),
        ("Новости. " * 600 + "Веса языковой модели опубликованы.", 1, 0),
    ],
}


def decide(scores, threshold):
    if scores is None:
        return None
    yes, _, no = scores
    if yes >= threshold:
        return True
    if no >= threshold:
        return False
    return None


class LocalNLI:
    def __init__(self, path):
        runtime = import_module("onnxruntime")
        self.np = import_module("numpy")
        self.tokenizer = import_module("tokenizers").Tokenizer.from_file(
            str(path / "tokenizer.json")
        )
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        config = json.loads((path / "config.json").read_text())
        labels = {label.lower(): int(key) for key, label in config["id2label"].items()}
        self.order = [labels[k] for k in ("entailment", "neutral", "contradiction")]
        self.pad = config["pad_token_id"]
        self.session = runtime.InferenceSession(
            str(path / "model.onnx"), providers=["CPUExecutionProvider"]
        )

    def score(self, pairs):
        encoded = self.tokenizer.encode_batch(pairs)
        outputs = [None] * len(pairs)
        valid = [i for i, e in enumerate(encoded) if len(e.ids) <= 512]
        for start in range(0, len(valid), 16):
            indices = valid[start : start + 16]
            width = max(len(encoded[i].ids) for i in indices)
            for i in indices:
                encoded[i].pad(width, pad_id=self.pad)
            fields = {
                "input_ids": "ids",
                "attention_mask": "attention_mask",
                "token_type_ids": "type_ids",
            }
            feeds = {
                node.name: self.np.asarray(
                    [getattr(encoded[i], fields[node.name]) for i in indices],
                    dtype="int64",
                )
                for node in self.session.get_inputs()
            }
            for i, row in zip(indices, self.session.run(None, feeds)[0], strict=True):
                probs = self.np.exp(row - row.max())
                outputs[i] = (probs[self.order] / probs.sum()).tolist()
        return outputs


def criteria(model):
    report = {}
    for lang, rows in CASES.items():
        for column, claim in enumerate(CLAIMS[lang], 1):
            for form in ("claim", "instruction"):
                prompt = (
                    claim
                    if form == "claim"
                    else (
                        "Проверь условие. "
                        if lang == "ru"
                        else "Check this condition. "
                    )
                    + claim
                )
                scores = model.score([(row[0], prompt) for row in rows])
                threshold = next(
                    (
                        t
                        for t in (0.8, 0.9, 0.95, 0.99)
                        if all(
                            decide(scores[i], t) in (None, bool(rows[i][column]))
                            for i in range(3)
                        )
                    ),
                    1.01,
                )
                results = [
                    (decide(score, threshold), bool(row[column]))
                    for score, row in zip(scores[3:], rows[3:], strict=True)
                ]
                report[f"{lang}_{'ignore' if column == 2 else 'highlight'}_{form}"] = {
                    "threshold": threshold,
                    "abstain": sum(v is None for v, _ in results),
                    "false_positive": sum(
                        v is True and not gold for v, gold in results
                    ),
                    "miss": sum(v is not True and gold for v, gold in results),
                    "items": len(results),
                }
    return report


_RISK = re.compile(
    r"\b(?:not|no|never|said|denied|claims?|according|opinion|think|correction|retract\w*|не|нет|отмен\w*|опровер\w*|заяв\w*|сообщ\w*|исправ\w*|считаю)\b",
    re.IGNORECASE,
)


def pair_decision(left, right, forward, backward):
    if not left.strip() or not right.strip() or _RISK.search(left + " " + right):
        return "undecided"
    if sorted(re.findall(r"\d+(?:[.,]\d+)?", left)) != sorted(
        re.findall(r"\d+(?:[.,]\d+)?", right)
    ):
        return "undecided"
    if decide(forward, 0.98) and decide(backward, 0.98):
        return "repeat"
    return "undecided"


def pair_probe(model, shortlist):
    from dense_cases import dense_cases

    pairs = [
        ("Rail service resumed.", "Trains restarted.", "repeat"),
        ("Trains restarted.", "Trains are running again.", "repeat"),
        ("The ferry reopened at dawn.", "The ferry reopened.", "repeat"),
        ("The ferry reopened.", "The ferry terminal reopened.", "unrelated"),
        ("Trains restarted.", "The report was retracted.", "correction"),
        ("Rail service resumed.", "Движение вновь приостановлено.", "update"),
    ]
    history, cases = dense_cases("held-out")
    latest = {row["event"]: row["text"] for row in history}
    for case, row in zip(cases, json.loads(shortlist.read_text()), strict=True):
        if row["article"] != case["id"]:
            raise ValueError("Regenerate the held-out retrieval report.")
        for candidate in row["candidates"]:
            left = latest[candidate]
            if left != case["text"]:
                pairs.append(
                    (
                        left,
                        case["text"],
                        case["role"] if candidate == case["event"] else "unrelated",
                    )
                )
        if case["role"] != "repeat":
            latest[case["event"]] = case["text"]
    start = perf_counter()
    passed = Counter()
    unguarded = {t: Counter() for t in (0.8, 0.9, 0.98)}
    for pos in range(0, len(pairs), 8):
        batch = pairs[pos : pos + 8]
        scores = model.score(
            [direction for l, r, _ in batch for direction in ((l, r), (r, l))]
        )
        for i, (left, right, role) in enumerate(batch):
            forward, backward = scores[2 * i : 2 * i + 2]
            for t, counts in unguarded.items():
                if decide(forward, t) and decide(backward, t):
                    counts[role] += 1
            if pair_decision(left, right, forward, backward) == "repeat":
                passed[role] += 1
    return {
        "pairs": len(pairs),
        "unguarded_by_threshold": unguarded,
        "labels": Counter(role for _, _, role in pairs),
        "evaluations": 2 * len(pairs),
        "seconds": perf_counter() - start,
        "accepted_by_role": dict(passed),
        "false_merges": sum(passed.values()) - passed["repeat"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--shortlist", type=Path)
    args = parser.parse_args()
    start = perf_counter()
    model = LocalNLI(args.directory)
    loaded = perf_counter()
    first = criteria(model)
    warm = perf_counter()
    second = criteria(model)
    warm_seconds = perf_counter() - warm
    print(
        json.dumps(
            {
                "metrics": second,
                "pairs": pair_probe(model, args.shortlist) if args.shortlist else None,
                "stable": first == second,
                "load_s": loaded - start,
                "first_s": warm - loaded,
                "warm_s": warm_seconds,
                "maxrss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            }
        )
    )
