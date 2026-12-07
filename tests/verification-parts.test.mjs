import assert from "node:assert/strict";
import test from "node:test";

import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const { partProblem, partsNote, splitClaim, verificationClaim } = await vite.ssrLoadModule(
  "/src/domain/verification-parts.ts",
);

test.after(async () => vite.close());

const reason =
  "用户请求核验一条“模型常识，未核验”的内容：GLM-4.6 支持 200K 上下文，权重以 MIT 许可开源。" +
  "请找到官方来源；能证实时按既有事实审核流程发布为已核验事实，不能证实时驳回并说明原因。";

test("核验请求只取用户要核验的那句话，并按标点拆成几项", () => {
  const claim = verificationClaim(reason);
  assert.equal(claim, "GLM-4.6 支持 200K 上下文，权重以 MIT 许可开源");
  assert.deepEqual(
    splitClaim(claim).map((part) => part.text),
    ["GLM-4.6 支持 200K 上下文", "权重以 MIT 许可开源"],
  );
});

test("有出处的判断必须填地址，摘录和说明都选填", () => {
  const part = { text: "权重开源", verdict: "stated", sourceUrl: null, quote: "", note: "" };
  assert.match(partProblem(part), /来源地址/);
  // The quote is optional once the address is there.
  assert.equal(partProblem({ ...part, sourceUrl: "https://z.ai/glm" }), null);
  const sourced = { ...part, sourceUrl: "https://z.ai/glm", quote: "MIT license" };
  assert.equal(partProblem(sourced), null);
  assert.equal(partProblem({ ...sourced, verdict: "inferred", note: "" }), null);
  assert.equal(partProblem({ ...part, verdict: "unfound" }), null);
  assert.equal(partProblem({ ...part, verdict: "pending" }), null);
});

test("逐项结论可以直接填进处理说明", () => {
  const note = partsNote([
    { text: "上下文", verdict: "stated", sourceUrl: "https://x", quote: "q", note: "" },
    { text: "开源", verdict: "unfound", sourceUrl: null, quote: "", note: "查过官网和 HF" },
  ]);
  assert.equal(note, "逐项核验：\n1. 上下文：原文支持\n2. 开源：找不到来源（查过官网和 HF）");
});
