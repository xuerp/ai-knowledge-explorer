import { Plus, X } from "lucide-react";
import { DirectoryFields } from "@/components/knowledge/DirectoryFields";
import type { EntityDirectory } from "@/domain/types";
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { adminApi } from "@/services/admin-api";
import type { EntryModelDraft, EntryRequestView } from "@/services/entry-request-types";

/**
 * Pre-filled new model entry for a release request. Staff check the name,
 * family and official page, then create it and close the request in one step.
 */
export function CreateModelForm({
  row,
  token,
  note,
  onCreated,
  onDone,
}: {
  row: EntryRequestView;
  token: string;
  note: string;
  onCreated: (row: EntryRequestView) => void;
  onDone: () => void;
}) {
  const [draft, setDraft] = useState<EntryModelDraft | null>(null);
  const [name, setName] = useState("");
  const [familyId, setFamilyId] = useState("");
  const [officialUrl, setOfficialUrl] = useState("");
  const [error, setError] = useState("");
  const [directory, setDirectory] = useState<EntityDirectory | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    adminApi
      .entryModelDraft(token, row.id)
      .then((value) => {
        if (!active) return;
        setDraft(value);
        setName(value.name);
        setFamilyId(value.familyId ?? "");
        setOfficialUrl(value.officialUrl);
      })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : "草稿读取失败。");
      });
    return () => {
      active = false;
    };
  }, [token, row.id]);

  async function create() {
    if (busy) return;
    if (name.trim().length < 2 || !familyId) {
      setError("请确认名称并选择模型系列。");
      return;
    }
    if (!officialUrl.startsWith("https://")) {
      setError("官方页面必须以 https:// 开头。");
      return;
    }
    setBusy(true);
    setError("");
    try {
      onCreated(
        await adminApi.createRequestedModel(token, row.id, {
          version: row.version,
          ...(directory && { directory }),
          name: name.trim(),
          familyId,
          officialUrl: officialUrl.trim(),
          ...(note.trim() ? { reviewerNote: note.trim() } : {}),
        }),
      );
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "建条目失败，请刷新后重试。");
    } finally {
      setBusy(false);
    }
  }

  if (!draft) {
    return (
      <div className="entry-model-form">
        {error ? (
          <p className="text-sm text-destructive">{error}</p>
        ) : (
          <p className="text-sm">正在准备草稿…</p>
        )}
      </div>
    );
  }
  const family = draft.families.find((item) => item.id === familyId);
  return (
    <fieldset disabled={busy} className="entry-model-form space-y-2">
      <legend className="text-sm font-medium">新建模型条目</legend>
      {draft.exists && (
        <p className="text-sm text-destructive">目录里已有同名条目，请改用下方“关联已收录对象”。</p>
      )}
      <label htmlFor={`model-name-${row.id}`} className="block text-sm">
        名称
      </label>
      <Input
        id={`model-name-${row.id}`}
        value={name}
        maxLength={80}
        onChange={(event) => setName(event.target.value)}
      />
      <label htmlFor={`model-family-${row.id}`} className="block text-sm">
        模型系列
      </label>
      <select
        id={`model-family-${row.id}`}
        className="entry-request-row__entity"
        value={familyId}
        onChange={(event) => setFamilyId(event.target.value)}
      >
        <option value="">选择系列</option>
        {draft.families.map((item) => (
          <option key={item.id} value={item.id}>
            {item.name} · {item.vendor}
          </option>
        ))}
      </select>
      <p className="text-xs text-muted-foreground">
        {family
          ? `厂商：${family.vendor || "未知"}${draft.siblingName && familyId === draft.familyId ? `；放在 ${draft.siblingName} 旁边` : ""}`
          : "系统没认出系列，请手动选择。"}
      </p>
      <label htmlFor={`model-url-${row.id}`} className="block text-sm">
        官方页面
      </label>
      <Input
        id={`model-url-${row.id}`}
        value={officialUrl}
        maxLength={2048}
        onChange={(event) => setOfficialUrl(event.target.value)}
      />
      <p className="text-xs text-muted-foreground">
        只建最小条目，参数和价格等事实会在之后的抽取里进入待审核队列。
      </p>
      <DirectoryFields value={directory} onChange={setDirectory} kind={"model"} />
      {error && <p className="text-sm text-destructive">{error}</p>}
      <div className="flex flex-wrap gap-2">
        <Button type="button" onClick={create} disabled={draft.exists}>
          <Plus aria-hidden="true" />
          建条目并完成请求
        </Button>
        <Button type="button" variant="outline" onClick={onDone}>
          <X aria-hidden="true" />
          取消
        </Button>
      </div>
    </fieldset>
  );
}
