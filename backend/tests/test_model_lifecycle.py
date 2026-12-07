from app.model_lifecycle import is_lifecycle_predicate, is_retired_model_outdated_fact


def test_lifecycle_predicates_survive_retirement():
    for predicate in (
        "deprecated-on",
        "scheduled-for-retirement-on",
        "api-shutdown-record",
        "successor-of",
        "replaced-by",
    ):
        assert is_lifecycle_predicate(predicate)
    for predicate in ("input-price", "context-window", "release", None):
        assert not is_lifecycle_predicate(predicate)


def test_only_retired_models_lose_non_lifecycle_facts():
    retired = {"e-old"}
    assert is_retired_model_outdated_fact("e-old", "input-price", retired)
    assert not is_retired_model_outdated_fact("e-old", "deprecated-on", retired)
    assert not is_retired_model_outdated_fact("e-current", "input-price", retired)
    assert not is_retired_model_outdated_fact(None, "input-price", retired)
