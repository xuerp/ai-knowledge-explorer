"""Keep the legacy strict JSON readable on rollback."""

import json


def split_actions(decision, context):
    if not decision:
        return "null", None
    data = decision.model_dump(mode="json", by_alias=True)
    led = data.get("modelLed")
    if not led:
        return json.dumps(data, ensure_ascii=False), None
    actions = {
        "readiness": led.pop("readiness"),
        "inferred": context.inferred_modalities if context else [],
        "steps": [],
        "conditions": {},
    }
    for candidate in led["candidates"]:
        actions["conditions"][candidate["entityId"]] = candidate.pop("unverifiedConditions")
    for line in [
        led["summary"],
        *led["tradeoffs"],
        *led["gaps"],
        *(p for c in led["candidates"] for p in c["points"]),
    ]:
        line.pop("check")
        line.pop("ifFails")
    for step in led["firstSteps"]:
        actions["steps"].append([step.pop("check"), step.pop("ifFails")])
    return json.dumps(data, ensure_ascii=False), json.dumps(actions, ensure_ascii=False)


def restore_actions(row):
    decision = json.loads(row.decision_json or "null")
    context = json.loads(row.decision_context_json or "null")
    if getattr(row, "actions", None) and decision and decision.get("modelLed"):
        actions = json.loads(row.actions.payload_json)
        if "readiness" not in actions:
            return decision, context
        led = decision["modelLed"]
        led["readiness"] = actions["readiness"]
        if context:
            context["inferredModalities"] = actions["inferred"]
        for candidate in led["candidates"]:
            candidate["unverifiedConditions"] = actions["conditions"].get(candidate["entityId"], [])
        for step, details in zip(led["firstSteps"], actions["steps"], strict=False):
            step["check"], step["ifFails"] = details
    return decision, context
