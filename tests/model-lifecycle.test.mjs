import assert from "node:assert/strict";
import test from "node:test";

import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const { modelLifecycleStages, isRetiredModelOutdatedFact } = await vite.ssrLoadModule(
  "/src/domain/model-lifecycle.ts",
);

test.after(async () => vite.close());

const stages = modelLifecycleStages([
  { id: "e-old", release: { stage: "retired" } },
  { id: "e-soon", release: { stage: "deprecated" } },
  { id: "e-now", release: { stage: "stable" } },
  { id: "e-company" },
]);

test("only retired and deprecated models get a lifecycle stage", () => {
  assert.deepEqual(
    [...stages.entries()],
    [
      ["e-old", "retired"],
      ["e-soon", "deprecated"],
    ],
  );
});

test("a retired model keeps lifecycle facts and loses the rest", () => {
  const fact = (entityId, predicate) => ({ entityId, claim: { predicate } });
  assert.equal(isRetiredModelOutdatedFact(fact("e-old", "input-price"), stages), true);
  assert.equal(isRetiredModelOutdatedFact(fact("e-old", "deprecated-on"), stages), false);
  assert.equal(isRetiredModelOutdatedFact(fact("e-old", "successor-of"), stages), false);
  // Deprecated models are still callable, so their facts stay in the queue.
  assert.equal(isRetiredModelOutdatedFact(fact("e-soon", "input-price"), stages), false);
  assert.equal(isRetiredModelOutdatedFact(fact(null, "input-price"), stages), false);
});
