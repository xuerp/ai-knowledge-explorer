import { Plus } from "lucide-react";
import { DirectoryFields } from "@/components/knowledge/DirectoryFields";
import type { EntityDirectory } from "@/domain/types";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  ENTITY_CATEGORIES,
  ENTITY_TYPE_OPTIONS,
  categoryDefinition,
  type EntityCategory,
} from "@/domain/taxonomy";
import type { Entity } from "@/domain/types";
import { adminApi } from "@/services/admin-api";

/**
 * A minimal entry of any category. A model version needs its family; the rest
 * starts with a name and fills in from the edit form and reviewed facts.
 */
export function NewEntityForm({
  token,
  entities,
  onCreated,
}: {
  token: string;
  entities: Entity[];
  onCreated: (entity: Entity) => void;
}) {
  const [category, setCategory] = useState<EntityCategory>("coding");
  const [type, setType] = useState<string>(categoryDefinition("coding").defaultType);
  const [nameEn, setNameEn] = useState("");
  const [nameZh, setNameZh] = useState("");
  const [familyId, setFamilyId] = useState("");
  const [error, setError] = useState("");
  const [directory, setDirectory] = useState<EntityDirectory | null>(null);
  const [busy, setBusy] = useState(false);
  const definition = categoryDefinition(category);
  const families = entities
    .filter((item) => item.type === "model" && !item.familyId)
    .sort((a, b) => a.name.en.localeCompare(b.name.en));
  const problem =
    nameEn.trim().length < 2
      ? "请填写英文名称，它决定条目的链接。"
      : category === "model" && !familyId
        ? "新建模型版本要选一个模型系列。"
        : "";

  async function create() {
    setBusy(true);
    setError("");
    try {
      onCreated(
        await adminApi.createEntity(token, {
          fields: {
            ...(directory && { directory }),
            nameEn: nameEn.trim(),
            nameZh: nameZh.trim() || nameEn.trim(),
            category,
            type,
            ...(category === "model" ? { familyId } : {}),
          },
        }),
      );
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "新建失败，请刷新后重试。");
    } finally {
      setBusy(false);
    }
  }
  return (
    <fieldset disabled={busy} className="entity-editor mt-5">
      <div className="entity-editor__grid">
        <div className="entity-editor__field">
          <label htmlFor="new-category">分类</label>
          <select
            id="new-category"
            className="entry-request-row__entity"
            value={category}
            onChange={(event) => {
              const next = categoryDefinition(event.target.value as EntityCategory);
              setCategory(next.id);
              setType(next.defaultType);
            }}
          >
            {ENTITY_CATEGORIES.map((item) => (
              <option key={item.id} value={item.id}>
                {item.zh}
              </option>
            ))}
          </select>
          <p className="entity-editor__hint">{definition.description.zh}</p>
        </div>
        {category === "model" ? (
          <div className="entity-editor__field">
            <label htmlFor="new-family">模型系列</label>
            <select
              id="new-family"
              className="entry-request-row__entity"
              value={familyId}
              onChange={(event) => setFamilyId(event.target.value)}
            >
              <option value="">选择系列</option>
              {families.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name.zh} · {item.vendor}
                </option>
              ))}
            </select>
          </div>
        ) : (
          <div className="entity-editor__field">
            <label htmlFor="new-type">类型</label>
            <select
              id="new-type"
              className="entry-request-row__entity"
              value={type}
              onChange={(event) => setType(event.target.value)}
            >
              {ENTITY_TYPE_OPTIONS.filter((item) => definition.types.includes(item.id)).map(
                (item) => (
                  <option key={item.id} value={item.id}>
                    {item.zh}
                  </option>
                ),
              )}
            </select>
          </div>
        )}
        <div className="entity-editor__field">
          <label htmlFor="new-name-en">英文名称</label>
          <Input
            id="new-name-en"
            value={nameEn}
            maxLength={80}
            placeholder="例如 Coze Studio"
            onChange={(event) => setNameEn(event.target.value)}
          />
        </div>
        <div className="entity-editor__field">
          <label htmlFor="new-name-zh">中文名称（选填）</label>
          <Input
            id="new-name-zh"
            value={nameZh}
            maxLength={80}
            placeholder="和英文相同可不填"
            onChange={(event) => setNameZh(event.target.value)}
          />
        </div>
      </div>
      <p className="entity-editor__hint mt-3">
        只建最小条目。建好后在编辑表单里补充其他字段；参数、价格等事实仍走抽取和审核。
      </p>
      <DirectoryFields value={directory} onChange={setDirectory} kind={type} />
      {error && (
        <p role="alert" className="mt-3 text-sm text-destructive">
          {error}
        </p>
      )}
      <div className="entity-editor__actions">
        <Button type="button" disabled={!!problem} onClick={() => void create()}>
          <Plus aria-hidden="true" />
          {busy ? "正在新建…" : "新建条目"}
        </Button>
        {problem && nameEn && <span className="entity-editor__hint">{problem}</span>}
      </div>
    </fieldset>
  );
}
