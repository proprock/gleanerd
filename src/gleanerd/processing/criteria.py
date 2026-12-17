import json
from hashlib import sha256
from sqlite3 import Connection

from gleanerd.config import Config, ProcessingPermission, source_processing
from gleanerd.model import (
    SOURCE_TEXT_LIMIT,
    ModelClient,
    ModelError,
    ModelSource,
    observe_model,
)
from gleanerd.signatures import Signatures
from gleanerd.storage import (
    CriterionEvaluation,
    PendingPublication,
    read_criterion_evaluation,
    save_criterion_evaluation,
    story_publications,
)

_RULE_REVISION = 1


def evaluate_criteria(
    db: Connection,
    config: Config,
    client: ModelClient,
    item: PendingPublication,
    *,
    shared: dict[tuple[str, str], CriterionEvaluation] | None = None,
    signatures: Signatures | None = None,
) -> CriterionEvaluation | None:
    """Evaluate a publication's bound criteria with one cached model request.

    The source's signature lines, such as "subscribe to my channel" footers,
    are left out: they made the advertising criterion match news (L49).
    """
    publication = item.publication
    if not publication.text.strip():
        return None
    if len(publication.text) > SOURCE_TEXT_LIMIT:
        return None
    details = _criteria_request(config, client, publication.source_id)
    if details is None:
        return None
    permission, prompts, rules_key = details
    bindings = config.source_criteria[publication.source_id]
    copy_key = (rules_key, publication.text)
    if cached := read_criterion_evaluation(db, item, rules_key):
        if shared is not None:
            shared[copy_key] = cached
        return cached

    if shared is not None and (copy := shared.get(copy_key)) is not None:
        save_criterion_evaluation(db, item, rules_key, copy)
        return read_criterion_evaluation(db, item, rules_key)

    text = (signatures or Signatures(db)).strip(publication.source_id, publication.text)
    source = ModelSource(item.id, text, permission)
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


def story_is_ignored(
    db: Connection, config: Config, client: ModelClient, story_id: str
) -> bool:
    """Whether every publication of the story matched an ignore criterion.

    Applied after comparison, so an ignored post that joins or starts a story
    is judged with the rest of it (L116). A publication without a decision,
    such as one from a source without criteria, keeps the story.
    """
    publications = list(story_publications(db, story_id, processed_only=True))
    return bool(publications) and all(
        (evaluation := evaluate_criteria(db, config, client, item)) is not None
        and evaluation.decision == "ignore"
        for item, _ in publications
    )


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
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return permission, prompts, sha256(version.encode()).hexdigest()
