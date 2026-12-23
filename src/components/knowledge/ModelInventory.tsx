import { useState } from "react";
import { adminApi } from "@/services/admin-api";
import { Button } from "@/components/ui/button";
import { exportRows } from "./RequestAudit";

export function ModelInventory({ token }: { token: string }) {
  const [data, show] = useState<Awaited<ReturnType<typeof adminApi.inventory>>>();
  const [error, setError] = useState("");
  async function load(key?: string, id?: string) {
    setError("");
    try {
      if (key && id) {
        if (!window.confirm("确认此型号独立存在且目录缺失？下一轮将复查后生成待审请求。")) return;
        await adminApi.confirmInventory(token, key, id);
      }
      show(await adminApi.inventory(token));
    } catch (e) {
      setError(e instanceof Error ? e.message : "读取失败");
    }
  }
  return (
    <details className="my-3 text-sm">
      <summary>目录缺失型号</summary>
      <Button variant="outline" onClick={() => void load()}>
        只读预览
      </Button>
      {error && <p role="alert">{error}</p>}
      {data && (
        <>
          <Button
            variant="outline"
            onClick={() =>
              exportRows(
                [
                  [
                    "名称",
                    "厂商",
                    "能力",
                    "状态",
                    "下一步",
                    "问题",
                    "来源",
                    "快照时间",
                    "位置",
                    "原文",
                    "实体编号",
                    "请求编号",
                    "最近处理时间",
                    "官方型号",
                    "别名",
                    "系列",
                    "生命周期",
                    "来源范围",
                  ],
                  ...data.rows.map((r) => [
                    r.name,
                    r.vendor,
                    r.ability,
                    r.state,
                    r.next,
                    r.issues.join("、"),
                    r.sourceUrl,
                    r.observedAt,
                    String(r.position),
                    r.excerpt,
                    r.entityId ?? "",
                    r.requestId ?? "",
                    r.lastHandled ?? "",
                    r.officialId ?? "",
                    r.aliases.join("、"),
                    r.family ?? "",
                    r.lifecycle,
                    r.scope,
                  ]),
                ],
                "型号对账.csv",
              )
            }
          >
            导出明细
          </Button>
          <p>唯一型号 {data.unique}</p>
          {["vendor", "ability", "state"].map((k) => (
            <p key={k}>
              {Object.entries(data.groups[k])
                .map(([label, count]) => label + " " + count)
                .join(" · ")}
            </p>
          ))}
          {data.rows.map((r) => (
            <article key={r.key} className="border-t py-3 break-all">
              <strong>
                {r.vendor} · {r.name}
              </strong>{" "}
              {r.state} · {r.next}
              <p>
                {r.issues.join("、")} {r.entityId} {r.requestId}
              </p>
              <p>
                {r.sourceUrl} · {r.observedAt} · 第 {r.position} 行
              </p>
              <p>{r.excerpt}</p>
              <p>
                {r.officialId ?? "型号 ID 待核实"} · {r.ability} · {r.family ?? "系列待核实"} ·{" "}
                {r.lifecycle} {r.aliases.join("、")} {r.lastHandled}
              </p>
              {r.state === "确认缺条目" && (
                <Button disabled={r.confirmed} onClick={() => void load(r.key, r.snapshotId)}>
                  {r.confirmed ? "已确认，等待续办" : "确认补录"}
                </Button>
              )}
            </article>
          ))}
        </>
      )}
    </details>
  );
}
