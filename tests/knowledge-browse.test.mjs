import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const {
  parseKnowledgeSearch,
  knowledgeReturnSearch,
  knowledgeBrowseHref,
  inCategory,
  knowledgeKeywordMatches,
} = await vite.ssrLoadModule("/src/domain/knowledge-browse.ts");
const { ENTITY_CATEGORIES, entityCategory } = await vite.ssrLoadModule("/src/domain/taxonomy.ts");
const { DEMO_KNOWLEDGE_SNAPSHOT: snapshot } = await vite.ssrLoadModule("/src/data/demo-adapter.ts");
const frontier = JSON.parse(await readFile("backend/data/frontier_catalog_v1.json", "utf8"));
const { authResponseError, AuthSessionExpiredError } = await vite.ssrLoadModule(
  "/src/services/auth-errors.ts",
);
const { changeDetailFields } = await vite.ssrLoadModule("/src/domain/change-presentation.ts");
const { claimTopicLabel } = await vite.ssrLoadModule("/src/domain/claim-reading-mode.ts");
test.after(() => vite.close());
const entity = (type, tags = []) => ({ id: `e-${type}`, type, tags });

test("版本名和 API 型号可搜索，空搜索保留家族目录", () => {
  const carbon = snapshot.entities.find((entity) => entity.id === "e-gemini-4-carbon");
  const pro = snapshot.entities.find((entity) => entity.id === "e-kimi-k3-1-pro");
  const hy = snapshot.entities.find((entity) => entity.id === "e-hunyuan-hy4");
  assert.equal(knowledgeKeywordMatches(carbon, "", ""), false);
  assert.equal(knowledgeKeywordMatches(carbon, "Gemini 4 Carbon", ""), true);
  assert.equal(knowledgeKeywordMatches(carbon, "gemini-4-carbon", ""), true);
  assert.equal(knowledgeKeywordMatches(pro, "Kimi K3.1 Pro", ""), true);
  assert.equal(knowledgeKeywordMatches(hy, "hy4", ""), true);
  assert.equal(knowledgeKeywordMatches(carbon, "Claude", "irrelevant summary"), false);
});

test("模型家族入口保留全部家族且排除具体版本，不改变核心历史范围", async () => {
  const { browseModelFamilies } = await vite.ssrLoadModule("/src/domain/model-families.ts");
  const families = browseModelFamilies([...snapshot.entities].reverse());
  assert.deepEqual(
    families.slice(0, 3).map((entity) => entity.id),
    ["e-gpt", "e-claude", "e-gemini"],
  );
  assert.equal(
    families.length,
    snapshot.entities.filter((entity) => entity.type === "model" && !entity.familyId).length,
  );
  assert.ok(families.some((entity) => entity.id === "e-glm"));
  assert.ok(families.some((entity) => entity.id === "e-hunyuan"));
  assert.ok(families.every((entity) => !entity.familyId));
  const { groupModelProductLines } = await vite.ssrLoadModule("/src/domain/model-product-lines.ts");
  for (const id of ["e-glm", "e-hunyuan"]) {
    const versions = snapshot.entities.filter((entity) => entity.familyId === id);
    const lines = groupModelProductLines(versions);
    assert.deepEqual(
      lines.flatMap((line) => line.versions.map((entity) => entity.id)).sort(),
      versions.map((entity) => entity.id).sort(),
    );
  }
});

test("事实主题将结构化谓词转换为可读分类", () => {
  assert.equal(claimTopicLabel("capability-updated-on", "zh"), "能力与机制");
  assert.equal(claimTopicLabel("pricing-changed-on", "zh"), "价格与额度");
  assert.equal(claimTopicLabel("scheduled-for-retirement-on", "zh"), "弃用与下线");
  assert.equal(claimTopicLabel("availability", "en"), "Access & availability");
});

test("事件说明按变化类型呈现，弃用和空白前态不会套能力更新模板", () => {
  const value = (zh) => ({ zh, en: zh });
  const detail = {
    before: value("尚无本次下线公告。"),
    after: value("计划下线"),
    affected: value("旧版用户"),
    action: value("迁移到新版本"),
  };
  const retirement = changeDetailFields({ kind: "deprecated", detail }, "zh");
  assert.equal(retirement.length, 3);
  assert.deepEqual(
    retirement.map((field) => field.label),
    ["弃用 / 下线安排", "受影响用户", "迁移建议"],
  );
  assert.equal(retirement[0].value.zh, "计划下线");
  assert.equal(changeDetailFields({ kind: "updated", detail }, "zh").length, 4);
  assert.equal(changeDetailFields({ kind: "availability", detail }, "zh").length, 3);
  assert.equal(
    changeDetailFields(
      { kind: "pricing", detail: { ...detail, before: value("每百万令牌 3 美元") } },
      "en",
    )[0].label,
    "Previous pricing / limits",
  );
  assert.deepEqual(changeDetailFields({ kind: "new" }, "zh"), []);
});

test("每个条目只属于一个分类，七类没有重叠", () => {
  const topLevel = snapshot.entities.filter((item) => !item.familyId);
  for (const entity of topLevel) {
    assert.equal(
      ENTITY_CATEGORIES.filter((category) => inCategory(entity, category.id)).length,
      1,
      entity.id,
    );
  }
  const count = (id) => topLevel.filter((entity) => inCategory(entity, id)).length;
  assert.equal(
    ENTITY_CATEGORIES.reduce((sum, category) => sum + count(category.id), 0),
    topLevel.length,
  );
  assert.equal(entityCategory(topLevel.find((entity) => entity.id === "e-dify")), "builder");
  assert.equal(
    entityCategory({ id: "x", type: "application", tags: [], category: "coding" }),
    "coding",
  );
});

test("目录状态可以从详情恢复，保留分类、地区、关键词", () => {
  const original = parseKnowledgeSearch({
    category: "organizations",
    region: "overseas",
    q: "Google & API",
  });
  assert.deepEqual(
    knowledgeReturnSearch(entity("company"), knowledgeBrowseHref(original)),
    original,
  );
  assert.deepEqual(
    knowledgeReturnSearch(
      entity("framework"),
      knowledgeBrowseHref(parseKnowledgeSearch({ category: "infrastructure", q: "Lang" })),
    ),
    parseKnowledgeSearch({ category: "infrastructure", q: "Lang" }),
  );
  assert.equal(knowledgeReturnSearch(entity("company")).category, "organizations");
  assert.equal(knowledgeReturnSearch(entity("agent", ["代码"])).category, "coding");
  assert.equal(knowledgeReturnSearch(entity("application", ["办公"])).category, "work");
  assert.equal(knowledgeReturnSearch(entity("paper")).category, "research");
  // Links saved with the old combined category open the full list.
  assert.equal(parseKnowledgeSearch({ category: "ecosystem" }).category, "all");
  const research = parseKnowledgeSearch({ category: "research", region: "overseas", q: "SWE" });
  assert.deepEqual(
    knowledgeReturnSearch(entity("benchmark"), knowledgeBrowseHref(research)),
    research,
  );
  for (const value of [
    "https://evil.example/knowledge?category=all",
    "//evil.example/knowledge",
    "/admin/review",
    "%%%",
  ])
    assert.equal(knowledgeReturnSearch(entity("company"), value).category, "organizations");
  assert.equal(parseKnowledgeSearch({ category: "coding", signal: "open" }).signal, "all");
});

test("浏览按用途组织，编码助手与 IDE 不再因产品形态分开", () => {
  for (const slug of ["cursor", "claude-code", "codex", "gemini-cli", "devin", "traecode"])
    assert.equal(
      entityCategory(snapshot.entities.find((entity) => entity.slug === slug)),
      "coding",
      slug,
    );
  for (const slug of ["workbuddy", "traework", "manus"])
    assert.equal(
      entityCategory(snapshot.entities.find((entity) => entity.slug === slug)),
      "work",
      slug,
    );
  for (const slug of ["mcp", "langchain", "langgraph", "autogen", "openai-agents-sdk"])
    assert.equal(
      entityCategory(snapshot.entities.find((entity) => entity.slug === slug)),
      "infrastructure",
      slug,
    );
});

test("新增收录有直接来源，代表版本与未知发布日期分别记录", () => {
  const sources = new Set(snapshot.evidence.map((source) => source.id));
  const entities = new Set(snapshot.entities.map((entity) => entity.id));
  for (const id of [
    "e-workbuddy",
    "e-traecode",
    "e-traework",
    "e-glm",
    "e-hunyuan",
    "e-glm-5-3",
    "e-hy4-preview",
  ]) {
    const entity = snapshot.entities.find((entity) => entity.id === id);
    assert.ok(entity.knowledge.introduction.length, id);
    assert.ok(entity.knowledge.useCases.length >= 2, id);
    assert.ok(entity.knowledge.limitations.length, id);
    for (const point of entity.knowledge.keyPoints) {
      assert.ok(point.sourceIds.length, id);
      assert.ok(
        point.sourceIds.every((source) => sources.has(source)),
        id,
      );
    }
  }
  for (const relation of snapshot.graph.edges.filter((relation) =>
    relation.id.startsWith("r-intake-"),
  )) {
    assert.ok(entities.has(relation.fromId) && entities.has(relation.toId), relation.id);
    assert.ok(
      relation.sourceIds.every((source) => sources.has(source)),
      relation.id,
    );
  }
  assert.equal(
    snapshot.entities.find((entity) => entity.id === "e-glm-5-3").release.releasedAt,
    "2026-08-14",
  );
  assert.equal(
    snapshot.entities.find((entity) => entity.id === "e-hy4-preview").release.releasedAt,
    "2026-08-28",
  );
  assert.ok(
    snapshot.timeline["e-hunyuan"].some(
      (event) =>
        event.releaseEntityId === "e-hy4-preview" &&
        event.dateKind === "release" &&
        event.date === "2026-08-28",
    ),
  );
  assert.equal(snapshot.meta.retrievedAt.slice(0, 10), frontier.meta.updatedAt);
});

test("密码错误、认证服务故障与真实会话过期分别处理", () => {
  const incorrect = authResponseError(401, false, "/api/v2/auth/login");
  assert.match(incorrect.message, /邮箱或密码不正确/);
  assert.equal(incorrect instanceof AuthSessionExpiredError, false);
  assert.equal(
    authResponseError(401, true, "/api/v2/auth/me") instanceof AuthSessionExpiredError,
    true,
  );
  assert.match(authResponseError(503, false, "/api/v2/auth/login").message, /服务暂时不可用/);
  assert.equal(authResponseError(500, true, "/api/v2/following"), null);
});

test("组织与产品详情均有用途、边界及可追溯的直接来源", () => {
  const evidence = new Map(snapshot.evidence.map((source) => [source.id, source]));
  for (const entity of snapshot.entities.filter((item) => inCategory(item, "organizations"))) {
    assert.ok(entity.knowledge?.introduction.length, entity.id);
    assert.ok(entity.knowledge?.useCases.length >= 2, entity.id);
    assert.ok(entity.knowledge?.limitations.length, entity.id);
    assert.ok(
      entity.knowledge?.keyPoints.some((point) => point.sourceIds?.length),
      entity.id,
    );
    for (const point of entity.knowledge.keyPoints)
      for (const id of point.sourceIds ?? []) assert.ok(evidence.has(id), `${entity.id}: ${id}`);
  }
});

test("按类别筛选时版本按所属系列分组", async () => {
  const { familyGroups } = await vite.ssrLoadModule("/src/domain/knowledge-browse.ts");
  const family = (id) => ({ id, type: "model" });
  const version = (id, familyId) => ({ id, type: "model", familyId });
  const all = [family("e-gpt"), family("e-gemini"), family("e-qwen")];
  const groups = familyGroups(
    [version("v2", "e-gemini"), version("v1", "e-gpt"), version("v3", "e-gemini")],
    all,
  );
  assert.deepEqual(
    groups.map((group) => [group.family.id, group.entities.map((item) => item.id)]),
    [
      ["e-gpt", ["v1"]],
      ["e-gemini", ["v2", "v3"]],
    ],
  );
});
