import type { IntegrationStatus } from "@/services/admin-api";

type Budget = NonNullable<IntegrationStatus["extractionBudget"]>;

/** Amounts are stored as integer millionths of the configured currency. */
const amount = (units: number) => (units / 1_000_000).toFixed(2);

/** "本预算已用 X / Y 次，金额已用 A / B" for the extraction budget card. */
export function describeExtractionBudget(budget: Budget): string {
  const currency = budget.currency ? ` ${budget.currency}` : "";
  const usage = `预算 ${budget.budgetId}（${budget.budgetMonth}）已用 ${budget.usedCalls} / ${budget.limitCalls} 次，金额已用 ${amount(budget.chargedUnits)} / ${amount(budget.limitUnits)}${currency}`;
  if (budget.inFlight) return `${usage} · 有一次调用正在进行`;
  if (budget.blocked || (budget.refusalReason && budget.refusalReason !== "budget-busy")) {
    const last = budget.lastCallState
      ? ` · 最近一次调用：${budget.lastCallState}${budget.lastErrorType ? ` / ${budget.lastErrorType}` : ""}`
      : "";
    return `${usage} · 已暂停，原因见下方运行状态${last}`;
  }
  return usage;
}
