import { DIRECTORIES, USE_GROUPS, USE_OPTIONS } from "@/domain/taxonomy";
import type { KnowledgeSearch } from "@/domain/knowledge-browse";
import { useApp } from "@/lib/app-state";

export function DirectoryFilters({
  search,
  update,
  counts,
}: {
  search: KnowledgeSearch;
  update: (value: Partial<KnowledgeSearch>) => void;
  counts: Record<string, number>;
}) {
  const { t, lang } = useApp();
  const active =
    search.directory ??
    (search.category === "model" ? "models" : search.category === "all" ? "all" : "");
  const group = DIRECTORIES.find((g) => g.id === active);
  const selected = search.uses?.split(",") ?? [];
  const clear = {
    category: "all",
    directory: "all",
    subtype: undefined,
    uses: undefined,
    life: undefined,
    kind: "all",
    region: "all",
    signal: "all",
    q: "",
  } as const;
  function toggle(id: string) {
    update({
      uses: (selected.includes(id) ? selected.filter((x) => x !== id) : [...selected, id]).join(
        ",",
      ),
    });
  }
  return (
    <section
      className="mb-4 grid min-w-0 gap-5 border-b border-border py-5 text-sm"
      aria-label={t("实体目录", "Directory")}
    >
      <div className="flex flex-wrap gap-x-2 gap-y-3">
        {[{ id: "all", zh: "全部", en: "All" }, ...DIRECTORIES].map((item) => (
          <button
            key={item.id}
            type="button"
            aria-pressed={active === item.id}
            className="rounded-md px-3 py-2 font-medium hover:bg-muted aria-pressed:bg-signal aria-pressed:text-white"
            onClick={() =>
              update({ directory: item.id, subtype: undefined, kind: "all", signal: "all" })
            }
          >
            {item[lang]}{" "}
            <span className="ml-1 tabular-nums opacity-80">{counts[item.id] ?? 0}</span>
          </button>
        ))}
      </div>
      <div className="flex flex-wrap items-center gap-3">
        {group && (
          <select
            className="rounded-md border bg-background px-3 py-2"
            aria-label={t("子类型", "Subtype")}
            value={search.subtype ?? ""}
            onChange={(e) => update({ directory: active, subtype: e.target.value })}
          >
            <option value="">{t("全部子类型", "All subtypes")}</option>
            {group.subtypes.map((s) => (
              <option key={s.id} value={s.id}>
                {s[lang]}
              </option>
            ))}
          </select>
        )}
        <select
          className="rounded-md border bg-background px-3 py-2"
          aria-label={t("生命周期", "Lifecycle")}
          value={search.life ?? ""}
          onChange={(e) => update({ life: e.target.value })}
        >
          <option value="">{t("全部状态", "All statuses")}</option>
          <option value="current">{t("排除历史", "Exclude historical")}</option>
          <option value="history">{t("历史与已下线", "Historical and retired")}</option>
        </select>
        <button
          type="button"
          className="rounded-md px-3 py-2 text-muted-foreground hover:bg-muted aria-pressed:bg-signal aria-pressed:text-white"
          aria-pressed={active === "pending"}
          onClick={() =>
            update({ directory: "pending", subtype: undefined, kind: "all", signal: "all" })
          }
        >
          {t("待分类", "Unclassified")} · {counts.pending ?? 0}
        </button>
        <button
          type="button"
          className="ml-auto px-2 py-2 text-signal"
          onClick={() => update(clear)}
        >
          {t("清除全部筛选", "Clear filters")}
        </button>
      </div>
      <details className="min-w-0">
        <summary className="cursor-pointer font-medium">
          {t("按用途筛选", "Filter by use")}{" "}
          <span className="ml-2 text-xs font-normal text-muted-foreground">
            {t("可多选，匹配任一项", "Match any selection")}
          </span>
        </summary>
        <div className="mt-4 grid gap-4">
          {USE_GROUPS.map((g) => (
            <fieldset key={g.id} className="grid gap-2 sm:grid-cols-[9rem_1fr]">
              <span className="text-muted-foreground">{g[lang]}</span>
              <div className="flex flex-wrap gap-x-5 gap-y-3">
                {g.items.map((u) => (
                  <label className="flex items-center gap-2" key={u.id}>
                    <input
                      type="checkbox"
                      checked={selected.includes(u.id)}
                      onChange={() => toggle(u.id)}
                    />
                    {u[lang]}
                  </label>
                ))}
              </div>
            </fieldset>
          ))}
        </div>
      </details>
      {!!selected.length && (
        <div className="flex flex-wrap gap-2">
          {USE_OPTIONS.filter((u) => selected.includes(u.id)).map((u) => (
            <button
              type="button"
              className="rounded-md bg-muted px-3 py-2"
              key={u.id}
              onClick={() => toggle(u.id)}
            >
              {u[lang]} ×
            </button>
          ))}
        </div>
      )}
    </section>
  );
}
