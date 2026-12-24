import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
test.after(() => vite.close());
const {
  parseKnowledgeSearch,
  knowledgeKeywordMatches,
  knowledgeReturnSearch,
  knowledgeBrowseHref,
  directoryMatches,
  directoryCounts,
  familyGroups,
  historical,
} = await vite.ssrLoadModule("/src/domain/knowledge-browse.ts");
const { DIRECTORIES, USE_OPTIONS, entityCategory, directoryOf } =
  await vite.ssrLoadModule("/src/domain/taxonomy.ts");
const family = {
  id: "e-doubao",
  type: "model",
  name: { zh: "豆包", en: "Doubao" },
  slug: "doubao",
  tags: [],
};
const versions = ["2-0", "2-0-fast", "2-5", "2-5-flash"].map((suffix, index) => {
  const slug = "doubao-seedance-" + suffix;
  return {
    ...family,
    id: "e-" + slug,
    slug,
    name: { zh: slug, en: slug },
    aliases: ["Seedance " + suffix.replace("-", ".")],
    familyId: family.id,
    modelKind: "video",
    status: index === 0 ? "deprecated" : "active",
    release: { apiModelIds: [slug] },
    directory: {
      directoryId: "models",
      subtypeId: "version",
      useIds: ["video-generation"],
      relations: [],
      evidenceRefs: ["https://example.org/model"],
    },
  };
});

test("四个独立的已核实模拟型号按同一系列分组，别名和 API ID 可搜索", () => {
  const all = [family, ...versions];
  for (const e of versions) {
    for (const q of [e.slug, e.slug.slice(7), e.aliases[0], e.slug.replace(/(\d)-(\d)/, "$1.$2")])
      assert.ok(knowledgeKeywordMatches(e, q, ""));
    assert.equal(
      directoryMatches(
        e,
        parseKnowledgeSearch({ directory: "models", subtype: "version", uses: "video-generation" }),
      ),
      true,
    );
  }
  assert.equal(knowledgeKeywordMatches(versions[0], "Seedance 2.0 Fast", ""), false);
  assert.equal(knowledgeKeywordMatches(versions[2], "Seedance 2.5 Flash", ""), false);
  assert.deepEqual(familyGroups(versions, all)[0].entities, versions);
  assert.equal(new Set(versions.map((v) => v.id)).size, 4);
  assert.equal(historical(versions[0]), true);
  assert.equal(directoryMatches(versions[0], { life: "current" }), false);
});

test("用途并集与目录交集，输入和生成互不推断", () => {
  const sample = (...useIds) => ({
    ...versions[1],
    directory: { ...versions[1].directory, useIds },
  });
  const query = parseKnowledgeSearch({
    directory: "models",
    uses: "video-generation,embedding,embedding,bad",
  });
  assert.equal(query.uses, "video-generation,embedding");
  assert.ok(directoryMatches(sample("embedding"), query));
  const manual = sample("embedding");
  manual.directory.evidenceRefs = [];
  assert.ok(directoryMatches(manual, query));
  assert.ok(directoryMatches(sample("video-generation", "embedding"), query));
  assert.equal(directoryMatches(sample("video-understanding"), query), false);
  assert.equal(
    directoryMatches(sample("image-understanding"), { uses: "image-generation" }),
    false,
  );
  for (const use of [
    "audio-generation",
    "image-generation",
    "embedding",
    "rerank",
    "3d-generation",
  ]) {
    assert.ok(directoryMatches(sample(use), { uses: use }));
    assert.ok(!directoryMatches(sample(use), { uses: use, directory: "apps" }));
  }
  assert.deepEqual(directoryOf({ ...family, modelKind: "chat", tags: ["视频生成"] }).uses, []);
  assert.equal(directoryOf({ ...family, type: "tool", tags: ["SDK"] }).group, undefined);
});

test("旧链接与新筛选可往返，未知子类型不会串入新目录", () => {
  assert.equal(DIRECTORIES.length, 8);
  assert.equal(new Set(USE_OPTIONS.map((u) => u.id)).size, 30);
  for (const category of [
    "model",
    "coding",
    "work",
    "builder",
    "infrastructure",
    "research",
    "organizations",
  ]) {
    assert.equal(parseKnowledgeSearch({ category }).category, category);
    assert.equal(entityCategory({ ...family, category }), category);
  }
  for (const directory of DIRECTORIES) {
    const view = parseKnowledgeSearch({
      directory: directory.id,
      subtype: directory.subtypes[0].id,
      uses: "review,debugging",
      life: "history",
      q: "测试",
    });
    assert.deepEqual(knowledgeReturnSearch(family, knowledgeBrowseHref(view)), view);
  }
  assert.equal(
    parseKnowledgeSearch({ directory: "organizations", subtype: "version" }).subtype,
    undefined,
  );
  assert.equal(parseKnowledgeSearch({ directory: "bad" }).directory, undefined);
});

test("同名组织、产品和缺父级版本分别计数，重复 ID 不重复统计", () => {
  const orphan = { ...versions[0], familyId: "missing" };
  const company = { ...family, type: "company", id: "org" };
  const app = { ...family, type: "application", id: "app" };
  const all = [family, orphan, ...versions.slice(1), company, app, app];
  assert.deepEqual(directoryCounts(all), { total: 7, top: 3, versions: 4, orphan: [orphan] });
  assert.equal(directoryOf(company).group.id, "organizations");
  assert.equal(directoryOf(app).group, undefined);
  assert.equal(familyGroups(all, all)[0].entities.length, 3);
});
