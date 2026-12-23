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
  return (
    <details className="my-3 text-sm">
      <summary>历史结单审计</summary>
      <Button variant="outline" disabled={status === "读取中"} onClick={() => void load()}>
        只读核对
      </Button>{" "}
      {status}
      {rows.length > 0 && (
        <Button
          variant="outline"
          onClick={() =>
            exportRows(
              [
                ["请求编号", "判断", "依据", "建议"],
                ...rows.map((r) => [r.id, r.state, r.basis, r.next]),
              ],
              "请求审计.csv",
            )
          }
        >
          导出脱敏结果
        </Button>
      )}
      {rows.map((r) => (
        <p className="break-all" key={r.id}>
          {r.id} · {r.state} · {r.basis} · {r.next}
        </p>
      ))}
    </details>
  );
}
