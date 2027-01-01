import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createServer } from "vite";
test("同一快照原文仅显示一张卡，每行保留拒绝操作", async (t) => {
  const vite = await createServer({
    server: { middlewareMode: true },
    appType: "custom",
    optimizeDeps: { noDiscovery: true },
  });
  t.after(() => vite.close());
  const { ReviewQueuePanel } = await vite.ssrLoadModule(
    "/src/components/admin/review/ReviewQueuePanel.tsx",
  );
  for (const [name, values] of [
    ["GPT-6", ["Astra", "Terra", "Sol", "Luna"]],
    ["GPT-5", ["弃用日期", "停用日期"]],
    ["gpt-5-chat-latest", ["输入价格", "输出价格"]],
    ["GPT-5.5 Pro", ["Responses API", "Chat API"]],
  ]) {
    const rows = values.map((value, i) => ({
      id: String(i),
      entityId: name === "GPT-6" ? value : name,
      snapshotId: "doc",
      status: "pending",
      version: 1,
      createdAt: "2027-01-01",
      claim: {
        subject: name,
        predicate: value,
        objectOrValue: value,
        text: { zh: value, en: value },
        updatedAt: "2027-01-01",
      },
      conflictClaimIds: [],
      evidenceIds: ["e"],
      evidenceItems: [
        {
          title: { zh: "官方文档" },
          sourceExcerpt: name + " " + values.join("、"),
          url: "https://example.invalid",
          collectedAt: "2027-01-01",
        },
      ],
    }));
    const context = {
      workspace: { entities: [], extractionPlan: [] },
      user: { role: "admin" },
      recentCandidateIds: new Set(),
      reviewingIds: new Set(),
      lifecycleStages: new Map(),
      orderedPendingQueue: rows,
      pendingQueue: rows,
      reviewHistory: [],
      automationApprovals: [],
      laneCounts: {},
      reasonCategories: {},
      reasons: {},
      reviewErrors: {},
    };
    const html = renderToStaticMarkup(
      React.createElement(
        QueryClientProvider,
        { client: new QueryClient() },
        React.createElement(ReviewQueuePanel, { context }),
      ),
    );
    assert.equal(html.match(/<article/g)?.length, 1);
    assert.equal(html.match(/<blockquote/g)?.length, 1);
    assert.equal(
      html
        .split("<article")[1]
        .split("</article>")[0]
        .match(/拒绝<\/button>/g)?.length,
      values.length,
    );
    assert.equal(html.match(/批准本卡/g)?.length, 1);
  }
});
