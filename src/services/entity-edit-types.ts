import type { EntityDetail } from "@/domain/types";

export type EntitySpecs = NonNullable<EntityDetail["specs"]>;

/** Form fields of PATCH /api/v2/admin/entities/{id}; unsent fields keep their value. */
export interface EntityEditFields {
  type?: string;
  nameZh?: string;
  nameEn?: string;
  summaryZh?: string;
  summaryEn?: string;
  vendor?: string;
  status?: string;
  /** "" clears the stored category so type and tags decide it again. */
  category?: string;
  /** Model versions only. */
  modelKind?: string;
  tags?: string[];
  aliases?: string[];
  officialUrl?: string;
  specs?: EntitySpecs | null;
  familyId?: string;
  productLineId?: string;
  newProductLineName?: string;
  stage?: string;
  releasedAt?: string;
  retirementNotBefore?: string;
  replacementId?: string;
}

export interface EntityEdit {
  fields: EntityEditFields;
  expectedUpdatedAt?: string;
  reason?: string;
}

export interface EntityCreate extends EntityEdit {
  slug?: string;
}
