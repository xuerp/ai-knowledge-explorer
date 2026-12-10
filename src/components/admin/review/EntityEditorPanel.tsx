import { useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useEntities } from "@/hooks/use-knowledge";
import {
  changedFields,
  entityFormValues,
  formProblems,
  type EntityFormValues,
} from "@/domain/entity-form";
import { MODEL_STAGE_OPTIONS, categoryDefinition, entityCategory } from "@/domain/taxonomy";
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
  const [query, setQuery] = useState("");
  const [entityId, setEntityId] = useState("");
  const [creating, setCreating] = useState(false);
  // Kept here: a save reloads the entry and remounts the form below.
  const [notice, setNotice] = useState("");
  const entity = entities.find((item) => item.id === entityId);
  const matches = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return entities
      .filter((item) =>
        [item.name.zh, item.name.en, item.slug, ...(item.aliases ?? [])].some((value) =>
          value.toLowerCase().includes(needle),
        ),
      )
      .slice(0, 200);
  }, [entities, query]);
  return (
    <section id="entity-editor" className="scroll-mt-6 paper-card p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="font-serif text-2xl font-semibold">编辑条目</h2>
          <p className="mt-2 max-w-3xl text-sm text-muted-foreground">
            改名称、分类、系列、发布阶段、下线日期、替代型号、规格和别名。只提交你改过的字段，已发布的事实和资料正文不变，每次保存记入审计日志。
          </p>
        </div>
        <Button type="button" variant="outline" onClick={() => setCreating((value) => !value)}>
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
          <div className="mt-4 grid gap-2 md:grid-cols-2">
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
              {matches.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name.en} · {categoryDefinition(entityCategory(item)).zh}
                  {item.release ? ` · ${stageName(item.release.stage)}` : ""}
                </option>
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
  const fields = changedFields(entity, values, newLine ?? "");
  const problems = formProblems(entity, values);
  if (newLine !== null && newLine.trim().length < 2) problems.push("请填写新产品线的名称。");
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
            。如果改错了，可以撤销；在下方手动改阶段也会替换这次自动修改。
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
            撤销自动修改
          </Button>
        </div>
      )}
      <h3 className="entity-editor__heading">基本信息</h3>
      <BasicFields entity={entity} values={values} set={set} />
      {entity.release && (
        <>
          <h3 className="entity-editor__heading">版本与可用性</h3>
          <ReleaseFields
            entity={entity}
            entities={entities}
            values={values}
            set={set}
            newLine={newLine}
            setNewLine={setNewLine}
          />
        </>
      )}
      {entity.type === "model" && (
        <>
          <h3 className="entity-editor__heading">规格摘要</h3>
          <SpecFields values={values} set={set} />
        </>
      )}
      <div className="entity-editor__field mt-4">
        <label htmlFor="edit-reason">修改原因（选填）</label>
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
          {busy ? "正在保存…" : count ? `保存 ${count} 处修改` : "没有修改"}
        </Button>
        {count > 0 && (
          <Button
            type="button"
            variant="ghost"
            onClick={() => {
              setValues(entityFormValues(entity));
              setNewLine(null);
            }}
          >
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
