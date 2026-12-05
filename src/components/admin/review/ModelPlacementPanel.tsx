import { useEffect, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useEntities } from "@/hooks/use-knowledge";
import { adminApi, type ModelPlacementOptions } from "@/services/admin-api";

const NEW_LINE = "__new__";

/**
 * Fix the family or product line of any concrete model, whether it was added
 * by hand, by review, or from a request. Only these two fields change.
 */
export function ModelPlacementPanel({ token }: { token: string }) {
  const catalog = useEntities();
  const [query, setQuery] = useState("");
  const [entityId, setEntityId] = useState("");
  const [options, setOptions] = useState<ModelPlacementOptions | null>(null);
  const [familyId, setFamilyId] = useState("");
  const [lineId, setLineId] = useState("");
  const [newLine, setNewLine] = useState("");
  const [reason, setReason] = useState("");
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const versions = useMemo(
    () =>
      (catalog.data ?? []).filter(
        (entity) =>
          entity.type === "model" &&
          entity.familyId &&
          [entity.name.zh, entity.name.en, entity.slug].some((value) =>
            value.toLowerCase().includes(query.trim().toLowerCase()),
          ),
      ),
    [catalog.data, query],
  );

  useEffect(() => {
    if (!entityId) {
      setOptions(null);
      return;
    }
    let active = true;
    setError("");
    setMessage("");
    adminApi
      .modelPlacement(token, entityId)
      .then((value) => {
        if (!active) return;
        setOptions(value);
        setFamilyId(value.familyId);
        setLineId(value.productLineId ?? "");
        setNewLine("");
      })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : "读取失败。");
      });
    return () => {
      active = false;
    };
  }, [token, entityId]);

  async function save() {
    if (busy || !options) return;
    if (reason.trim().length < 4) {
      setError("请写明修改原因，至少 4 个字，例如“官方页面把它列在 Opus 产品线”。");
      return;
    }
    if (lineId === NEW_LINE && newLine.trim().length < 2) {
      setError("请填写新产品线的名称。");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const saved = await adminApi.changeModelPlacement(token, options.entityId, {
        familyId,
        ...(lineId === NEW_LINE
          ? { newProductLineName: newLine.trim() }
          : lineId
            ? { productLineId: lineId }
            : {}),
        reason: reason.trim(),
      });
      const line = saved.release?.productLine?.name.zh;
      const family = options.families.find((item) => item.id === familyId)?.name ?? familyId;
      setMessage(
        `已保存：${saved.name.en} 现在在 ${family}${line ? ` · ${line}` : "，不属于任何产品线"}。`,
      );
      setReason("");
      setOptions(await adminApi.modelPlacement(token, options.entityId));
      void catalog.refetch();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "保存失败，请刷新后重试。");
    } finally {
      setBusy(false);
    }
  }

  const lines = options?.productLines[familyId] ?? [];
  return (
    <section id="model-placement" className="scroll-mt-6 paper-card p-5">
      <h2 className="font-serif text-2xl font-semibold">修改模型的系列和产品线</h2>
      <p className="mt-2 max-w-3xl text-sm text-muted-foreground">
        新建的和原来的模型都能在这里改。只改系列和产品线，名称、参数和已发布事实不变，每次修改记入审计日志。
      </p>
      <div className="mt-4 grid gap-2 md:grid-cols-2">
        <Input
          aria-label="搜索模型"
          placeholder="搜索模型，例如 Voxtral、GPT-6.1"
          value={query}
          maxLength={120}
          onChange={(event) => setQuery(event.target.value)}
        />
        <select
          aria-label="选择模型"
          className="entry-request-row__entity"
          value={entityId}
          onChange={(event) => setEntityId(event.target.value)}
        >
          <option value="">选择模型（{versions.length}）</option>
          {versions.slice(0, 200).map((entity) => (
            <option key={entity.id} value={entity.id}>
              {entity.name.en} · {entity.release?.productLine?.name.zh ?? "无产品线"}
            </option>
          ))}
        </select>
      </div>
      {options && (
        <fieldset disabled={busy} className="mt-4 space-y-2">
          <label htmlFor="placement-family" className="block text-sm">
            模型系列
          </label>
          <select
            id="placement-family"
            className="entry-request-row__entity"
            value={familyId}
            onChange={(event) => {
              setFamilyId(event.target.value);
              setLineId("");
            }}
          >
            {options.families.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name} · {item.vendor}
              </option>
            ))}
          </select>
          <label htmlFor="placement-line" className="block text-sm">
            产品线
          </label>
          <select
            id="placement-line"
            className="entry-request-row__entity"
            value={lineId}
            onChange={(event) => setLineId(event.target.value)}
          >
            <option value="">不属于任何产品线</option>
            {lines.map((line) => (
              <option key={line.id} value={line.id}>
                {line.name}
              </option>
            ))}
            <option value={NEW_LINE}>新建产品线…</option>
          </select>
          {lineId === NEW_LINE && (
            <Input
              aria-label="新产品线名称"
              placeholder="新产品线名称，例如 Voxtral"
              value={newLine}
              maxLength={60}
              onChange={(event) => setNewLine(event.target.value)}
            />
          )}
          <label htmlFor="placement-reason" className="block text-sm">
            修改原因
          </label>
          <Input
            id="placement-reason"
            value={reason}
            maxLength={500}
            placeholder="例如：官方页面把它列在 Opus 产品线"
            onChange={(event) => setReason(event.target.value)}
          />
          <Button type="button" onClick={() => void save()}>
            {busy ? "正在保存…" : "保存"}
          </Button>
        </fieldset>
      )}
      {message && <p className="mt-3 text-sm text-verified">{message}</p>}
      {error && (
        <p role="alert" className="mt-3 text-sm text-destructive">
          {error}
        </p>
      )}
    </section>
  );
}
