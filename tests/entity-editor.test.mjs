import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const { changedFields, entityFormValues, formProblems } = await vite.ssrLoadModule(
  "/src/domain/entity-form.ts",
);
const { ENTITY_CATEGORIES, ENTRY_REQUEST_KINDS, REQUEST_EXAMPLES, derivedCategory } =
  await vite.ssrLoadModule("/src/domain/taxonomy.ts");
const { DEMO_KNOWLEDGE_SNAPSHOT: snapshot } = await vite.ssrLoadModule("/src/data/demo-adapter.ts");
const taxonomy = JSON.parse(await readFile("backend/data/entity_taxonomy.v1.json", "utf8"));
const backend = await readFile("backend/app/entry_requests.py", "utf8");
test.after(() => vite.close());
const find = (id) => snapshot.entities.find((entity) => entity.id === id);

test("前后端用同一份分类，收录请求的选项都被后端接受", () => {
  assert.deepEqual(
    ENTITY_CATEGORIES.map((item) => item.id),
    ["model", "coding", "work", "builder", "infrastructure", "research", "organizations"],
  );
  for (const kind of ENTRY_REQUEST_KINDS) {
    assert.ok(backend.includes(`"${kind}"`), kind);
    assert.ok(REQUEST_EXAMPLES[kind], kind);
  }
  for (const category of taxonomy.categories)
    assert.ok(category.types.includes(category.defaultType), category.id);
  assert.equal(derivedCategory({ id: "x", type: "api", tags: [] }), "infrastructure");
});

test("表单只提交改过的字段", () => {
  const model = find("e-claude-45");
  const values = entityFormValues(model);
  assert.deepEqual(changedFields(model, values), {});
  const edited = {
    ...values,
    retirementNotBefore: "2026-12-31",
    replacementId: "e-claude-opus-48",
    aliases: `${values.aliases}\nOpus 4.5`,
  };
  const fields = changedFields(model, edited);
  assert.deepEqual(Object.keys(fields).sort(), ["aliases", "replacementId", "retirementNotBefore"]);
  assert.deepEqual(formProblems(model, edited), []);
  // Changing only the order or spacing of a list is not a change.
  assert.deepEqual(changedFields(model, { ...values, tags: ` ${values.tags} ` }), {});
});

test("表单在保存前指出和后端相同的冲突", () => {
  const model = find("e-claude-opus-48");
  const values = entityFormValues(model);
  assert.match(
    formProblems(model, { ...values, replacementId: "e-gpt-56-sol" }).join(),
    /只有已弃用或已退役/,
  );
  assert.match(
    formProblems(model, {
      ...values,
      stage: "deprecated",
      retirementNotBefore: "2026/12/31",
    }).join(),
    /YYYY-MM-DD/,
  );
  assert.match(
    formProblems(model, { ...values, retirementNotBefore: "2026-12-31" }).join(),
    /下线日期/,
  );
  const cursor = find("e-cursor");
  assert.match(
    formProblems(cursor, { ...entityFormValues(cursor), category: "organizations" }).join(),
    /不能放进所选分类/,
  );
});
