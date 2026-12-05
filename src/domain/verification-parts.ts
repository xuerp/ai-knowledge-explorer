import type { VerificationPart, VerificationVerdict } from "@/services/entry-request-types";

export const verdictLabels: Record<VerificationVerdict, string> = {
  pending: "未判断",
  stated: "原文支持",
  inferred: "根据原文推断",
  contradicted: "与来源不符",
  unfound: "找不到来源",
};

const VERIFY_PREFIX = /^用户请求核验一条“模型常识，未核验”的内容：/;
const INSTRUCTION = /。请找到官方来源；[\s\S]*$/;

/** The sentence the user asked to verify, without the queue instructions around it. */
export function verificationClaim(reason: string): string {
  return reason.replace(VERIFY_PREFIX, "").replace(INSTRUCTION, "").trim();
}

/** A first split by sentence and clause punctuation; staff edit it before saving. */
export function splitClaim(claim: string): VerificationPart[] {
  return claim
    .split(/[。；;，,、]|并且|而且|同时/)
    .map((text) => text.trim())
    .filter((text) => text.length >= 2)
    .slice(0, 8)
    .map((text) => ({ text, verdict: "pending", sourceUrl: null, quote: "", note: "" }));
}

/** Mirrors the server rule, so staff see the problem before saving. */
export function partProblem(part: VerificationPart): string | null {
  if (part.text.trim().length < 2) return "每一项至少写 2 个字。";
  const sourced = ["stated", "inferred", "contradicted"].includes(part.verdict);
  if (sourced && (!part.sourceUrl?.startsWith("https://") || part.quote.trim().length < 2)) {
    return "有出处的判断要填 https 来源地址并摘录原文。";
  }
  if (part.verdict === "inferred" && part.note.trim().length < 10) {
    return "根据原文推断时，用至少 10 个字说明怎么推出来的。";
  }
  if (part.verdict === "unfound" && part.note.trim().length < 2) return "写明查过哪些地方。";
  return null;
}

export function partsNote(parts: VerificationPart[]): string {
  const lines = parts.map((part, index) => {
    const detail = part.note.trim() ? `（${part.note.trim()}）` : "";
    return `${index + 1}. ${part.text}：${verdictLabels[part.verdict]}${detail}`;
  });
  return `逐项核验：\n${lines.join("\n")}`;
}
