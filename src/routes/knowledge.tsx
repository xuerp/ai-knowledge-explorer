import { createFileRoute, Link, useNavigate } from "@tanstack/react-router";
import { useMemo } from "react";
import { Check, CheckCircle2, Search, Sparkles } from "lucide-react";
import { AppShell } from "@/components/layout/AppShell";
import { DirectoryFilters } from "@/components/knowledge/DirectoryFilters";
import { EntryRequestDialog } from "@/components/knowledge/EntryRequestDialog";
import { DemoBadge, WorkspaceHeader } from "@/components/common";
import { DataStatePanel } from "@/components/data-state";
import type { Entity, KnowledgeSnapshot } from "@/domain/types";
import { useApp, pick } from "@/lib/app-state";
import { modelDisplayName } from "@/lib/model-display";
import { ENTITY_TYPE_LABELS } from "@/domain/labels";
import {
  DIRECTORIES,
  directoryOf,
  isVersion,
  MODEL_KINDS,
  categoryDefinition,
  modelKind,
} from "@/domain/taxonomy";
import {
  familyGroups,
  directoryMatches,
  directoryCounts,
  historical,
  inCategory,
  knowledgeKeywordMatches,
  parseKnowledgeSearch,
  validateKnowledgeSearch,
  knowledgeBrowseHref,
  type KnowledgeSignal as SignalFilter,
  type KnowledgeSearch,
} from "@/domain/knowledge-browse";
import { useKnowledgeSnapshot } from "@/hooks/use-knowledge";

export const Route = createFileRoute("/knowledge")({
  validateSearch: validateKnowledgeSearch,
  head: () => ({
    meta: [
      { title: "知识库 · AI Radar" },
      {
        name: "description",
        content: "AI Radar 知识库：搜索、分类与筛选模型、Agent、框架、论文与评测。",
      },
      { property: "og:title", content: "AI Radar · 知识库" },
      { property: "og:description", content: "所有 AI 实体的搜索与浏览入口。" },
    ],
  }),
  component: KnowledgePage,
});

const ANCHOR_SLUGS = ["gpt", "claude", "gemini"];

const SIGNAL_FILTERS: Array<{
  id: SignalFilter;
  zh: string;
  en: string;
  terms: string[];
}> = [
  { id: "all", zh: "全部", en: "All", terms: [] },
  { id: "multimodal", zh: "多模态", en: "Multimodal", terms: ["多模态", "multimodal"] },
  { id: "context", zh: "长上下文", en: "Long context", terms: ["上下文", "context"] },
  { id: "open", zh: "开源", en: "Open source", terms: ["开源", "open"] },
];

function KnowledgePage() {
  const { t } = useApp();
  const snapshotQuery = useKnowledgeSnapshot();
  if (!snapshotQuery.data) {
    return (
      <AppShell>
        <div className="page-container">
          <DataStatePanel
            kind={snapshotQuery.unavailableKind}
            title={
              snapshotQuery.error
                ? t("知识数据暂不可用", "Knowledge data is unavailable")
                : t("正在加载知识数据", "Loading knowledge data")
            }
            description={t("正在读取已收录资料。", "Loading cataloged material.")}
            onRetry={snapshotQuery.error ? () => void snapshotQuery.refetch() : undefined}
          />
        </div>
      </AppShell>
    );
  }
  return <KnowledgeContent snapshot={snapshotQuery.data} />;
}

function KnowledgeContent({ snapshot }: { snapshot: KnowledgeSnapshot }) {
  const { t, lang } = useApp();
  const search = Route.useSearch();
  const { q: query, category, region, signal, kind } = search;
  const navigate = useNavigate({ from: "/knowledge" });
  const updateSearch = (patch: Partial<KnowledgeSearch>) => {
    void navigate({
      search: parseKnowledgeSearch({ ...search, ...patch }),
      replace: "q" in patch && Object.keys(patch).length === 1,
      resetScroll: false,
      hash: "",
    });
  };
  const setQuery = (q: string) => updateSearch({ q });
  const setRegion = (region: KnowledgeSearch["region"]) => updateSearch({ region });
  const setSignal = (signal: SignalFilter) => updateSearch({ signal });
  const browse = knowledgeBrowseHref(search);
  const entities = useMemo(
    () => [...new Map(snapshot.entities.map((e) => [e.id, e])).values()],
    [snapshot.entities],
  );
  const totals = useMemo(() => directoryCounts(entities), [entities]);

  const candidates = useMemo(() => {
    const keyword = query.trim().toLowerCase();
    const filter = SIGNAL_FILTERS.find((item) => item.id === signal);

    return (entities ?? []).filter((entity) => {
      if (!directoryMatches(entity, { ...search, directory: undefined, subtype: undefined }))
        return false;
      if (region === "domestic" && !isDomestic(entity)) return false;
      if (region === "overseas" && isDomestic(entity)) return false;

      const searchable = [
        entity.name.zh,
        entity.name.en,
        entity.summary.zh,
        entity.summary.en,
        ...(entity.aliases ?? []),
        ...entity.tags,
        ...(entity.capabilities ?? []).flatMap((item) => [item.zh, item.en]),
      ]
        .join(" ")
        .toLowerCase();

      if (keyword && !knowledgeKeywordMatches(entity, keyword, searchable)) return false;
      if (
        filter &&
        filter.terms.length > 0 &&
        !filter.terms.some((term) => searchable.includes(term))
      ) {
        return false;
      }
      return true;
    });
  }, [entities, query, region, signal, search]);
  function resultsFor(view: KnowledgeSearch) {
    return candidates.filter((e) => {
      if (view.kind !== "all" && modelKind(e) !== view.kind) return false;
      if (!view.directory && !inCategory(e, view.category)) return false;
      if (!directoryMatches(e, view)) return false;
      return (
        !isVersion(e) ||
        !!(
          view.q.trim() ||
          view.kind !== "all" ||
          view.life ||
          view.uses ||
          view.subtype ||
          totals.orphan.includes(e)
        )
      );
    });
  }
  const filtered = resultsFor(search);
  const counts: Record<string, number> = {};
  for (const id of ["all", "pending", ...DIRECTORIES.map((g) => g.id)]) {
    counts[id] =
      search.directory === id
        ? filtered.length
        : resultsFor({ ...search, directory: id, subtype: undefined, kind: "all" }).length;
  }
  const kindCounts: Record<string, number> = {};
  for (const item of MODEL_KINDS)
    kindCounts[item.id] = resultsFor({ ...search, kind: item.id }).length;
  const versions = filtered.filter(isVersion);
  const top = filtered.length - versions.length;
  const familyIds = new Set(
    filtered.filter((e) => e.type === "model" && !isVersion(e)).map((e) => e.id),
  );
  for (const v of versions) {
    if (v.familyId && !totals.orphan.includes(v)) familyIds.add(v.familyId);
  }
  const versionCount =
    versions.length +
    entities.filter(
      (e) =>
        isVersion(e) &&
        familyIds.has(e.familyId ?? "") &&
        !versions.includes(e) &&
        !search.q &&
        !search.subtype &&
        !search.uses &&
        !search.life &&
        search.kind === "all",
    ).length;

  const anchors = filtered.filter(
    (entity) => kind === "all" && entity.type === "model" && ANCHOR_SLUGS.includes(entity.slug),
  );
  const remaining =
    category === "model" && kind === "all"
      ? filtered.filter((entity) => !ANCHOR_SLUGS.includes(entity.slug))
      : filtered;
  const lastUpdated = [...entities]
    .map((entity) => entity.lastUpdatedAt)
    .filter(Boolean)
    .sort((a, b) => b.localeCompare(a))[0];

  const current = search.directory
    ? DIRECTORIES.find((g) => g.id === search.directory)
    : category === "all"
      ? undefined
      : categoryDefinition(category);
  const currentKind = MODEL_KINDS.find((item) => item.id === kind);
  const groups = [
    ...[...DIRECTORIES, { id: "pending", zh: "待分类", en: "Unclassified" }].map((g) => ({
      title: g[lang],
      entities: remaining.filter(
        (e) => !isVersion(e) && (directoryOf(e).group?.id ?? "pending") === g.id,
      ),
    })),
    ...familyGroups(versions, entities).map(({ family, entities }) => ({
      title: family.name[lang],
      entities,
    })),
    {
      title: t("系列待核实", "Family unverified"),
      entities: versions.filter((v) => totals.orphan.includes(v)),
    },
  ].filter((g) => g.entities.length);

  return (
    <AppShell>
      <div className="knowledge-landing workspace-page">
        <div className="knowledge-landing__container">
          <WorkspaceHeader
            title={t("知识库", "Knowledge base")}
            description={t(
              "从模型、工具、评测与组织出发，查清能力边界和证据来源。",
              "Explore models, tools, evaluations and organizations with traceable evidence.",
            )}
            actions={
              <div className="knowledge-landing__search">
                <Search aria-hidden="true" />
                <input
                  value={query}
                  onChange={(event) => setQuery(event.target.value)}
                  placeholder={t("搜索知识库", "Search knowledge base")}
                  aria-label={t("搜索知识库", "Search knowledge base")}
                />
              </div>
            }
          />

          <DirectoryFilters search={search} update={updateSearch} counts={counts} />
          <p className="mb-4 text-sm text-muted-foreground">
            {t(
              `目录条目 ${totals.top} · 具体型号 ${totals.versions} · 实体总数 ${totals.total} · 系列待核实 ${totals.orphan.length}`,
              `${totals.top} entries · ${totals.versions} versions · ${totals.total} entities · ${totals.orphan.length} unassigned`,
            )}
          </p>
          <details
            className="mb-4 border-b pb-4 text-sm"
            open={region !== "all" || signal !== "all" || kind !== "all"}
          >
            <summary className="cursor-pointer font-medium">
              {category === "model"
                ? t("地区、特性与旧型号类别", "Region, features and legacy kind")
                : t("地区筛选", "Filter by region")}
            </summary>
            <section className="knowledge-landing__filters" aria-label={t("筛选", "Filters")}>
              <div
                className="knowledge-landing__filter-group"
                role="group"
                aria-label={t("地区", "Region")}
              >
                <span aria-hidden="true">{t("地区", "Region")}</span>
                <div className="knowledge-landing__filter-options">
                  {(["all", "domestic", "overseas"] as const).map((item) => (
                    <button
                      type="button"
                      key={item}
                      className={region === item ? "is-active" : undefined}
                      aria-pressed={region === item}
                      onClick={() => setRegion(item)}
                    >
                      {region === item && <Check aria-hidden="true" />}
                      {item === "all"
                        ? t("全部地区", "All regions")
                        : item === "domestic"
                          ? t("国内", "Domestic")
                          : t("海外", "Overseas")}
                    </button>
                  ))}
                </div>
              </div>
              {category === "model" && (
                <div
                  className="knowledge-landing__filter-group"
                  role="group"
                  aria-label={t("模型条件", "Model criteria")}
                >
                  <span aria-hidden="true">{t("特性", "Features")}</span>
                  <div className="knowledge-landing__filter-options">
                    {SIGNAL_FILTERS.filter((item) => item.id !== "all").map((item) => (
                      <button
                        type="button"
                        key={item.id}
                        className={signal === item.id ? "is-active" : undefined}
                        aria-pressed={signal === item.id}
                        onClick={() => setSignal(signal === item.id ? "all" : item.id)}
                      >
                        {signal === item.id && <Check aria-hidden="true" />}
                        {t(item.zh, item.en)}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              {category === "model" && (
                <div
                  className="knowledge-landing__filter-group"
                  role="group"
                  aria-label={t("模型类别", "Model kind")}
                >
                  <span aria-hidden="true">{t("旧型号类别", "Legacy kind")}</span>
                  <div className="knowledge-landing__filter-options">
                    {MODEL_KINDS.filter((item) => kindCounts[item.id] || kind === item.id).map(
                      (item) => (
                        <button
                          type="button"
                          key={item.id}
                          className={kind === item.id ? "is-active" : undefined}
                          aria-pressed={kind === item.id}
                          onClick={() => updateSearch({ kind: kind === item.id ? "all" : item.id })}
                        >
                          {kind === item.id && <Check aria-hidden="true" />}
                          {t(item.zh, item.en)} <span>({kindCounts[item.id] ?? 0})</span>
                        </button>
                      ),
                    )}
                  </div>
                </div>
              )}
            </section>
          </details>
          <div className="flex flex-wrap items-center justify-end gap-4 text-sm text-muted-foreground">
            <div className="knowledge-landing__freshness">
              <span className="knowledge-landing__freshness-copy">
                <CheckCircle2 aria-hidden="true" />
                <span>{t("内容可追溯", "Traceable evidence")}</span>
                <span>
                  {t("最后更新", "Updated")}{" "}
                  {lastUpdated ? <time dateTime={lastUpdated}>{lastUpdated}</time> : "—"}
                </span>
              </span>
              <DemoBadge mode={snapshot.meta.mode} retrievedAt={snapshot.meta.retrievedAt} />
            </div>
          </div>

          {category === "model" && anchors.length > 0 && (
            <section className="knowledge-landing__section">
              <div className="knowledge-landing__section-heading">
                <h2>{t("常用模型", "Common models")}</h2>
                <span>{t("快速查看主流模型", "Explore popular model families")}</span>
              </div>
              <div className="knowledge-landing__anchors">
                {anchors.map((entity) => (
                  <KnowledgeEntityCard
                    key={entity.id}
                    entity={entity}
                    snapshot={snapshot}
                    browse={browse}
                    prominent
                  />
                ))}
              </div>
            </section>
          )}

          <section className="knowledge-landing__section">
            <div className="knowledge-landing__section-heading">
              <h2>
                {currentKind
                  ? t(`${currentKind.zh}模型`, `${currentKind.en} models`)
                  : category === "model"
                    ? t("模型目录", "Models")
                    : current
                      ? t(current.zh, current.en)
                      : search.directory === "pending"
                        ? t("待分类", "Unclassified")
                        : t("全部实体", "All entities")}
              </h2>
              <span>
                {category === "model"
                  ? t(
                      `${familyIds.size} 个系列，${versionCount} 个具体型号`,
                      `${familyIds.size} families, ${versionCount} versions`,
                    )
                  : t(
                      `${top} 个独立条目，${versions.length} 个具体型号`,
                      `${top} entries, ${versions.length} versions`,
                    )}
              </span>
            </div>
            {filtered.length > 0 ? (
              <div className="knowledge-directory">
                {groups.map((group) => (
                  <section
                    key={group.entities[0].id}
                    className="knowledge-directory__group"
                    data-count={group.entities.length}
                  >
                    {(category === "all" || currentKind || versions.length > 0) && (
                      <header className="knowledge-directory__heading">
                        <h3>
                          {group.title} <span>({group.entities.length})</span>
                        </h3>
                      </header>
                    )}
                    <div
                      className={`knowledge-landing__grid is-${category === "model" && !isVersion(group.entities[0]) ? "model" : "directory"}`}
                    >
                      {group.entities.map((entity) => (
                        <KnowledgeEntityCard
                          key={entity.id}
                          entity={entity}
                          snapshot={snapshot}
                          browse={browse}
                        />
                      ))}
                    </div>
                  </section>
                ))}
              </div>
            ) : (
              <div className="knowledge-landing__empty">
                <strong>{t("没有匹配结果", "No matching results")}</strong>
                <p>
                  {search.uses
                    ? t(
                        "当前条件下没有已核实这些用途的条目。",
                        "No verified uses match these filters.",
                      )
                    : t(
                        "名称或筛选条件未命中，试试清除筛选。",
                        "No name or filter matched. Try clearing filters.",
                      )}
                </p>
                <button
                  type="button"
                  onClick={() => {
                    updateSearch({
                      directory: "all",
                      kind: "all",
                      subtype: undefined,
                      uses: undefined,
                      life: undefined,
                      q: "",
                      region: "all",
                      signal: "all",
                    });
                  }}
                >
                  {t("清除筛选", "Clear filters")}
                </button>
              </div>
            )}
          </section>

          <section className="knowledge-landing__cta">
            <div className="knowledge-landing__cta-copy">
              <h2>{t("没有找到你要研究的对象？", "Can’t find what you want to research?")}</h2>
              <p>
                {t(
                  "提交名称与官方来源，或基于现有证据继续研究。",
                  "Suggest an entry with an official source, or continue your research.",
                )}
              </p>
            </div>
            <div className="knowledge-landing__cta-actions">
              <EntryRequestDialog />
              <Link to="/ask" className="is-secondary">
                {t("进入决策助手", "Open decision assistant")}
                <Sparkles aria-hidden="true" />
              </Link>
            </div>
          </section>
        </div>
      </div>
    </AppShell>
  );
}

function KnowledgeEntityCard({
  entity,
  prominent = false,
  snapshot,
  browse,
}: {
  entity: Entity;
  snapshot: KnowledgeSnapshot;
  browse: string;
  prominent?: boolean;
}) {
  const { t, lang } = useApp();
  const nonModel = entity.type !== "model";
  const sourceIds = new Set(
    (entity.knowledge?.keyPoints ?? []).flatMap((point) => point.sourceIds ?? []),
  );
  const sourceCount = snapshot.evidence.filter((source) => sourceIds.has(source.id)).length;
  // A version takes its family's colour and letter, e.g. every Claude version is orange "C".
  const mark = snapshot.entities.find((item) => item.id === entity.familyId) ?? entity;
  const content = (
    <>
      <div className="knowledge-landing__card-top">
        <span className={`knowledge-landing__mark is-${mark.slug}`} aria-hidden="true">
          {modelInitial(mark)}
        </span>
        <span className="knowledge-landing__region">
          {nonModel
            ? entity.type === "agent"
              ? t("应用", "Application")
              : entity.tags.includes("协议")
                ? t("协议", "Protocol")
                : entity.tags.includes("SDK")
                  ? "SDK"
                  : pick(ENTITY_TYPE_LABELS[entity.type], lang)
            : regionLabel(entity, t)}
        </span>
      </div>
      <h3 style={{ whiteSpace: "normal", overflowWrap: "anywhere" }}>
        {modelDisplayName(entity, lang)}
      </h3>
      {historical(entity) && (
        <strong>
          {entity.release?.stage === "retired"
            ? t("已下线", "Retired")
            : t("历史条目", "Historical")}
        </strong>
      )}
      {isVersion(entity) && !entity.modelKind && !directoryOf(entity).uses.length && (
        <small>{t("型号类别待核实", "Kind unverified")}</small>
      )}
      <p>{pick(entity.summary, lang)}</p>
      {!!directoryOf(entity).uses.length && (
        <div className="flex flex-wrap gap-2 text-xs text-signal">
          {directoryOf(entity).uses.map((u) => (
            <span key={u.id}>{u[lang]}</span>
          ))}
        </div>
      )}
      <div className="knowledge-landing__card-meta">
        <span>
          {nonModel
            ? t(`${sourceCount} 个直接来源`, `${sourceCount} direct sources`)
            : entity.latestVersion || t("已收录", "Catalogued")}
        </span>
        <span>{entity.lastUpdatedAt}</span>
      </div>
      <div className="knowledge-landing__tags">
        {entity.tags.slice(0, 3).map((tag) => (
          <span key={tag}>{tag}</span>
        ))}
      </div>
    </>
  );

  const className = `knowledge-landing__card [overflow-wrap:anywhere]${prominent ? " is-prominent" : ""}${nonModel ? " is-reference" : ""}`;
  if (entity.type === "model") {
    return (
      <Link
        to="/knowledge/model/$slug"
        params={{ slug: entity.slug }}
        search={{ browse }}
        className={className}
      >
        {content}
      </Link>
    );
  }
  return (
    <Link
      to="/knowledge/$type/$slug"
      params={{ type: entity.type, slug: entity.slug }}
      search={{ browse }}
      id={entity.id}
      className={className}
    >
      {content}
    </Link>
  );
}

function modelInitial(entity: Entity) {
  const initials: Record<string, string> = {
    gpt: "G",
    claude: "C",
    gemini: "G",
    deepseek: "DS",
    qwen: "Q",
    kimi: "K",
    doubao: "D",
    ernie: "E",
  };
  if (initials[entity.slug]) return initials[entity.slug];
  const value = entity.name.en || entity.name.zh;
  return value.slice(0, 2);
}

function regionLabel(entity: Entity, t: (zh: string, en: string) => string) {
  if (!entity.origin) return t("未标注", "Unspecified");
  return isDomestic(entity) ? t("国内", "Domestic") : t("海外", "Overseas");
}

function isDomestic(entity: Entity) {
  if (!entity.origin) return false;
  return ["中国", "国内", "China", "Domestic"].some(
    (label) => entity.origin?.zh === label || entity.origin?.en === label,
  );
}
