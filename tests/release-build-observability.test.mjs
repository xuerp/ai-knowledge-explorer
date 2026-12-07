import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import test from "node:test";
import { createServer } from "vite";

const apiSource = await readFile(new URL("../src/services/admin-api.ts", import.meta.url), "utf8");
const reviewDirectory = new URL("../src/components/admin/review/", import.meta.url);
const reviewSource = (
  await Promise.all(
    (await readdir(reviewDirectory))
      .filter((name) => /\.tsx?$/.test(name))
      .sort()
      .map((name) => readFile(new URL(name, reviewDirectory), "utf8")),
  )
).join("\n");

test("审核后台展示后端构建与 Claim 实体关联审计", () => {
  assert.match(apiSource, /request<HealthStatus>\("\/health"/);
  assert.match(apiSource, /\/api\/v2\/admin\/claim-entity-audit/);
  assert.match(apiSource, /\/api\/v2\/admin\/claim-entity-repair/);
  assert.match(apiSource, /\/api\/v2\/admin\/relation-claim-audit/);
  assert.match(apiSource, /\/api\/v2\/admin\/relation-claim-repair/);
  assert.match(reviewSource, /workspace\.build\.buildCommit\.slice/);
  assert.match(reviewSource, /Claim 实体关联审计/);
  assert.match(reviewSource, /历史关系 Claim 审计/);
  assert.match(reviewSource, /人工关联实体/);
  assert.match(reviewSource, /撤回抽取噪声/);
  assert.match(reviewSource, /采纳关联建议/);
  assert.match(reviewSource, /确认撤回噪声/);
  assert.match(apiSource, /\/api\/v2\/admin\/claim-entity-resolution/);
  assert.match(reviewSource, /deterministicRepairCount/);
  assert.match(reviewSource, /运行确定性 Dry Run/);
  assert.match(reviewSource, /claimEntityRepair\(token, mode, claimIds\)/);
  assert.match(
    reviewSource,
    /classifyReviewLane\(item, approvedHistory, new Date\(\), lifecycleStages\) ===\s+"fresh-safe"/,
  );
  assert.match(reviewSource, /批准新鲜安全候选/);
});

test("审核认证成功不会被后续工作区请求伪装成持续登录", () => {
  const authenticatedAt = reviewSource.indexOf("setUser(response.user)");
  const workspaceRefreshAt = reviewSource.indexOf("await refresh(response.accessToken)");

  assert.ok(authenticatedAt >= 0);
  assert.ok(workspaceRefreshAt > authenticatedAt);
  assert.match(reviewSource, /登录成功，正在加载审核工作区/);
  assert.match(reviewSource, /重试加载/);
  assert.match(apiSource, /timeoutMs = 30_000/);
});

test("AI 候选抽取的前端超时覆盖后端模型调用窗口", () => {
  assert.match(
    apiSource,
    /\/sources\/\$\{encodeURIComponent\(id\)\}\/extract[\s\S]*?token,\s*90_000,/,
  );
});

test("生产预检在基础工作区显示后再加载，避免重复质量评估争抢连接", () => {
  const workspaceStart = apiSource.indexOf("async workspace(");
  const workspaceEnd = apiSource.indexOf("\n  decide:", workspaceStart);
  assert.ok(workspaceStart >= 0 && workspaceEnd > workspaceStart);
  const workspaceSource = apiSource.slice(workspaceStart, workspaceEnd);

  assert.doesNotMatch(workspaceSource, /生产预检/);
  assert.match(reviewSource, /adminApi\.productionReadiness\(token\)/);
  assert.match(apiSource, /\/api\/v2\/admin\/golden-questions/);
  assert.match(reviewSource, /运行完整 RAG Golden/);
  assert.match(reviewSource, /adminApi\.goldenQuestions\(token\)/);
});

test("审核队列可以在缓慢的诊断响应之前使用", async (t) => {
  const vite = await createServer({
    define: { "import.meta.env.VITE_API_BASE_URL": '"https://api.example.test"' },
    server: { middlewareMode: true },
    appType: "custom",
    optimizeDeps: { noDiscovery: true },
  });
  const diagnosticStarted = Promise.withResolvers();
  const releaseDiagnostic = Promise.withResolvers();
  let loading;
  try {
    const { adminApi } = await vite.ssrLoadModule("/src/services/admin-api.ts");
    const requested = [];
    t.mock.method(globalThis, "fetch", async (input) => {
      const url = new URL(input);
      requested.push(url.pathname + url.search);
      if (url.pathname.endsWith("/review-queue-inventory")) {
        diagnosticStarted.resolve();
        await releaseDiagnostic.promise;
      }
      if (url.pathname.endsWith("/review-queue") && url.searchParams.get("scope") === "open") {
        return Response.json([{ id: "pending-review" }]);
      }
      return Response.json([]);
    });
    let early;
    loading = adminApi.workspace("test-session", "admin", { onQueue: (data) => (early = data) });
    await Promise.race([diagnosticStarted.promise, loading]);
    assert.deepEqual(early.queue, [{ id: "pending-review" }]);
    assert.equal(early.diagnosticsPending, true);
    assert.equal(requested.slice(0, 3).filter((path) => path.includes("review-queue?")).length, 2);
    assert.ok(requested.slice(0, 3).includes("/api/v2/entities"));
    assert.ok(!requested.includes("/api/v2/admin/data-quality"));
    releaseDiagnostic.resolve();
    const complete = await loading;
    assert.equal(complete.diagnosticsPending, false);
    assert.ok(requested.includes("/api/v2/admin/data-quality"));
  } finally {
    releaseDiagnostic.resolve();
    await loading?.catch(() => {});
    await vite.close();
  }
});

test("刷新后台会先恢复现有会话而不是闪回登录表单", () => {
  const restoreStateAt = reviewSource.indexOf("sessionChecking && !user");
  const loginFormAt = reviewSource.indexOf("if (!user) {", restoreStateAt);

  assert.ok(restoreStateAt >= 0);
  assert.ok(loginFormAt > restoreStateAt);
  assert.match(reviewSource, /正在恢复登录状态/);
  assert.match(reviewSource, /setUser\(currentUser\);[\s\S]*adminApi\.workspace/);
});
