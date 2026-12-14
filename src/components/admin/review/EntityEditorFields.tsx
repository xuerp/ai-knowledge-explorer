import type { Entity } from "@/domain/types";
import type { EntityFormValues } from "@/domain/entity-form";
import {
  ENTITY_CATEGORIES,
  ENTITY_STATUS_OPTIONS,
  ENTITY_TYPE_OPTIONS,
  MODEL_KINDS,
  MODEL_STAGE_OPTIONS,
  categoryDefinition,
} from "@/domain/taxonomy";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";

export const NEW_LINE = "__new__";

type Set = <K extends keyof EntityFormValues>(key: K, value: EntityFormValues[K]) => void;

function Field({
  id,
  label,
  hint,
  children,
}: {
  id: string;
  label: string;
  hint?: string;
  children: React.ReactNode;
}) {
  return (
    <div className="entity-editor__field">
      <label htmlFor={id}>{label}</label>
      {children}
      {hint && <p className="entity-editor__hint">{hint}</p>}
    </div>
  );
}

function Select({
  id,
  value,
  onChange,
  children,
}: {
  id: string;
  value: string;
  onChange: (value: string) => void;
  children: React.ReactNode;
}) {
  return (
    <select
      id={id}
      className="entry-request-row__entity"
      value={value}
      onChange={(event) => onChange(event.target.value)}
    >
      {children}
    </select>
  );
}
/** Name, category, type, status, tags, aliases and official page: every entry has these. */
export function BasicFields({
  entity,
  values,
  set,
}: {
  entity: Entity;
  values: EntityFormValues;
  set: Set;
}) {
  const category = categoryDefinition(values.category);
  const isModel = entity.type === "model";
  return (
    <div className="entity-editor__grid">
      <Field id="edit-name-zh" label="中文名称">
        <Input
          id="edit-name-zh"
          value={values.nameZh}
          maxLength={120}
          onChange={(event) => set("nameZh", event.target.value)}
        />
      </Field>
      <Field id="edit-name-en" label="英文名称">
        <Input
          id="edit-name-en"
          value={values.nameEn}
          maxLength={120}
          onChange={(event) => set("nameEn", event.target.value)}
        />
      </Field>
      <Field id="edit-category" label="分类" hint={category.description.zh}>
        <Select
          id="edit-category"
          value={values.category}
          onChange={(value) => {
            const next = categoryDefinition(value as EntityFormValues["category"]);
            set("category", next.id);
            // Keep the type valid for the new category.
            if (!next.types.includes(values.type as Entity["type"])) set("type", next.defaultType);
          }}
        >
          {ENTITY_CATEGORIES.filter((item) => isModel === (item.id === "model")).map((item) => (
            <option key={item.id} value={item.id}>
              {item.zh}
            </option>
          ))}
        </Select>
      </Field>
      <Field id="edit-type" label="类型" hint="分类决定它在知识库哪一栏；类型只描述形态。">
        <Select id="edit-type" value={values.type} onChange={(value) => set("type", value)}>
          {ENTITY_TYPE_OPTIONS.filter((item) => category.types.includes(item.id)).map((item) => (
            <option key={item.id} value={item.id}>
              {item.zh}
            </option>
          ))}
        </Select>
      </Field>
      {!entity.release && (
        <Field id="edit-status" label="状态">
          <Select id="edit-status" value={values.status} onChange={(value) => set("status", value)}>
            {ENTITY_STATUS_OPTIONS.map((item) => (
              <option key={item.id} value={item.id}>
                {item.zh}
              </option>
            ))}
          </Select>
        </Field>
      )}
      <Field id="edit-vendor" label="厂商" hint={entity.release ? "跟随模型系列。" : undefined}>
        <Input
          id="edit-vendor"
          value={values.vendor}
          maxLength={120}
          disabled={!!entity.release}
          onChange={(event) => set("vendor", event.target.value)}
        />
      </Field>
      <Field id="edit-url" label="官方页面">
        <Input
          id="edit-url"
          value={values.officialUrl}
          maxLength={2048}
          placeholder="https://"
          disabled={!entity.knowledge}
          onChange={(event) => set("officialUrl", event.target.value)}
        />
      </Field>
      <Field id="edit-tags" label="标签" hint="一行一个，最多 12 个。">
        <Textarea
          id="edit-tags"
          rows={3}
          value={values.tags}
          onChange={(event) => set("tags", event.target.value)}
        />
      </Field>
      <Field id="edit-aliases" label="别名" hint="一行一个，例如 API 型号 ID、常见简称。">
        <Textarea
          id="edit-aliases"
          rows={3}
          value={values.aliases}
          onChange={(event) => set("aliases", event.target.value)}
        />
      </Field>
      <Field id="edit-summary-zh" label="中文简介">
        <Textarea
          id="edit-summary-zh"
          rows={2}
          maxLength={600}
          value={values.summaryZh}
          onChange={(event) => set("summaryZh", event.target.value)}
        />
      </Field>
      <Field id="edit-summary-en" label="英文简介">
        <Textarea
          id="edit-summary-en"
          rows={2}
          maxLength={600}
          value={values.summaryEn}
          onChange={(event) => set("summaryEn", event.target.value)}
        />
      </Field>
    </div>
  );
}
/** Family, product line, stage, dates and successor: concrete model versions only. */
export function ReleaseFields({
  entity,
  entities,
  values,
  set,
  newLine,
  setNewLine,
}: {
  entity: Entity;
  entities: Entity[];
  values: EntityFormValues;
  set: Set;
  /** null while an existing line is chosen. */
  newLine: string | null;
  setNewLine: (value: string | null) => void;
}) {
  const families = entities
    .filter((item) => item.type === "model" && !item.familyId)
    .sort((a, b) => a.name.en.localeCompare(b.name.en));
  const lines = new Map(
    entities
      .filter((item) => item.familyId === values.familyId && item.release?.productLine)
      .map((item) => [item.release!.productLine!.id, item.release!.productLine!.name.zh]),
  );
  // Same vendor first: a successor is almost always from the same provider.
  const versions = entities
    .filter((item) => item.type === "model" && item.familyId && item.id !== entity.id)
    .sort(
      (a, b) =>
        Number(b.vendor === entity.vendor) - Number(a.vendor === entity.vendor) ||
        a.name.en.localeCompare(b.name.en),
    );
  const ending = values.stage === "deprecated" || values.stage === "retired";
  return (
    <div className="entity-editor__grid">
      <Field id="edit-family" label="模型系列">
        <Select
          id="edit-family"
          value={values.familyId}
          onChange={(value) => {
            set("familyId", value);
            set("productLineId", "");
          }}
        >
          {families.map((item) => (
            <option key={item.id} value={item.id}>
              {item.name.zh} · {item.vendor}
            </option>
          ))}
        </Select>
      </Field>
      <Field id="edit-line" label="产品线">
        <Select
          id="edit-line"
          value={newLine === null ? values.productLineId : NEW_LINE}
          onChange={(value) => {
            setNewLine(value === NEW_LINE ? "" : null);
            if (value !== NEW_LINE) set("productLineId", value);
          }}
        >
          <option value="">不属于任何产品线</option>
          {[...lines].map(([id, name]) => (
            <option key={id} value={id}>
              {name}
            </option>
          ))}
          <option value={NEW_LINE}>新建产品线…</option>
        </Select>
        {newLine !== null && (
          <Input
            aria-label="新产品线名称"
            className="mt-2"
            value={newLine}
            maxLength={60}
            placeholder="新产品线名称，例如 Claude Opus"
            onChange={(event) => setNewLine(event.target.value)}
          />
        )}
      </Field>
      <Field
        id="edit-model-kind"
        label="模型类别"
        hint="知识库按它把型号分到对话、图像、语音等栏。"
      >
        <Select
          id="edit-model-kind"
          value={values.modelKind}
          onChange={(value) => set("modelKind", value)}
        >
          {MODEL_KINDS.map((item) => (
            <option key={item.id} value={item.id}>
              {item.zh}
            </option>
          ))}
        </Select>
      </Field>
      <Field id="edit-stage" label="发布阶段" hint="型号的可用状态跟随阶段。">
        <Select id="edit-stage" value={values.stage} onChange={(value) => set("stage", value)}>
          {MODEL_STAGE_OPTIONS.map((item) => (
            <option key={item.id} value={item.id}>
              {item.zh}
            </option>
          ))}
        </Select>
      </Field>
      <Field id="edit-released" label="发布日期" hint="YYYY-MM-DD，不知道就留空。">
        <Input
          id="edit-released"
          value={values.releasedAt}
          placeholder="2026-12-01"
          onChange={(event) => set("releasedAt", event.target.value)}
        />
      </Field>
      <Field
        id="edit-retire"
        label="下线日期"
        hint={ending ? "官方公布的最后可用日期；没有公布就留空。" : "先把阶段改为已弃用或已退役。"}
      >
        <Input
          id="edit-retire"
          value={values.retirementNotBefore}
          placeholder={ending ? "2026-12-31" : ""}
          disabled={!ending && !values.retirementNotBefore}
          onChange={(event) => set("retirementNotBefore", event.target.value)}
        />
      </Field>
      <Field
        id="edit-replacement"
        label="替代型号"
        hint={ending ? "官方推荐迁移到的型号；版本页会显示它。" : "只有已弃用或已退役的型号才填。"}
      >
        <Select
          id="edit-replacement"
          value={values.replacementId}
          onChange={(value) => set("replacementId", value)}
        >
          <option value="">没有或未公布</option>
          {versions.map((item) => (
            <option key={item.id} value={item.id} disabled={!ending}>
              {item.name.en} · {item.vendor}
            </option>
          ))}
        </Select>
      </Field>
    </div>
  );
}
const SPEC_FIELDS = [
  ["contextWindow", "上下文窗口", "例如 200K tokens"],
  ["inputPrice", "输入价格", "例如 $3 / MTok；不知道写“待核验”"],
  ["outputPrice", "输出价格", "例如 $15 / MTok"],
  ["modalities", "模态", "例如 文本、图像输入"],
  ["toolUse", "工具调用", "例如 支持函数调用"],
  ["availability", "获取方式", "例如 API、开放权重"],
] as const;

/** Headline specs. Prices and limits still come from reviewed facts; this fixes the summary. */
export function SpecFields({ values, set }: { values: EntityFormValues; set: Set }) {
  return (
    <div className="entity-editor__grid">
      {SPEC_FIELDS.map(([key, label, placeholder]) => (
        <Field key={key} id={`edit-${key}`} label={label}>
          <Input
            id={`edit-${key}`}
            value={values[key]}
            placeholder={placeholder}
            maxLength={200}
            onChange={(event) => set(key, event.target.value)}
          />
        </Field>
      ))}
    </div>
  );
}
