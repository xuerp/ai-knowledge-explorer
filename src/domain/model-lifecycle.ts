import type { Entity } from "@/domain/types";

/** Mirrors backend/app/model_lifecycle.py so the queue and the batch endpoint agree. */
const lifecyclePredicate =
  /deprecat|retire|shutdown|shut-down|sunset|end-of-life|discontinu|successor|replaced|replacement|routes-to|routed-to|migrat/;

export type ModelLifecycleStage = "retired" | "deprecated";

export function isLifecyclePredicate(predicate: string | null | undefined): boolean {
  return lifecyclePredicate.test((predicate ?? "").toLocaleLowerCase("en-US"));
}

export function modelLifecycleStages(
  entities: readonly Entity[],
): ReadonlyMap<string, ModelLifecycleStage> {
  const stages = new Map<string, ModelLifecycleStage>();
  for (const entity of entities) {
    const stage = entity.release?.stage;
    if (stage === "retired" || stage === "deprecated") stages.set(entity.id, stage);
  }
  return stages;
}

/** A fact the retired-model rule rejects: a retired model, not about its lifecycle. */
export function isRetiredModelOutdatedFact(
  item: { entityId?: string | null; claim: { predicate?: string | null } },
  stages: ReadonlyMap<string, ModelLifecycleStage>,
): boolean {
  return (
    Boolean(item.entityId) &&
    stages.get(item.entityId ?? "") === "retired" &&
    !isLifecyclePredicate(item.claim.predicate)
  );
}

export const modelLifecycleLabels: Record<ModelLifecycleStage, string> = {
  retired: "已退役",
  deprecated: "即将下线",
};
