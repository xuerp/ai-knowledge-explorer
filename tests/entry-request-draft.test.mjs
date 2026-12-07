import assert from "node:assert/strict";
import test from "node:test";

import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const { clearDraft, readDraft, writeDraft } = await vite.ssrLoadModule(
  "/src/hooks/use-entry-request-draft.ts",
);

test.after(async () => vite.close());

test("收录请求卡片上没提交的内容按请求编号保留", () => {
  writeDraft("a", "note", "改用 9B 发布说明");
  writeDraft(
    "a",
    "retryUrl",
    "https://raw.githubusercontent.com/zai-org/GLM-4/main/README_zh_240605.md",
  );
  writeDraft("b", "note", "另一条");
  assert.equal(readDraft("a", "note"), "改用 9B 发布说明");
  assert.equal(readDraft("b", "note"), "另一条");
});

test("提交后只清掉对应的内容", () => {
  clearDraft("a", ["retryUrl"]);
  assert.equal(readDraft("a", "retryUrl"), undefined);
  assert.equal(readDraft("a", "note"), "改用 9B 发布说明");
  clearDraft("a");
  assert.equal(readDraft("a", "note"), undefined);
  assert.equal(readDraft("b", "note"), "另一条");
});
