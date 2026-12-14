import type { Entity } from "@/domain/types";
import {
  categoryDefinition,
  entityCategory,
  modelKind,
  type EntityCategory,
} from "@/domain/taxonomy";
import type { EntityEditFields } from "@/services/entity-edit-types";

/** Everything the edit form shows, as plain strings. Lists are one item per line. */
export interface EntityFormValues {
  nameZh: string;
  nameEn: string;
  summaryZh: string;
  summaryEn: string;
  vendor: string;
  type: string;
  status: string;
  category: EntityCategory;
  modelKind: string;
  tags: string;
  aliases: string;
  officialUrl: string;
  contextWindow: string;
  inputPrice: string;
  outputPrice: string;
  modalities: string;
  toolUse: string;
  availability: string;
  familyId: string;
  productLineId: string;
  stage: string;
  releasedAt: string;
  retirementNotBefore: string;
  replacementId: string;
}

const SPEC_KEYS = [
  "contextWindow",
  "inputPrice",
  "outputPrice",
  "modalities",
  "toolUse",
  "availability",
] as const;

export function entityFormValues(entity: Entity): EntityFormValues {
  const release = entity.release;
  return {
    nameZh: entity.name.zh,
    nameEn: entity.name.en,
    summaryZh: entity.summary.zh,
    summaryEn: entity.summary.en,
    vendor: entity.vendor ?? "",
    type: entity.type,
    status: entity.status,
    category: entityCategory(entity),
    modelKind: modelKind(entity) ?? "",
    tags: entity.tags.join("\n"),
    aliases: (entity.aliases ?? []).join("\n"),
    officialUrl: entity.knowledge?.officialUrl ?? "",
    ...Object.fromEntries(SPEC_KEYS.map((key) => [key, entity.specs?.[key] ?? ""])),
    familyId: entity.familyId ?? "",
    productLineId: release?.productLine?.id ?? "",
    stage: release?.stage ?? "",
    releasedAt: release?.releasedAt ?? "",
    retirementNotBefore: release?.retirementNotBefore ?? "",
    // The successor an automatic update found shows as the starting value.
    replacementId: release?.replacementId ?? release?.lifecycleUpdate?.replacementId ?? "",
  } as EntityFormValues;
}
const lines = (value: string) =>
  value
    .split(/\r?\n|,/)
    .map((item) => item.trim())
    .filter(Boolean);

/**
 * Only the fields that differ from the opened entry, in the API's shape, so a
 * save never rewrites a value nobody touched. Category equal to the automatic
 * one is sent as "" to keep it derived.
 */
export function changedFields(
  entity: Entity,
  values: EntityFormValues,
  newProductLineName = "",
): EntityEditFields {
  const start = entityFormValues(entity);
  const changed: EntityEditFields = {};
  const differs = (key: keyof EntityFormValues) => values[key].trim() !== start[key].trim();
  for (const key of ["nameZh", "nameEn", "summaryZh", "summaryEn", "vendor"] as const)
    if (differs(key)) changed[key] = values[key].trim();
  for (const key of ["type", "status", "stage"] as const)
    if (differs(key) && values[key]) changed[key] = values[key];
  if (differs("officialUrl")) changed.officialUrl = values.officialUrl.trim();
  for (const key of ["tags", "aliases"] as const)
    if (lines(values[key]).join("\n") !== lines(start[key]).join("\n"))
      changed[key] = lines(values[key]);
  if (values.category !== start.category) changed.category = values.category;
  if (SPEC_KEYS.some(differs))
    changed.specs = Object.fromEntries(SPEC_KEYS.map((key) => [key, values[key].trim()]));
  if (entity.release) {
    if (differs("modelKind")) changed.modelKind = values.modelKind;
    if (differs("familyId")) changed.familyId = values.familyId;
    if (newProductLineName.trim()) {
      changed.familyId = values.familyId;
      changed.newProductLineName = newProductLineName.trim();
    } else if (differs("productLineId") || differs("familyId")) {
      changed.familyId = values.familyId;
      changed.productLineId = values.productLineId;
    }
    for (const key of ["releasedAt", "retirementNotBefore", "replacementId"] as const)
      if (differs(key)) changed[key] = values[key].trim();
  }
  return changed;
}

/** Problems the server would reject, shown before saving. */
export function formProblems(entity: Entity, values: EntityFormValues): string[] {
  const problems: string[] = [];
  if (!values.nameZh.trim() || !values.nameEn.trim()) problems.push("中英文名称都要填写。");
  if (!categoryDefinition(values.category).types.includes(values.type as Entity["type"]))
    problems.push("这个类型不能放进所选分类，请换一个分类或类型。");
  const url = values.officialUrl.trim();
  if (url && !url.startsWith("https://")) problems.push("官方页面必须以 https:// 开头。");
  if (url && !entity.knowledge)
    problems.push("这个条目还没有资料正文，官方页面请写在收录请求或来源里。");
  if (!entity.release) return problems;
  for (const [key, label] of [
    ["releasedAt", "发布日期"],
    ["retirementNotBefore", "下线日期"],
  ] as const)
    if (values[key].trim() && !/^\d{4}-\d{2}-\d{2}$/.test(values[key].trim()))
      problems.push(`${label}要写成 YYYY-MM-DD。`);
  const ending = values.stage === "deprecated" || values.stage === "retired";
  if (values.retirementNotBefore.trim() && !ending)
    problems.push("填了下线日期的型号，发布阶段应为“已弃用”或“已退役”。");
  if (values.replacementId && !ending) problems.push("只有已弃用或已退役的型号才填替代型号。");
  if (values.replacementId === entity.id) problems.push("替代型号不能是它自己。");
  return problems;
}
