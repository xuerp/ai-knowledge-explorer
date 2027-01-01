import { ArrowLeft, Plus, Save, Undo2, X } from "lucide-react";
import { DirectoryFields } from "@/components/knowledge/DirectoryFields";
import type { EntityDirectory } from "@/domain/types";
import { directoryOf } from "@/domain/taxonomy";
import { useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Input } from "@/components/ui/input";
import { useEntities } from "@/hooks/use-knowledge";
import {
  changedFields,
  entityFormValues,
  formProblems,
  type EntityFormValues,
} from "@/domain/entity-form";
import {
  ENTITY_CATEGORIES,
  MODEL_STAGE_OPTIONS,
  categoryDefinition,
  entityCategory,
  type EntityCategory,
} from "@/domain/taxonomy";
import type { Entity } from "@/domain/types";
import { adminApi } from "@/services/admin-api";

import { BasicFields, ReleaseFields, SpecFields } from "./EntityEditorFields";
import { NewEntityForm } from "./NewEntityForm";

const stageName = (id?: string) => MODEL_STAGE_OPTIONS.find((item) => item.id === id)?.zh ?? id;

/**
 * Edit any catalog entry through fields: name, category, family, stage,
 * shutdown date, successor, specs and aliases. Only changed fields are sent;
 * the server checks them together and writes one audit entry per save.
 */
export function EntityEditorPanel({ token }: { token: string }) {
  const catalog = useEntities();
  const entities = useMemo(() => catalog.data ?? [], [catalog.data]);
  const [pending, setPending] = useState(false);
  const [query, setQuery] = useState("");
  const [category, setCategory] = useState<EntityCategory | "all">("all");
  const [entityId, setEntityId] = useState("");
  const [creating, setCreating] = useState(false);
  // Kept here: a save reloads the entry and remounts the form below.
  const [notice, setNotice] = useState("");
  const entity = entities.find((item) => item.id === entityId);
  const matches = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return entities
      .filter((item) => !pending || !directoryOf(item).group)
      .filter((item) => category === "all" || entityCategory(item) === category)
      .filter((item) =>
        [item.name.zh, item.name.en, item.slug, ...(item.aliases ?? [])].some((value) =>
          value.toLowerCase().includes(needle),
        ),
      )
      .slice(0, 300);
  }, [entities, query, category, pending]);
  // One option group per category; models are grouped again by family.
  const groups = useMemo(() => {
    const names = new Map(entities.map((item) => [item.id, item.name.zh]));
    const byLabel = new Map<string, Entity[]>();
    for (const item of matches) {
      const kind = categoryDefinition(entityCategory(item)).zh;
      const family = item.type === "model" ? names.get(item.familyId ?? item.id) : undefined;
      const label = family ? `${kind} · ${family}` : kind;
      byLabel.set(label, [...(byLabel.get(label) ?? []), item]);
    }
    return [...byLabel.entries()];
  }, [entities, matches]);
  return (
    <section id="entity-editor" className="scroll-mt-6 paper-card p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="font-serif text-2xl font-semibold">编辑条目</h2>
          <p className="mt-1 text-sm text-muted-foreground">
            切换分栏会保留修改。保存时一起提交已改字段并记入审计日志，不影响已发布的事实和资料正文。
          </p>
        </div>
        <Button type="button" variant="outline" onClick={() => setCreating((value) => !value)}>
          {creating ? <ArrowLeft aria-hidden="true" /> : <Plus aria-hidden="true" />}
          {creating ? "返回编辑" : "新建条目"}
        </Button>
      </div>
      {creating ? (
        <NewEntityForm
          token={token}
          entities={entities}
          onCreated={(created) => {
            void catalog.refetch();
            setCreating(false);
            setEntityId(created.id);
            setNotice(`已新建 ${created.name.en}，可以继续补充下面的字段。`);
          }}
        />
      ) : (
        <>
          <label className="mt-5 flex items-center gap-2">
            <input
              type="checkbox"
              checked={pending}
              onChange={(e) => setPending(e.target.checked)}
            />
            仅看缺少一级目录的条目
          </label>
          <p className="mt-1 text-sm text-muted-foreground">
            下方按条目类型和型号系列分组。选择条目后，可在「目录与用途」中补充一级目录。
          </p>
          <div className="mt-2 grid gap-2 md:grid-cols-[12rem_1fr_1fr]">
            <select
              aria-label="按分类筛选"
              className="entry-request-row__entity"
              value={category}
              onChange={(event) => {
                setCategory(event.target.value as EntityCategory | "all");
                setEntityId("");
                setNotice("");
              }}
            >
              <option value="all">全部分类</option>
              {ENTITY_CATEGORIES.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.zh}
                </option>
              ))}
            </select>
            <Input
              aria-label="搜索条目"
              placeholder="搜索名称或别名，例如 Opus 4.8、Dify"
              value={query}
              maxLength={120}
              onChange={(event) => setQuery(event.target.value)}
            />
            <select
              aria-label="选择条目"
              className="entry-request-row__entity"
              value={entityId}
              onChange={(event) => {
                setEntityId(event.target.value);
                setNotice("");
              }}
            >
              <option value="">选择条目（{matches.length}）</option>
              {groups.map(([label, items]) => (
                <optgroup key={label} label={label}>
                  {items.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name.en}
                      {item.release ? ` · ${stageName(item.release.stage)}` : ""}
                    </option>
                  ))}
                </optgroup>
              ))}
            </select>
          </div>
          {entity && (
            <EntityForm
              key={`${entity.id}:${entity.lastUpdatedAt}`}
              token={token}
              entity={entity}
              entities={entities}
              onSaved={(text) => {
                setNotice(text);
                void catalog.refetch();
              }}
            />
          )}
          {notice && (
            <p role="status" className="mt-3 text-sm text-verified">
              {notice}
            </p>
          )}
        </>
      )}
    </section>
  );
}
function EntityForm({
  token,
  entity,
  entities,
  onSaved,
}: {
  token: string;
  entity: Entity;
  entities: Entity[];
  onSaved: (message: string) => void;
}) {
  const [values, setValues] = useState<EntityFormValues>(() => entityFormValues(entity));
  const [newLine, setNewLine] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const set = <K extends keyof EntityFormValues>(key: K, value: EntityFormValues[K]) =>
    setValues((current) => ({ ...current, [key]: value }));
  const [directory, setDirectory] = useState<EntityDirectory | null | undefined>(entity.directory);
  const changed = directory !== entity.directory;
  const fields = { ...changedFields(entity, values, newLine ?? ""), ...(changed && { directory }) };
  const problems = formProblems(entity, values);
  if (newLine !== null && newLine.trim().length < 2) problems.push("请填写新产品线的名称。");
  if (changed && !reason.trim()) problems.push("请填写目录变更原因。");
  const count = Object.keys(fields).length;
  const update = entity.release?.lifecycleUpdate;

  async function run(action: () => Promise<Entity>, done: string) {
    setBusy(true);
    setError("");
    try {
      await action();
      onSaved(done);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "保存失败，请刷新后重试。");
    } finally {
      setBusy(false);
    }
  }

  return (
    <fieldset disabled={busy} className="entity-editor mt-5">
      {update && (
        <div className="entity-editor__notice">
          <p>
            {update.appliedAt} 由审核通过的官方事实自动改为“{stageName(entity.release?.stage)}”
            {update.sourceUrl && (
              <>
                （
                <a href={update.sourceUrl} target="_blank" rel="noreferrer">
                  来源
                </a>
                ）
              </>
            )}
            。如果改错了，可以撤销；在“版本与可用性”里手动改阶段也会替换这次自动修改。
          </p>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() =>
              void run(
                () => adminApi.revertLifecycle(token, entity.id),
                "已撤销自动修改，恢复到之前的阶段。",
              )
            }
          >
            <Undo2 aria-hidden="true" />
            撤销自动修改
          </Button>
        </div>
      )}
      <Tabs defaultValue="basic">
        <TabsList aria-label="条目信息" className="h-auto max-w-full flex-wrap justify-start">
          <TabsTrigger value="basic">基本信息</TabsTrigger>
          {entity.release && <TabsTrigger value="release">版本与可用性</TabsTrigger>}
          {entity.type === "model" && <TabsTrigger value="spec">规格摘要</TabsTrigger>}
        </TabsList>
        <TabsContent value="basic" className="mt-5">
          <BasicFields entity={entity} values={values} set={set} />
        </TabsContent>
        {entity.release && (
          <TabsContent value="release" className="mt-5">
            <ReleaseFields
              entity={entity}
              entities={entities}
              values={values}
              set={set}
              newLine={newLine}
              setNewLine={setNewLine}
            />
          </TabsContent>
        )}
        {entity.type === "model" && (
          <TabsContent value="spec" className="mt-5">
            <SpecFields values={values} set={set} />
          </TabsContent>
        )}
      </Tabs>
      <DirectoryFields
        editing
        previous={entity.directory}
        kind={values.type}
        entities={entities.filter((e) => e.id !== entity.id)}
        value={directory}
        onChange={setDirectory}
      />
      <div className="entity-editor__field mt-4">
        <label htmlFor="edit-reason">修改原因（目录变更必填）</label>
        <Input
          id="edit-reason"
          value={reason}
          maxLength={500}
          placeholder="例如：官方弃用页写明 12 月 31 日下线，替代为 Opus 4.8"
          onChange={(event) => setReason(event.target.value)}
        />
      </div>
      {problems.length > 0 && count > 0 && (
        <ul role="alert" className="entity-editor__problems">
          {problems.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      )}
      <div className="entity-editor__actions">
        <Button
          type="button"
          disabled={count === 0 || problems.length > 0}
          onClick={() =>
            void run(
              () =>
                adminApi.editEntity(token, entity.id, {
                  fields,
                  expectedUpdatedAt: entity.lastUpdatedAt,
                  ...(reason.trim() ? { reason: reason.trim() } : {}),
                }),
              `已保存 ${count} 处修改。`,
            )
          }
        >
          <Save aria-hidden="true" />
          {busy ? "正在保存…" : count ? `保存 ${count} 处修改` : "没有修改"}
        </Button>
        {count > 0 && (
          <Button
            type="button"
            variant="ghost"
            onClick={() => {
              setDirectory(entity.directory);
              setValues(entityFormValues(entity));
              setNewLine(null);
            }}
          >
            <X aria-hidden="true" />
            放弃修改
          </Button>
        )}
      </div>
      {error && (
        <p role="alert" className="mt-3 text-sm text-destructive">
          {error}
        </p>
      )}
    </fieldset>
  );
}
