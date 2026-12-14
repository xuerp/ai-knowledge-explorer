import taxonomy from "../../backend/data/entity_taxonomy.v1.json";
import type { Entity, EntityType, LocalizedText, ModelReleaseStage } from "@/domain/types";

/**
 * Browse categories, entity types and model stages. The backend reads the same
 * file (`backend/app/entity_taxonomy.py`), so options and checks cannot drift.
 * Every entry belongs to exactly one category.
 */
export type EntityCategory =
  "model" | "coding" | "work" | "builder" | "infrastructure" | "research" | "organizations";

export interface CategoryDefinition {
  id: EntityCategory;
  zh: string;
  en: string;
  description: LocalizedText;
  types: EntityType[];
  defaultType: EntityType;
}

export const ENTITY_CATEGORIES = taxonomy.categories as CategoryDefinition[];
export const ENTITY_TYPE_OPTIONS = taxonomy.entityTypes as Array<
  { id: EntityType } & LocalizedText
>;
export const MODEL_STAGE_OPTIONS = taxonomy.stages as Array<
  { id: ModelReleaseStage; status: Entity["status"] } & LocalizedText
>;
export const ENTITY_STATUS_OPTIONS = taxonomy.statuses as Array<
  { id: Entity["status"] } & LocalizedText
>;
export type EntryRequestCategory = EntityCategory | "other";
export const ENTRY_REQUEST_KINDS = taxonomy.requestKinds as EntryRequestCategory[];
export const REQUEST_EXAMPLES = taxonomy.requestExamples as Record<
  EntryRequestCategory,
  LocalizedText
>;

/** Label of a request kind, including kinds saved before the categories changed. */
export function requestKindLabel(kind: string): LocalizedText {
  if (kind === "other") return { zh: "其他", en: "Other" };
  const category = ENTITY_CATEGORIES.find((item) => item.id === kind);
  return category ?? LEGACY_REQUEST_KINDS[kind] ?? { zh: kind, en: kind };
}

export const LEGACY_REQUEST_KINDS = taxonomy.legacyRequestKinds as Record<
  string,
  LocalizedText & { category: EntityCategory | null }
>;

const TAG_RULES = Object.entries(taxonomy.tagRules).map(
  ([category, pattern]) => [category as EntityCategory, new RegExp(pattern, "i")] as const,
);
const CURATED = taxonomy.catalogCategories as Record<string, EntityCategory>;

export function categoryDefinition(id: EntityCategory) {
  return ENTITY_CATEGORIES.find((item) => item.id === id)!;
}

/** Mirrors `derived_category` in the backend. */
export function derivedCategory(entity: Pick<Entity, "id" | "type" | "tags">): EntityCategory {
  const curated = CURATED[entity.id];
  if (curated && categoryDefinition(curated).types.includes(entity.type)) return curated;
  if (entity.type === "model") return "model";
  if (entity.type === "company") return "organizations";
  if (entity.type === "framework") return "infrastructure";
  if (["benchmark", "paper", "dataset"].includes(entity.type)) return "research";
  for (const [category, pattern] of TAG_RULES)
    if (entity.tags.some((tag) => pattern.test(tag))) return category;
  return entity.type === "api" ? "infrastructure" : "work";
}

export type ModelKind =
  "chat" | "image" | "video" | "speech" | "music" | "3d" | "embedding" | "other";
export const MODEL_KINDS = taxonomy.modelKinds as Array<{ id: ModelKind } & LocalizedText>;
const MODEL_KIND_RULES = (taxonomy.modelKindRules as [ModelKind, string][]).map(
  ([kind, pattern]) => [kind, new RegExp(pattern, "i")] as const,
);

/** What a concrete model version makes. Mirrors model_kind in backend/app/entity_taxonomy.py. */
export function modelKind(
  entity: Pick<Entity, "slug" | "type" | "familyId" | "release"> & { modelKind?: string },
): ModelKind | undefined {
  if (entity.type !== "model" || !entity.familyId) return undefined;
  if (MODEL_KINDS.some((item) => item.id === entity.modelKind))
    return entity.modelKind as ModelKind;
  const key = `${entity.slug} ${entity.release?.productLine?.id ?? ""}`.toLowerCase();
  return MODEL_KIND_RULES.find(([, pattern]) => pattern.test(key))?.[0] ?? "chat";
}

export function entityCategory(
  entity: Pick<Entity, "id" | "type" | "tags"> & { category?: string | null },
): EntityCategory {
  const stored = entity.category as EntityCategory | undefined;
  return stored && ENTITY_CATEGORIES.some((item) => item.id === stored)
    ? stored
    : derivedCategory(entity);
}
