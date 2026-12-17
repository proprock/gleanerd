"""Measure cross-language retrieval on the synthetic corpus with a local Ollama encoder."""

import argparse
import json
import math
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path
from sqlite3 import Connection
from tempfile import TemporaryDirectory
from time import monotonic

from gleanerd.config import ComparisonSettings, load_config
from gleanerd.processing.candidates import find_candidates
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
)

_FIXTURE = (
    Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "pilot_quality.json"
)
_CLOCK = datetime(2026, 1, 15, 9, tzinfo=UTC)
_MIN_SIMILARITY = 0.55
_MAX_EXTRA_CANDIDATES = 2


def _ollama(port: int, path: str, data: dict | None = None) -> dict:
    with closing(HTTPConnection("127.0.0.1", port, timeout=60)) as connection:
        if data is None:
            connection.request("GET", path)
        else:
            connection.request(
                "POST",
                path,
                json.dumps(data).encode(),
                {"Content-Type": "application/json"},
            )
        response = connection.getresponse()
        body = json.load(response)
    if response.status != 200:
        raise RuntimeError(f"Ollama {path} returned HTTP {response.status}.")
    return body


def _vectors(
    port: int, model: str, prefix: str, cases: list[dict]
) -> tuple[dict, list[list[float]]]:
    downloaded = _ollama(port, "/api/tags")
    start = monotonic()
    response = _ollama(
        port,
        "/api/embed",
        {
            "model": model,
            "input": [prefix + case["text"] for case in cases],
            "keep_alive": "10s",
            "truncate": False,
        },
    )
    elapsed = monotonic() - start
    loaded = _ollama(port, "/api/ps")
    names = {model, response["model"]}
    memory = next((entry for entry in loaded["models"] if entry["name"] in names), {})
    disk = next((entry for entry in downloaded["models"] if entry["name"] in names), {})
    vectors = response["embeddings"]
    if len(vectors) != len(cases) or not vectors[0]:
        raise RuntimeError(
            "The encoder did not return one nonempty vector per article."
        )
    return {
        "model": response["model"],
        "input_count": len(cases),
        "dimensions": len(vectors[0]),
        "disk_bytes": disk.get("size"),
        "resident_bytes": memory.get("size"),
        "accelerator_bytes": memory.get("size_vram"),
        "wall_seconds": round(elapsed, 3),
        "model_load_seconds": round(response.get("load_duration", 0) / 1e9, 3),
        "total_seconds": round(response.get("total_duration", 0) / 1e9, 3),
    }, vectors


def _remember(db: Connection, publication: Publication, event: str) -> None:
    save_publication(db, publication)
    (item,) = pending_publications(db, limit=1)
    story = Story(event, publication.text, "", 0, 1)
    if not save_processing_result(db, item, story, contribution="original"):
        raise RuntimeError(
            f"Could not seed observed history for {publication.native_id}."
        )


def selective(
    lexical: list[str],
    protected: set[str],
    scores: dict[str, float],
    limit: int,
    *,
    rerank: bool = False,
) -> list[str]:
    """Shadow shortlist only. A protected event keeps the lexical result."""
    if protected:
        return lexical[:limit]
    extras = sorted(
        (k for k, v in scores.items() if v >= _MIN_SIMILARITY and k not in lexical),
        key=lambda k: (-scores[k], k),
    )[:_MAX_EXTRA_CANDIDATES]
    union = lexical + extras
    if rerank:
        union.sort(key=lambda k: -scores[k])
    return union[:limit]


def policy_stats(pairs: list[dict], policy: str) -> dict[str, int]:
    return {
        "recovered": sum(
            r["gold"] in r[policy] and r["gold"] not in r["lexical"] for r in pairs
        ),
        "displaced": sum(
            r["gold"] not in r[policy] and r["gold"] in r["lexical"] for r in pairs
        ),
        "unrelated_added": sum(
            len(set(r[policy]) - set(r["lexical"]) - {r["gold"]}) for r in pairs
        ),
        "extra_calls": sum(bool(r[policy]) and not r["lexical"] for r in pairs),
    }


def _replay(
    database: Path,
    cases: list[dict],
    vectors: list[list[float]],
    settings: ComparisonSettings,
) -> list[dict]:
    results = []
    with closing(open_database(database)) as db:
        save_source(
            db, Source("synthetic", "rss", "https://pilot.example.org/feed.xml")
        )
        for index, case in enumerate(cases):
            now = _CLOCK + timedelta(minutes=index)
            publication = Publication(
                "synthetic",
                case["id"],
                case["text"],
                now,
                original_url=case["link"],
                language=case["language"],
            )
            previous = [
                (number, prior)
                for number, prior in enumerate(cases[:index])
                if now - (_CLOCK + timedelta(minutes=number))
                <= timedelta(hours=settings.lookback_hours)
            ]
            gold = case["event"]
            if case["role"] == "repeat" and any(
                prior["event"] == gold
                and prior["role"] == "original"
                and prior["language"] != case["language"]
                for _, prior in previous
            ):
                matches = find_candidates(db, publication, now=now, settings=settings)
                lexical = [m.story.id for m in matches]
                protected = {m.story.id for m in matches if m.evidence.has_event_anchor}
                by_event: dict[str, float] = {}
                for number, prior in previous:
                    cosine = math.fsum(
                        a * b
                        for a, b in zip(vectors[index], vectors[number], strict=True)
                    )
                    by_event[prior["event"]] = max(
                        by_event.get(prior["event"], -1.0), cosine
                    )
                dense = [
                    event
                    for event in sorted(
                        by_event, key=lambda event: (-by_event[event], event)
                    )
                    if by_event[event] >= _MIN_SIMILARITY and event not in lexical
                ]
                extras = dense[
                    : min(
                        _MAX_EXTRA_CANDIDATES, settings.candidate_limit - len(lexical)
                    )
                ]
                results.append(
                    {
                        "article": case["id"],
                        "gold": gold,
                        "lexical": lexical,
                        "with_encoder": lexical + extras,
                        "selective": selective(
                            lexical, protected, by_event, settings.candidate_limit
                        ),
                        "reranked": selective(
                            lexical,
                            protected,
                            by_event,
                            settings.candidate_limit,
                            rerank=True,
                        ),
                        "gold_similarity": round(by_event[gold], 4),
                        "encoder_extras": {
                            event: round(by_event[event], 4) for event in extras
                        },
                    }
                )
            _remember(db, publication, gold)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(".local/config.toml"))
    parser.add_argument("--encoder", default="embeddinggemma:300m")
    parser.add_argument("--port", type=int, default=11434, help="Loopback Ollama port")
    parser.add_argument("--prefix", default="task: sentence similarity | query: ")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    settings = load_config(args.config).comparison
    cases = json.loads(_FIXTURE.read_text())["publications"]
    encoder, vectors = _vectors(args.port, args.encoder, args.prefix, cases)
    with TemporaryDirectory(prefix="gleanerd-retrieval-") as directory:
        pairs = _replay(
            Path(directory) / "evaluation.sqlite3", cases, vectors, settings
        )
    stats = {
        "encoder": encoder,
        "embedding_prefix": args.prefix,
        "pair_count": len(pairs),
        "lexical_hits": sum(row["gold"] in row["lexical"] for row in pairs),
        "hybrid_hits": sum(row["gold"] in row["with_encoder"] for row in pairs),
        "lexical_unrelated_candidates": sum(
            candidate != row["gold"] for row in pairs for candidate in row["lexical"]
        ),
        "hybrid_unrelated_candidates": sum(
            candidate != row["gold"]
            for row in pairs
            for candidate in row["with_encoder"]
        ),
        "shortlist_limit": settings.candidate_limit,
        "extra_candidates_limit": _MAX_EXTRA_CANDIDATES,
        "minimum_cosine": _MIN_SIMILARITY,
        "policies": {
            name: policy_stats(pairs, name)
            for name in ("with_encoder", "selective", "reranked")
        },
        "pairs": pairs,
    }
    args.output.write_text(json.dumps(stats, indent=2) + "\n")
    print(json.dumps({key: value for key, value in stats.items() if key != "pairs"}))


if __name__ == "__main__":
    main()
