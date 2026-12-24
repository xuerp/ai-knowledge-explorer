import type { Entity } from "@/domain/types";
import {
  DIRECTORIES,
  USE_OPTIONS,
  directoryOf,
  isVersion,
  ENTITY_CATEGORIES,
  MODEL_KINDS,
  entityCategory,
  type EntityCategory,
  type ModelKind,
} from "@/domain/taxonomy";
import type { SearchSchemaInput } from "@tanstack/react-router";

export type KnowledgeCategory = EntityCategory | "all";
export type KnowledgeRegion = "all" | "domestic" | "overseas";
export type KnowledgeSignal = "all" | "multimodal" | "context" | "open";
export type KnowledgeSearch = {
  category: KnowledgeCategory;
  region: KnowledgeRegion;
  signal: KnowledgeSignal;
  /** Models only: "all" lists families, a kind lists concrete versions of that kind. */
  kind: "all" | ModelKind;
  q: string;
  directory?: string;
  subtype?: string;
  uses?: string;
  life?: string;
};

const CATEGORY_IDS = [...ENTITY_CATEGORIES.map((item) => item.id), "all"];
// Links saved before the categories were split keep working.
const LEGACY_CATEGORIES: Record<string, KnowledgeCategory> = { ecosystem: "all" };

/** Whether a top-level entry is listed under the category. */
export function inCategory(entity: Entity, category: KnowledgeCategory) {
  return category === "all" || entityCategory(entity) === category;
}

export function validateKnowledgeSearch(
  search: Record<string, unknown> & SearchSchemaInput,
): KnowledgeSearch {
  return parseKnowledgeSearch(search);
}

export function parseKnowledgeSearch(search: Record<string, unknown>): KnowledgeSearch {
  const group = DIRECTORIES.find((g) => g.id === search.directory);
  const directory =
    group?.id ??
    (["all", "pending"].includes(String(search.directory)) ? String(search.directory) : undefined);
  const uses = USE_OPTIONS.filter((u) => String(search.uses).split(",").includes(u.id))
    .map((u) => u.id)
    .join(",");
  const subtype = group?.subtypes.find((s) => s.id === search.subtype)?.id;
  const life = ["current", "history"].includes(String(search.life))
    ? String(search.life)
    : undefined;
  const requested = directory
    ? directory === "models"
      ? "model"
      : "all"
    : String(search.category);
  const category = CATEGORY_IDS.includes(requested)
    ? (requested as KnowledgeCategory)
    : (LEGACY_CATEGORIES[requested] ?? "model");
  return {
    category,
    ...(directory && { directory }),
    ...(uses && { uses }),
    ...(subtype && { subtype }),
    ...(life && { life }),
    region: ["domestic", "overseas"].includes(String(search.region))
      ? (search.region as KnowledgeRegion)
      : "all",
    signal:
      category === "model" && ["multimodal", "context", "open"].includes(String(search.signal))
        ? (search.signal as KnowledgeSignal)
        : "all",
    kind:
      category === "model" && MODEL_KINDS.some((item) => item.id === search.kind)
        ? (search.kind as ModelKind)
        : "all",
    q: typeof search.q === "string" ? search.q.slice(0, 200) : "",
  };
}

export function knowledgeKeywordMatches(entity: Entity, keyword: string, description: string) {
  const normalize = (value: string) =>
    value
      .toLowerCase()
      .replace(/[-_.\s]+/g, " ")
      .trim();
  const query = normalize(keyword);
  if (!query) return !entity.familyId;
  const names = [
    entity.name.zh,
    entity.name.en,
    entity.id,
    entity.slug,
    ...(entity.aliases ?? []),
    ...(entity.release?.apiModelIds ?? []),
  ];
  if (!entity.familyId) names.push(description);
  return names.some((value) => normalize(value).includes(query));
}

export function knowledgeBrowseHref(search: KnowledgeSearch): string {
  return `/knowledge?${new URLSearchParams(Object.entries(search)).toString()}`;
}

export function parseEntitySearch(search: Record<string, unknown>): { browse?: string } {
  return typeof search.browse === "string" && search.browse.length < 1600
    ? { browse: search.browse }
    : {};
}

export function knowledgeReturnSearch(
  entity: Pick<Entity, "id" | "type" | "tags" | "category">,
  browse?: string,
): KnowledgeSearch {
  const fallback = parseKnowledgeSearch({ category: entityCategory(entity) });
  if (!browse) return fallback;
  try {
    const url = new URL(browse, "https://knowledge.invalid");
    if (url.origin !== "https://knowledge.invalid" || url.pathname !== "/knowledge")
      return fallback;
    return parseKnowledgeSearch(Object.fromEntries(url.searchParams));
  } catch {
    return fallback;
  }
}

export function historical(e: Entity) {
  return e.status === "deprecated" || ["retired", "deprecated"].includes(e.release?.stage ?? "");
}

export function directoryMatches(e: Entity, search: KnowledgeSearch) {
  const { group, option, uses } = directoryOf(e);
  if (
    search.directory &&
    search.directory !== "all" &&
    search.directory !== (group?.id ?? "pending")
  )
    return false;
  if (search.subtype && search.subtype !== option?.id) return false;
  if (search.life && historical(e) !== (search.life === "history")) return false;
  if (search.uses && !uses.some((u) => search.uses?.split(",").includes(u.id))) return false;
  return true;
}

export function directoryCounts(items: Entity[]) {
  const unique = new Map(items.map((e) => [e.id, e]));
  const versions = [...unique.values()].filter(isVersion);
  const orphan = versions.filter((v) => {
    const parent = unique.get(v.familyId ?? "");
    return !parent || parent.type !== "model" || isVersion(parent);
  });
  return {
    total: unique.size,
    top: unique.size - versions.length,
    versions: versions.length,
    orphan,
  };
}

/** Versions of one model kind, grouped under their family in catalog order. */
export function familyGroups(versions: Entity[], all: Entity[]) {
  return all
    .filter((entity) => entity.type === "model" && !isVersion(entity))
    .map((family) => ({
      family,
      entities: versions.filter((version) => version.familyId === family.id),
    }))
    .filter((group) => group.entities.length > 0);
}
