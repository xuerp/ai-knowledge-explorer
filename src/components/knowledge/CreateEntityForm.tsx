import { Plus, X } from "lucide-react";
import { DirectoryFields } from "@/components/knowledge/DirectoryFields";
import type { EntityDirectory } from "@/domain/types";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  ENTITY_CATEGORIES,
  ENTITY_TYPE_OPTIONS,
  LEGACY_REQUEST_KINDS,
  categoryDefinition,
  type EntityCategory,
} from "@/domain/taxonomy";
import { adminApi } from "@/services/admin-api";
import type { EntryRequestView } from "@/services/entry-request-types";

const CHOICES = ENTITY_CATEGORIES.filter((item) => item.id !== "model");

/** The category a request points to; older "product" and "other" requests make staff choose. */
function requestedCategory(kind: string): EntityCategory | "" {
  if (CHOICES.some((item) => item.id === kind)) return kind as EntityCategory;
  return LEGACY_REQUEST_KINDS[kind]?.category ?? "";
}

/**
 * New entry for a non-model request (app, framework, benchmark, organization).
 * It starts with the name and official page; the edit form fills in the rest.
 */
export function CreateEntityForm({
  row,
  token,
  note,
  onCreated,
  onDone,
}: {
  row: EntryRequestView;
  token: string;
  note: string;
  onCreated: (row: EntryRequestView) => void;
  onDone: () => void;
}) {
  const [name, setName] = useState(row.name);
  const [category, setCategory] = useState<EntityCategory | "">(requestedCategory(row.entityType));
  const [type, setType] = useState("");
  const [officialUrl, setOfficialUrl] = useState(row.sourceUrl);
  const [error, setError] = useState("");
  const [directory, setDirectory] = useState<EntityDirectory | null>(null);
  const [busy, setBusy] = useState(false);
  const definition = category ? categoryDefinition(category) : undefined;

  async function create() {
    if (!category || name.trim().length < 2) {
      setError("请确认名称并选择分类。");
      return;
    }
    if (!officialUrl.startsWith("https://")) {
      setError("官方页面必须以 https:// 开头。");
      return;
    }
    setBusy(true);
    setError("");
    try {
      onCreated(
        await adminApi.createRequestedEntity(token, row.id, {
          version: row.version,
          ...(directory && { directory }),
          name: name.trim(),
          category,
          ...(type ? { entityType: type } : {}),
          officialUrl: officialUrl.trim(),
          ...(note.trim() ? { reviewerNote: note.trim() } : {}),
        }),
      );
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "建条目失败，请刷新后重试。");
    } finally {
      setBusy(false);
    }
  }
  return (
    <fieldset disabled={busy} className="entry-model-form space-y-2">
      <legend className="text-sm font-medium">新建条目</legend>
      <label htmlFor={`entity-name-${row.id}`} className="block text-sm">
        名称
      </label>
      <Input
        id={`entity-name-${row.id}`}
        value={name}
        maxLength={80}
        onChange={(event) => setName(event.target.value)}
      />
      <label htmlFor={`entity-category-${row.id}`} className="block text-sm">
        分类
      </label>
      <select
        id={`entity-category-${row.id}`}
        className="entry-request-row__entity"
        value={category}
        onChange={(event) => {
          setCategory(event.target.value as EntityCategory | "");
          setType("");
        }}
      >
        <option value="">选择分类</option>
        {CHOICES.map((item) => (
          <option key={item.id} value={item.id}>
            {item.zh}
          </option>
        ))}
      </select>
      {definition && (
        <>
          <p className="text-xs text-muted-foreground">{definition.description.zh}</p>
          <label htmlFor={`entity-type-${row.id}`} className="block text-sm">
            类型
          </label>
          <select
            id={`entity-type-${row.id}`}
            className="entry-request-row__entity"
            value={type || definition.defaultType}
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
        </>
      )}
      <label htmlFor={`entity-url-${row.id}`} className="block text-sm">
        官方页面
      </label>
      <Input
        id={`entity-url-${row.id}`}
        value={officialUrl}
        maxLength={2048}
        onChange={(event) => setOfficialUrl(event.target.value)}
      />
      <p className="text-xs text-muted-foreground">
        只建最小条目；简介、标签等在“编辑条目”里补充，事实仍走抽取和审核。
      </p>
      <DirectoryFields
        value={directory}
        onChange={setDirectory}
        kind={type || definition?.defaultType || ""}
      />
      {error && <p className="text-sm text-destructive">{error}</p>}
      <div className="flex flex-wrap gap-2">
        <Button type="button" onClick={() => void create()} disabled={!category}>
          <Plus aria-hidden="true" />
          建条目并完成请求
        </Button>
        <Button type="button" variant="outline" onClick={onDone}>
          <X aria-hidden="true" />
          取消
        </Button>
      </div>
    </fieldset>
  );
}
