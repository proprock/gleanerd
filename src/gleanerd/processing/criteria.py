import json
import re
from hashlib import sha256
from sqlite3 import Connection

from gleanerd.config import Config, ProcessingPermission, source_processing
from gleanerd.metrics import detail
from gleanerd.model import (
    SOURCE_TEXT_LIMIT,
    ModelClient,
    ModelError,
    ModelSource,
    observe_model,
)
from gleanerd.storage import (
    CriterionEvaluation,
    PendingPublication,
    read_criterion_evaluation,
    save_criterion_evaluation,
    story_publications,
)

_RULE_REVISION = 1

_ERID = re.compile(r"\b(?ai:erid)[ \t\u00a0]*:[ \t\u00a0]*[A-Za-z0-9]+(?![\w-])")
_ERID_REVIEW = re.compile(
    r"\b(?:correction|corrected|disput\w*|denied|denies|retract\w*|"
    r"исправлени\w*|поправк\w*|уточнени\w*|опроверг\w*|оспорил\w*|"
    r"open[- ]weight|weights|вес(?:а|ов|ами|ам|ах))\b",
    re.IGNORECASE,
)


def has_erid_marker(text: str) -> bool:
    """Leave examples and potentially substantive releases for normal evaluation."""
    match = _ERID.search(text)
    if not match or _ERID_REVIEW.search(text):
        return False
    prefix = text[: match.start()].rstrip()
    return not re.search(
        r"(?:\b(?:пример|например|example|sample)\s*[:—-]?|[«“„\"'\x60>])$",
        prefix,
        re.IGNORECASE,
    )


def erid_match(config: Config, item: PendingPublication) -> str | None:
    name = config.erid_criterion
    publication = item.publication
    if (
        name
        and config.source_criteria.get(publication.source_id, {}).get(name) == "ignore"
        and item.revision == 1
        and not publication.forward_reference
        and has_erid_marker(publication.text)
    ):
        return name
    return None


def evaluate_criteria(
    db: Connection,
    config: Config,
    client: ModelClient,
    item: PendingPublication,
    *,
    shared: dict[tuple[str, str], CriterionEvaluation] | None = None,
) -> CriterionEvaluation | None:
    """Evaluate a publication locally, checking explicit ad markers first."""
    publication = item.publication
    if not publication.text.strip():
        return None
    marker = erid_match(config, item)
    if not marker and len(publication.text) > SOURCE_TEXT_LIMIT:
        detail(
            "early_criteria" if shared is not None else "profile_selection",
            incomplete=1,
        )
        return None
    details = _criteria_request(config, client, publication.source_id)
    if details is None:
        return None
    permission, prompts, rules_key = details
    bindings = config.source_criteria[publication.source_id]
    copy_key = (rules_key, publication.text)
    if cached := read_criterion_evaluation(db, item, rules_key):
        detail(
            "early_criteria" if shared is not None else "profile_selection",
            criteria_cache_hits=1,
        )
        if shared is not None and not marker:
            shared[copy_key] = cached
        return cached
    if marker:
        detail(
            "early_criteria" if shared is not None else "profile_selection",
            erid_matches=1,
        )
        evaluation = CriterionEvaluation("ignore", (marker,))
        save_criterion_evaluation(db, item, rules_key, evaluation)
        return read_criterion_evaluation(db, item, rules_key)

    if shared is not None and (copy := shared.get(copy_key)) is not None:
        detail("early_criteria", shared_hits=1)
        save_criterion_evaluation(db, item, rules_key, copy)
        return read_criterion_evaluation(db, item, rules_key)

    source = ModelSource(item.id, publication.text, permission)
    try:
        with observe_model("model_criteria"):
            matched, uncertain = client.match_criteria(source, prompts)
    except ModelError:
        return None
    if uncertain:
        evaluation = CriterionEvaluation("uncertain", matched)
    elif any(bindings[name] == "highlight" for name in matched):
        evaluation = CriterionEvaluation("highlight", matched)
    elif matched:
        evaluation = CriterionEvaluation("ignore", matched)
    else:
        evaluation = CriterionEvaluation("normal", matched)
    save_criterion_evaluation(db, item, rules_key, evaluation)
    stored = read_criterion_evaluation(db, item, rules_key)
    if shared is not None and stored is not None:
        shared[copy_key] = stored
    return stored


def active_criteria_keys(config: Config, client: ModelClient) -> dict[str, str]:
    if config.criteria_mode != "apply":
        return {}
    return {
        source: details[2]
        for source in config.source_criteria
        if (details := _criteria_request(config, client, source)) is not None
    }


def story_has_highlight(
    db: Connection, config: Config, client: ModelClient, story_id: str
) -> bool:
    for item, _ in story_publications(
        db, story_id, processed_only=True, unshown_only=True
    ):
        bindings = config.source_criteria.get(item.publication.source_id, {})
        if "highlight" in bindings.values():
            evaluation = evaluate_criteria(db, config, client, item)
            if evaluation is not None and evaluation.decision == "highlight":
                return True
    return False


def _criteria_request(
    config: Config, client: ModelClient, source_id: str
) -> tuple[ProcessingPermission, dict[str, str], str] | None:
    bindings = config.source_criteria.get(source_id)
    if not bindings or not client.settings.local:
        return None
    permission = source_processing(config, source_id)
    if not client.allows(permission):
        return None
    prompts = {name: config.criteria[name] for name in sorted(bindings)}
    version = json.dumps(
        {
            "revision": _RULE_REVISION,
            "model": client.settings.name,
            "endpoint": client.settings.endpoint,
            "bindings": bindings,
            "prompts": prompts,
            **(
                {"erid": config.erid_criterion}
                if config.erid_criterion
                and bindings.get(config.erid_criterion) == "ignore"
                else {}
            ),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return permission, prompts, sha256(version.encode()).hexdigest()
