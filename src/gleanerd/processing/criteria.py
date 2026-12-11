import json
from hashlib import sha256
from sqlite3 import Connection

from gleanerd.config import Config, source_processing
from gleanerd.model import ModelClient, ModelError, ModelSource, observe_model
from gleanerd.storage import (
    CriterionEvaluation,
    PendingPublication,
    read_criterion_evaluation,
    save_criterion_evaluation,
)

_RULE_REVISION = 1


def evaluate_criteria(
    db: Connection,
    config: Config,
    client: ModelClient,
    item: PendingPublication,
    *,
    shared: dict[tuple[str, str], CriterionEvaluation] | None = None,
) -> CriterionEvaluation | None:
    """Evaluate the current publication revision using only the local model."""
    publication = item.publication
    bindings = config.source_criteria.get(publication.source_id)
    if not bindings or not client.settings.local:
        return None
    permission = source_processing(config, publication.source_id)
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
    rules_key = sha256(version.encode()).hexdigest()
    copy_key = (rules_key, publication.text)
    if cached := read_criterion_evaluation(db, item, rules_key):
        if shared is not None:
            shared[copy_key] = cached
        return cached
    if shared is not None and (copy := shared.get(copy_key)) is not None:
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
