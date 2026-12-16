import assert from "node:assert/strict";
import test from "node:test";

import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const { findPublishedConflicts } = await vite.ssrLoadModule("/src/domain/conflict-claims.ts");

test.after(async () => vite.close());

test("a conflict card resolves the published fact and its cited source", () => {
  const snapshot = {
    claims: [{ id: "claim-a", sourceIds: ["evidence-a", "evidence-gone"] }],
    evidence: [{ id: "evidence-a", url: "https://example.com/notes" }],
  };
  const [found, missing] = findPublishedConflicts(["claim-a", "claim-unknown"], snapshot);
  assert.equal(found.claim.id, "claim-a");
  assert.deepEqual(
    found.evidence.map((source) => source.id),
    ["evidence-a"],
  );
  assert.equal(missing.claim, undefined);
  assert.deepEqual(missing.evidence, []);
  assert.deepEqual(findPublishedConflicts(["claim-a"], undefined), [
    { id: "claim-a", claim: undefined, evidence: [] },
  ]);
});
