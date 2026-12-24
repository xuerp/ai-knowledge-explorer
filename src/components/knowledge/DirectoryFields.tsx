import { DIRECTORIES, DIRECTORY_RELATIONS, USE_GROUPS, USE_OPTIONS } from "@/domain/taxonomy";
import type { Entity, EntityDirectory, DirectoryRelation } from "@/domain/types";

const control = "min-w-0 w-full rounded-md border bg-background px-3 py-2 text-sm";
function description(value: EntityDirectory | null | undefined, entities: Entity[]) {
  const group = DIRECTORIES.find((g) => g.id === value?.directoryId);
  if (!value || !group) return "按旧资料映射，无法确认时待分类";
  return [
    group.zh,
    group.subtypes.find((s) => s.id === value.subtypeId)?.zh,
    ...USE_OPTIONS.filter((u) => value.useIds.includes(u.id)).map((u) => u.zh),
    ...value.evidenceRefs,
    ...value.relations.map((r) =>
      [
        DIRECTORY_RELATIONS.find((k) => k.id === r.kind)?.zh,
        entities.find((e) => e.id === r.targetId)?.name.zh,
        r.validFrom,
        r.validUntil,
        r.evidenceRef,
      ]
        .filter(Boolean)
        .join(" "),
    ),
  ]
    .filter(Boolean)
    .join(" · ");
}

export function DirectoryFields({
  value,
  onChange,
  kind,
  entities = [],
  previous,
  editing = false,
}: {
  value?: EntityDirectory | null;
  onChange: (v: EntityDirectory | null) => void;
  kind: string;
  entities?: Entity[];
  previous?: EntityDirectory;
  editing?: boolean;
}) {
  const group = DIRECTORIES.find((g) => g.id === value?.directoryId);
  const change = (patch: Partial<EntityDirectory>) => {
    if (value) onChange({ ...value, ...patch });
  };
  const link = (i: number, patch: Partial<DirectoryRelation>) =>
    change({ relations: value?.relations.map((r, n) => (n === i ? { ...r, ...patch } : r)) });
  return (
    <fieldset className="my-5 grid min-w-0 gap-5 border-y py-5 text-sm">
      <legend className="font-semibold">目录与用途</legend>
      <div className="grid gap-4 sm:grid-cols-2">
        <label className="grid gap-2">
          一级目录
          <select
            className={control}
            value={value?.directoryId ?? ""}
            onChange={(e) =>
              onChange(
                e.target.value
                  ? {
                      directoryId: e.target.value,
                      subtypeId: null,
                      useIds: value?.useIds ?? [],
                      evidenceRefs: value?.evidenceRefs ?? [],
                      relations: value?.relations ?? [],
                    }
                  : null,
              )
            }
          >
            <option value="">{previous ? "清除人工分类，恢复兼容映射" : "暂不确认"}</option>
            {DIRECTORIES.filter((g) => g.types.includes(kind)).map((g) => (
              <option key={g.id} value={g.id}>
                {g.zh}
              </option>
            ))}
          </select>
        </label>
        {group && (
          <label className="grid gap-2">
            子类型
            <select
              className={control}
              value={value?.subtypeId ?? ""}
              onChange={(e) => change({ subtypeId: e.target.value || null })}
            >
              <option value="">仅确认一级</option>
              {group.subtypes
                .filter((s) => (s.types as string[]).includes(kind))
                .map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.zh}
                  </option>
                ))}
            </select>
          </label>
        )}
      </div>
      {value && (
        <>
          {!group?.types.includes(kind) && (
            <strong role="alert">目录与所选类型不兼容，请重新确认。</strong>
          )}
          <label className="grid gap-2">
            分类与用途依据（选填）
            <textarea
              className={control}
              placeholder="每行一个公开 HTTPS 链接"
              value={value.evidenceRefs.join("\n")}
              onChange={(e) => change({ evidenceRefs: e.target.value.split("\n") })}
            />
          </label>
          {USE_GROUPS.map((g) => (
            <div key={g.id} className="grid gap-2">
              <span className="text-muted-foreground">{g.zh}</span>
              <div className="flex flex-wrap gap-x-5 gap-y-3">
                {g.items.map((u) => (
                  <label className="flex items-center gap-2" key={u.id}>
                    <input
                      type="checkbox"
                      checked={value.useIds.includes(u.id)}
                      onChange={(e) =>
                        change({
                          useIds: e.target.checked
                            ? [...value.useIds, u.id]
                            : value.useIds.filter((id) => id !== u.id),
                        })
                      }
                    />
                    {u.zh}
                  </label>
                ))}
              </div>
            </div>
          ))}
          {editing && (
            <div className="grid gap-4">
              {value.relations.map((r, i) => (
                <div
                  key={i}
                  className="grid min-w-0 gap-3 rounded-md bg-muted/40 p-4 sm:grid-cols-2"
                >
                  <select
                    aria-label="关系"
                    className={control}
                    value={r.kind}
                    onChange={(e) => link(i, { kind: e.target.value })}
                  >
                    {DIRECTORY_RELATIONS.map((k) => (
                      <option key={k.id} value={k.id}>
                        {k.zh}
                      </option>
                    ))}
                  </select>
                  <select
                    aria-label="关联对象"
                    className={control}
                    value={r.targetId}
                    onChange={(e) => link(i, { targetId: e.target.value })}
                  >
                    <option value="">选择关联对象</option>
                    {entities.map((e) => (
                      <option key={e.id} value={e.id}>
                        {e.name.zh} · {e.slug}
                      </option>
                    ))}
                  </select>
                  <label>
                    生效日期
                    <input
                      className={control}
                      type="date"
                      value={r.validFrom ?? ""}
                      onChange={(e) => link(i, { validFrom: e.target.value || null })}
                    />
                  </label>
                  <label>
                    结束日期
                    <input
                      className={control}
                      type="date"
                      value={r.validUntil ?? ""}
                      onChange={(e) => link(i, { validUntil: e.target.value || null })}
                    />
                  </label>
                  <input
                    aria-label="关系证据"
                    placeholder="公开 HTTPS 证据链接"
                    className={control}
                    value={r.evidenceRef}
                    onChange={(e) => link(i, { evidenceRef: e.target.value })}
                  />
                  <button
                    type="button"
                    onClick={() => change({ relations: value.relations.filter((_, n) => n !== i) })}
                  >
                    移除关系
                  </button>
                </div>
              ))}
              <button
                className="justify-self-start text-signal"
                type="button"
                onClick={() =>
                  change({
                    relations: [
                      ...value.relations,
                      { kind: DIRECTORY_RELATIONS[0].id, targetId: "", evidenceRef: "" },
                    ],
                  })
                }
              >
                ＋ 添加关系
              </button>
            </div>
          )}
        </>
      )}
      {editing && value !== previous && (
        <div className="grid gap-2 break-words bg-muted/40 p-4 leading-6 [overflow-wrap:anywhere]">
          <strong>目录变更预览</strong>
          <p>原记录 · {description(previous, entities)}</p>
          <p>保存后 · {description(value, entities)}</p>
        </div>
      )}
    </fieldset>
  );
}
