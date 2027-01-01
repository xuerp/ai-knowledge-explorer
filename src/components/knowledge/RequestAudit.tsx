import { ChevronDown, Download, ListChecks, SearchCheck } from "lucide-react";
import { entryRequestKindLabels } from "@/domain/entry-request-progress";
import { useState } from "react";
import { adminApi } from "@/services/admin-api";
import { Button } from "@/components/ui/button";

export function exportRows(rows: string[][], file: string) {
  const csv = rows
    .map((row) =>
      row
        .map(
          (v) =>
            '"' +
            String(v ?? "")
              .replace(/^(?=\s*[=+@-]|[\t\r\n])/, "'")
              .replaceAll('"', '""') +
            '"',
        )
        .join(","),
    )
    .join("\r\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob(["\uFEFF", csv], { type: "text/csv;charset=utf-8" }));
  a.download = file;
  a.click();
  URL.revokeObjectURL(a.href);
}

export function RequestAudit({ token }: { token: string }) {
  const [rows, setRows] = useState<Awaited<ReturnType<typeof adminApi.auditRequests>>>([]);
  const [status, setStatus] = useState("");
  async function load() {
    setRows([]);
    setStatus("读取中");
    try {
      const items: typeof rows = [];
      for (;;) {
        const batch = await adminApi.auditRequests(token, items.length);
        items.push(...batch);
        if (batch.length < 50) break;
      }
      setRows(items);
      setStatus("已核对 " + items.length + " 条");
    } catch (e) {
      setStatus(e instanceof Error ? e.message : "审计失败");
    }
  }
  const attention = rows.filter((r) => r.state !== "正常").length;
  return (
    <details className="group/audit my-3 rounded-lg border border-border text-sm">
      <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2.5 font-semibold [&::-webkit-details-marker]:hidden">
        <ListChecks className="size-5 text-signal" />
        历史结单审计
        <ChevronDown className="ml-auto size-4 text-muted-foreground group-open/audit:rotate-180" />
      </summary>
      <div className="border-t border-border bg-muted/25 px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="space-y-1.5" role="status">
            <p className="font-medium">{status || "核对已结束请求的关联对象和处理依据"}</p>
            <p className="text-xs leading-5 text-muted-foreground">
              {rows.length
                ? `${attention} 条需核实，${rows.length - attention} 条正常`
                : "仅查看核对结果，不会修改请求或已发布内容。"}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <Button disabled={status === "读取中"} onClick={() => void load()}>
              <SearchCheck aria-hidden="true" />
              {rows.length ? "重新核对" : "只读核对"}
            </Button>
            {rows.length > 0 && (
              <Button
                title="含请求名称和编号，不含提交说明、网址和审核备注"
                variant="outline"
                onClick={() =>
                  exportRows(
                    [
                      ["请求名称", "请求类型", "判断", "依据", "建议", "请求编号"],
                      ...rows.map((r, i) => [
                        r.name || `历史请求 ${i + 1}`,
                        r.kind ? entryRequestKindLabels[r.kind] : "类型待确认",
                        r.state,
                        r.basis,
                        r.next,
                        r.id,
                      ]),
                    ],
                    "请求审计.csv",
                  )
                }
              >
                <Download />
                导出核对结果
              </Button>
            )}
          </div>
        </div>
      </div>
      {rows.length > 0 && (
        <div className="divide-y divide-border border-t border-border">
          <div className="hidden grid-cols-[minmax(0,1.3fr)_6rem_minmax(0,1fr)_minmax(0,0.7fr)] gap-5 px-5 py-3 text-xs font-medium text-muted-foreground lg:grid">
            <span>请求名称</span>
            <span>核对结果</span>
            <span>判断依据</span>
            <span>建议操作</span>
          </div>
          {rows.map((r, i) => (
            <div
              key={r.id}
              className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-x-4 gap-y-2 px-4 py-3 leading-6 [overflow-wrap:anywhere] lg:grid-cols-[minmax(0,1.3fr)_6rem_minmax(0,1fr)_minmax(0,0.7fr)] lg:gap-5 lg:px-5"
            >
              <div className="min-w-0">
                <p className="font-semibold">{r.name || `历史请求 ${i + 1}`}</p>
                <div className="mt-1 flex flex-wrap gap-x-4 text-xs leading-5 text-muted-foreground">
                  {r.kind && <span>{entryRequestKindLabels[r.kind]}</span>}
                  <details>
                    <summary className="cursor-pointer hover:text-signal">请求编号</summary>
                    <code className="select-all break-all">{r.id}</code>
                  </details>
                </div>
              </div>
              <span
                className={`w-fit rounded-md px-2.5 py-1 text-xs font-medium ${r.state === "正常" ? "bg-verified/10 text-verified" : r.state === "待核实" ? "bg-amber-500/10 text-amber-800 dark:text-amber-300" : "bg-conflict/10 text-conflict"}`}
              >
                {r.state}
              </span>
              <p className="col-span-2 text-muted-foreground lg:col-span-1">
                <span className="mr-3 text-xs lg:hidden">依据</span>
                {r.basis}
              </p>
              <p className="col-span-2 lg:col-span-1">
                <span className="mr-3 text-xs text-muted-foreground lg:hidden">建议</span>
                {r.next}
              </p>
            </div>
          ))}
        </div>
      )}
    </details>
  );
}
