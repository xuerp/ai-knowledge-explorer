import type { Claim, Entity, Evidence, GraphEdge, TimelineEntry } from "@/domain/types";
import type { CandidateCreateRequest } from "@/domain/manual-candidate";
import { expireAuthSession, readAuthToken } from "@/services/auth-session";
import { apiAvailabilityError, authResponseError } from "@/services/auth-errors";
import { fetchWithNetworkRetry } from "@/services/fetch-with-retry";
import type { KnowledgeFreshness } from "@/domain/knowledge-freshness";
import type { ReviewReasonCategory } from "@/domain/review-decision";
import type { AccountRole, AccountUpdate, ManagedUser, UserPage } from "@/domain/admin-users";

const apiBaseUrl = import.meta.env.VITE_API_BASE_URL?.trim()?.replace(/\/$/, "") ?? "";

export interface AdminUser {
  email: string;
  role: "viewer" | "reviewer" | "admin";
}

export type ReviewWorkspaceData = {
  queue: ReviewQueueItem[];
  entities: Entity[];
  extractionPlan: ExtractionPlanItem[];
  sources: SourceView[];
  runs: IngestionRun[];
  audit: AuditEntry[];
  outbox: OutboxEntry[];
  quality: DataQualityReport | null;
  integrations: IntegrationStatus | null;
  operations: OperationsDiagnostics | null;
  productionReadiness: ProductionReadiness | null;
  reviewInventory: ReviewInventoryReport | null;
  build: HealthStatus | null;
  claimEntityAudit: ClaimEntityAuditReport | null;
  relationClaimAudit: RelationClaimAuditReport | null;
  loadWarnings: string[];
  diagnosticsPending: boolean;
};

export interface HealthStatus {
  ok: boolean;
  release: string;
  buildCommit: string;
  schemaRevision: string;
  builtAt?: string | null;
  environment: string;
  dataMode: "demo" | "live";
  database: string;
  adminWritesEnabled: boolean;
  authEnabled: boolean;
}

export interface ClaimEntityAuditReport {
  generatedAt: string;
  publicClaimCount: number;
  linkedClaimCount: number;
  missingOrInvalidCount: number;
  deterministicRepairCount: number;
  manualReviewCount: number;
  items: Array<{
    claimId: string;
    reviewJobId?: string | null;
    version?: number | null;
    currentEntityId?: string | null;
    subject?: string | null;
    resolution: "deterministic" | "review-required" | "ambiguous" | "unresolved" | "invalid";
    proposedEntityId?: string | null;
    candidateEntityIds: string[];
    reason: string;
    recommendedAction?: "assign" | "retract" | null;
    recommendedEntityId?: string | null;
    recommendationReason?: string | null;
  }>;
}

export interface ClaimEntityRepairReport {
  generatedAt: string;
  mode: "dry-run" | "apply";
  total: number;
  repairableCount: number;
  repairedCount: number;
  items: Array<{
    reviewJobId: string;
    claimId: string;
    previousEntityId?: string | null;
    proposedEntityId?: string | null;
    status: "repairable" | "repaired" | "skipped";
    reason: string;
  }>;
}

export interface ClaimEntityResolutionResult {
  reviewJobId: string;
  claimId: string;
  status: "assigned" | "retracted";
  previousEntityId?: string | null;
  entityId?: string | null;
  lifecycleStatus: "current" | "retracted";
  version: number;
}

export interface RelationClaimAuditReport {
  generatedAt: string;
  totalRelationClaims: number;
  linkedCount: number;
  repairableCount: number;
  manualReviewCount: number;
  items: Array<{
    reviewJobId: string;
    claimId: string;
    sourceEntityId?: string | null;
    predicate?: string | null;
    targetReference?: string | null;
    proposedTargetEntityId?: string | null;
    relationId?: string | null;
    relationKind?: string | null;
    status: "repairable" | "linked" | "review-required" | "invalid";
    reason: string;
  }>;
}

export interface RelationClaimRepairReport {
  generatedAt: string;
  mode: "dry-run" | "apply";
  total: number;
  repairableCount: number;
  repairedCount: number;
  items: Array<{
    reviewJobId: string;
    claimId: string;
    relationId?: string | null;
    status: "repairable" | "repaired" | "skipped";
    reason: string;
  }>;
}

export interface FilterSuggestion {
  evidenceVersion: string;
  id: string;
  version: number;
  reason: ReviewReasonCategory | null;
  text: string;
  basis: string;
  match?: string;
  reviewedAt?: string;
  dates: (string | null)[];
  priorDates: (string | null)[];
  sources: { url: string; excerpt: string }[];
}
export interface FilterRun {
  id: number;
  at: string;
  rule: string;
  sourceId: string;
  snapshotId: string;
  checked: number;
  removed: number;
  characters: number;
  avoided: number;
  calls: number;
  total: number;
  rejected: number;
  merged: number;
  published: number;
  other: number;
  created: number;
  details: {
    reason: string;
    offset: number;
    length: number;
    dates: string[];
    match?: string;
    text?: string;
  }[];
}
export interface ReviewQueueItem {
  snapshotId?: string | null;
  dedupStatus?: string | null;
  relatedClaimId?: string | null;
  disputed?: boolean;
  opposingClaims?: Claim[];
  opposingEvidence?: Evidence[];
  id: string;
  entityId?: string;
  claim: {
    id: string;
    text: Claim["text"];
    confidence: string;
    subject?: string;
    predicate?: string;
    objectOrValue?: string;
    sourceIds?: string[];
    validFrom?: string;
    validTo?: string;
  };
  evidenceIds: string[];
  evidenceItems: Evidence[];
  conflictClaimIds: string[];
  status: "pending" | "approved" | "rejected" | "needs-more-evidence";
  createdAt: string;
  reviewedAt?: string;
  version: number;
  reasonCategory?: ReviewReasonCategory;
  reasonNote?: string;
  reviewReason?: string;
  reviewMethod?: "human" | "automation";
  lifecycleStatus?: "current" | "superseded" | "historical" | "retracted";
  publicationAction?: "new" | "merged-evidence" | "superseding";
  approvalBasis?: "stated" | "inferred";
  inferenceNote?: string | null;
  targetClaimId?: string;
  supersededByClaimId?: string;
}

import type { SpecField } from "@/domain/spec-fields";

export interface SpecUpdateCandidate {
  entityId: string;
  entityName: { zh: string; en: string };
  field: SpecField;
  cardValue?: string | null;
  factValue: string;
  claimId: string;
  claimText: { zh: string; en: string };
  validFrom?: string | null;
  sourceIds: string[];
}

export interface SpecAdoption {
  expectedValue?: string | null;
  expectedClaimId?: string;
  entityId: string;
  field: SpecField;
  claimId: string;
  value?: string;
}

export interface ReviewInventoryReport {
  generatedAt: string;
  openTotal: number;
  decidedTotal?: number;
  byEntity: Record<string, number>;
  bySource: Record<string, number>;
  byMonth: Record<string, number>;
  riskCounts: Record<string, number>;
  deterministicDuplicateGroups: number;
  possibleUpdateGroups: number;
  conflictItems: number;
  missingEvidenceItems: number;
  invalidAnchorItems: number;
  staleItems: number;
  duplicateWithPublishedItems: number;
}

export interface SourceView {
  primaryState?: string;
  purpose?: string;
  revision?: number;
  disposition?: string;
  dispositionReason?: string;
  waitingRetry?: boolean;
  id: string;
  title: string;
  publisher: string;
  url: string;
  fetchUrl?: string;
  effectiveFetchUrl: string;
  fallbackUrls: string[];
  lastSuccessfulFetchUrl?: string;
  active: boolean;
  fetchEnabled: boolean;
  fetchIntervalMinutes: number;
  nextFetchAt?: string;
  lastSeenAt?: string;
  consecutiveFailures: number;
  lastFetchError?: string;
  failureKind?:
    | "not-found"
    | "network"
    | "timeout"
    | "rate-limited"
    | "upstream"
    | "blocked"
    | "redirect"
    | "allowlist"
    | "content"
    | "unknown";
  autoPausedAt?: string;
  healthState: "healthy" | "retrying" | "paused" | "manual" | "unverified";
  fetchLeaseExpiresAt?: string;
  lastProbeAt?: string;
  lastProbeStatus?: "passed" | "failed";
  lastProbeError?: string;
  lastProbeContentType?: string;
  lastProbeReadableCharacters?: number;
  collectionStrategy: "automatic" | "manual" | "unverified";
  collectionReason: string;
}

export interface SourceProbeResult {
  sourceId: string;
  url: string;
  contentType: string;
  readableCharacters: number;
  etag?: string;
  lastModified?: string;
}

export interface IngestionRun {
  resultLabel?: string;
  attempts?: {
    position: number;
    role: string;
    outcome: string;
    httpStatus?: number;
    sanitizedUrl: string;
  }[];
  id: string;
  sourceId: string;
  status: string;
  changeType: string;
  startedAt: string;
  finishedAt: string;
  snapshotId?: string;
  error?: string;
}

export interface DocumentSnapshotView {
  id: string;
  sourceId: string;
  contentHash: string;
  contentPreview: string;
  readableCharacters: number;
  observedAt: string;
  publishedAt?: string;
  previousSnapshotId?: string;
}

export interface AuditEntry {
  id: number;
  actor: string;
  action: string;
  targetType: string;
  targetId: string;
  createdAt: string;
}

export interface OutboxEntry {
  id: string;
  toEmail: string;
  subject: string;
  status: "queued" | "retrying" | "sending" | "sent" | "failed";
  createdAt: string;
  sentAt?: string;
  attemptCount: number;
  lastAttemptAt?: string;
  nextAttemptAt?: string;
  deliveryLeaseExpiresAt?: string;
  error?: string;
}

export interface AutomationRun {
  id: string;
  workerId: string;
  trigger: "scheduled" | "manual";
  status: "running" | "succeeded" | "partial" | "failed";
  startedAt: string;
  finishedAt?: string;
  durationMs?: number;
  result?: Record<string, unknown>;
  error?: string;
}

export interface OperationsDiagnostics {
  generatedAt: string;
  heartbeatStatus: "healthy" | "stale" | "missing";
  staleAfterSeconds: number;
  worker?: {
    workerId: string;
    state: "starting" | "running" | "idle" | "failed" | "stopped";
    startedAt: string;
    heartbeatAt: string;
    heartbeatAgeSeconds: number;
    nextCycleAt?: string;
    lastCycleId?: string;
    lastCycleStartedAt?: string;
    lastCycleFinishedAt?: string;
    lastCycleStatus?: "running" | "succeeded" | "partial" | "failed";
    consecutiveFailures: number;
    lastError?: string;
  };
  recentRuns: AutomationRun[];
  queues: {
    automaticSources: number;
    sourcesDue: number;
    sourcesRetrying: number;
    sourcesPaused: number;
    extractionReady: number;
    extractionRetrying: number;
    emailQueued: number;
    emailRetrying: number;
    emailSending: number;
    emailFailed: number;
  };
  freshness?: KnowledgeFreshness | null;
}

export interface DataQualityReport {
  evaluationScope: "overview" | "full";
  entityCount: number;
  claimCount: number;
  evidenceCount: number;
  relationCount: number;
  timelineEntryCount: number;
  officialEvidenceCount: number;
  reviewedEvidenceCount: number;
  freshEvidenceCount: number;
  evidenceDomainCount: number;
  verifiedContentCount: number;
  conflictContentCount: number;
  evidenceReferenceCoverage: number;
  officialEvidenceRatio: number;
  reviewedEvidenceRatio: number;
  freshEvidenceRatio: number;
  verifiedContentRatio: number;
  claimsRequired: number;
  claimsRemaining: number;
  coreEntitiesBelowFiveRelations: string[];
  coreEntityRelationCounts: Record<string, number>;
  coreEntityRelationLabels: Record<string, { zh: string; en: string }>;
  coreRelationDeficit: number;
  goldenQuestions?: GoldenQuestionReport;
  claimsWithMissingEvidence: string[];
  claimsWithMissingEntity: string[];
  claimsWithMissingFactDate: string[];
  eventsWithMissingFactDate?: string[];
  relationsWithMissingEvidence: string[];
  timelineEntriesWithMissingEvidence: string[];
  liveReady: boolean;
  issues: string[];
}

export interface GoldenQuestionReport {
  total: number;
  passed: number;
  failed: number;
  passRatio: number;
  requiredRatio: number;
  ready: boolean;
  retrievalPassRatio?: number;
  ragReady?: boolean;
  ragMetrics?: {
    entityRecallAt8: number;
    claimRecallAt8: number;
    citationCoverage: number;
    officialSourceRatio: number;
    temporalAccuracy: number;
    refusalAccuracy: number;
    lifecyclePrecision: number;
  };
  results: Array<{
    id: string;
    question: string;
    passed: boolean;
    matchedEntityIds: string[];
    missingEntityIds: string[];
    reason: string;
    retrievedClaimIds: string[];
    retrievalPassed?: boolean;
    entityRecallAt8?: number;
    citationCoverage?: number;
  }>;
}

export interface IntegrationStatus {
  extractionConfigured: boolean;
  extractionPipelineVersion: string;
  extractionEndpointHost?: string;
  extractionModel?: string;
  extractionReasoningEffort?: string | null;
  extractionMaxCompletionTokens?: number | null;
  automaticExtractionEnabled: boolean;
  automaticExtractionMaxSnapshotsPerCycle: number;
  automaticExtractionMaxCandidatesPerSnapshot: number;
  automaticExtractionRetryMinutes: number;
  automaticRelationApprovalEnabled: boolean;
  retrievalMode: "lexical" | "hybrid";
  embeddingConfigured: boolean;
  embeddingProvider: "none" | "cloudflare";
  embeddingModel?: string;
  embeddingVersion?: string;
  embeddingDimension?: number;
  embeddingDailyNeuronBudget?: number;
  embeddingDailyApiCallBudget?: number;
  smtpConfigured: boolean;
  smtpHost?: string;
  smtpFrom?: string;
  emailDeliveryProvider: "smtp" | "resend";
  emailDeliveryEndpointHost?: string;
  fetchAllowedHosts: string[];
  registeredSources: number;
  automaticSources: number;
  digestTimezone: string;
  extractionBudget?: {
    endpointHost?: string | null;
    endpointPath?: string | null;
    sameEndpointAsLegacy: boolean;
    sameKeyAsLegacy: boolean;
    model: string;
    protocol: string;
    budgetId: string;
    budgetMonth: string;
    currency?: string;
    sourceIds: string[];
    limitCalls: number;
    usedCalls: number;
    chargedUnits: number;
    limitUnits: number;
    blocked: boolean;
    inFlight: boolean;
    refusalReason?: string | null;
    lastCallState?: string | null;
    lastErrorType?: string | null;
  } | null;
}

export interface ExtractionProbeResult {
  configured: boolean;
  passed: boolean;
  checkedAt: string;
  latencyMs: number;
  endpointHost?: string;
  model?: string;
  errorCode?: string;
  detail: string;
}

export interface ExtractionPlanItem {
  continuation?: string | null;
  sourceId: string;
  sourceTitle: string;
  snapshotId: string;
  observedAt: string;
  readableCharacters: number;
}

export interface ProductionReadinessCheck {
  code: string;
  title: string;
  status: "ready" | "blocked" | "warning" | "manual";
  detail: string;
  action?: string;
}

export interface ProductionReadiness {
  generatedAt: string;
  automatedReady: boolean;
  blockingCount: number;
  warningCount: number;
  checks: ProductionReadinessCheck[];
  manualChecks: ProductionReadinessCheck[];
}

async function request<T>(
  path: string,
  options: RequestInit = {},
  token?: string,
  timeoutMs = 30_000,
  totalCount?: { value: number },
): Promise<T> {
  if (!apiBaseUrl) {
    throw new Error("VITE_API_BASE_URL is not configured.");
  }
  const response = await fetchWithNetworkRetry(
    `${apiBaseUrl}${path}`,
    {
      ...options,
      cache: options.cache ?? (token ? "no-store" : undefined),
      headers: {
        Accept: "application/json",
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...options.headers,
      },
    },
    { timeoutMs },
  );
  if (!response.ok) {
    if (response.status === 401 && token && readAuthToken() === token) {
      expireAuthSession();
    }
    const availabilityError = apiAvailabilityError(response.status);
    if (availabilityError) throw availabilityError;
    const authError = authResponseError(response.status, Boolean(token), path);
    if (authError) throw authError;
    const detail = (await response.json().catch(() => null)) as { detail?: string } | null;
    if (path.startsWith("/api/v2/admin/users")) {
      throw new Error(
        response.status === 403
          ? "仅管理员可以管理用户账户。"
          : detail?.detail || "账户操作未完成，请稍后重试。",
      );
    }
    throw new Error(`${path}：${detail?.detail || `请求失败（${response.status}）`}`);
  }
  if (totalCount) {
    const parsed = Number(response.headers.get("X-Total-Count"));
    totalCount.value = Number.isFinite(parsed) ? parsed : 0;
  }
  return (await response.json()) as T;
}

export interface ModelPlacementOptions {
  entityId: string;
  name: string;
  familyId: string;
  productLineId: string | null;
  families: { id: string; name: string; vendor: string }[];
  productLines: Record<string, { id: string; name: string }[]>;
}

export const adminApi = {
  feedback: (token: string, offset: number) =>
    request<{ items: FilterSuggestion[]; more: boolean }>(
      `/api/v2/admin/review-feedback?offset=${offset}`,
      {},
      token,
    ),
  filterRuns: (token: string, offset: number) =>
    request<{ items: FilterRun[]; more: boolean }>(
      `/api/v2/admin/review-feedback/runs?offset=${offset}`,
      {},
      token,
    ),
  restoreFilter: (token: string, run: number, index: number) =>
    request<ReviewQueueItem>(
      `/api/v2/admin/review-feedback/${run}/${index}/restore`,
      { method: "POST" },
      token,
    ),
  disputed: (token: string, offset: number) =>
    request<ReviewQueueItem[]>(
      `/api/v2/admin/review-queue?scope=disputed&offset=${offset}&limit=21`,
      {},
      token,
    ),
  conflict: (token: string, item: ReviewQueueItem, basis: string) =>
    request<{ version: number; disputed: boolean }>(
      `/api/v2/admin/review-queue/${encodeURIComponent(item.id)}/conflict`,
      {
        method: "POST",
        body: JSON.stringify({
          action: item.disputed ? "resolve" : "dispute",
          basis,
          expectedVersion: item.version,
          idempotencyKey: crypto.randomUUID(),
        }),
      },
      token,
    ),
  rejectSuggestions: (token: string, items: FilterSuggestion[], reasonNote?: string) =>
    request<ReviewQueueItem[]>(
      "/api/v2/admin/review-queue/batch-reject",
      {
        method: "POST",
        body: JSON.stringify({
          items: items.map(({ id, version, evidenceVersion, reason }) => ({
            evidenceVersion,
            id,
            expectedVersion: version,
            reasonCategory: reason,
            reasonNote,
          })),
        }),
      },
      token,
    ),
  users: (token: string, query: { q: string; role: string; status: string; offset: number }) =>
    request<UserPage>(
      `/api/v2/admin/users?${new URLSearchParams({
        q: query.q,
        status: query.status,
        offset: String(query.offset),
        limit: "20",
        ...(query.role !== "all" ? { role: query.role } : {}),
      })}`,
      {},
      token,
    ),
  createUser: (token: string, payload: { email: string; password: string; role: AccountRole }) =>
    request<ManagedUser>(
      "/api/v2/admin/users",
      { method: "POST", body: JSON.stringify(payload) },
      token,
    ),
  updateUser: (token: string, id: string, payload: AccountUpdate) =>
    request<ManagedUser>(
      `/api/v2/admin/users/${encodeURIComponent(id)}`,
      { method: "PATCH", body: JSON.stringify(payload) },
      token,
    ),
  resetUserPassword: (
    token: string,
    id: string,
    payload: { password: string; expectedVersion: number },
  ) =>
    request<ManagedUser>(
      `/api/v2/admin/users/${encodeURIComponent(id)}/reset-password`,
      { method: "POST", body: JSON.stringify(payload) },
      token,
    ),
  publicCoverage: (token: string) =>
    request<{
      at: string;
      facts: number;
      reviews: number;
      rejected: number;
      rows: { label: string; group: string; known: number; negative: number; unknown: number }[];
    }>("/api/v2/admin/public-coverage", {}, token),
  knowledgeGaps: (token: string) =>
    request<
      {
        object: string;
        dimension: string;
        part: string;
        confirmed: boolean;
        requests: string[];
        reviews: string[];
        state: string;
        next: string;
      }[]
    >("/api/v2/admin/knowledge-gaps", {}, token),
  entryRequests: async (token: string, offset = 0, status = "all", query = "", kind = "all") => {
    const totalCount = { value: 0 };
    const items = await request<import("./entry-request-types").EntryRequestView[]>(
      `/api/v2/admin/entry-requests?${new URLSearchParams({ offset: String(offset), limit: "5", ...(kind !== "all" ? { kind } : {}), ...(status !== "all" ? { status } : {}), ...(query.trim() ? { q: query.trim() } : {}) })}`,
      {},
      token,
      30_000,
      totalCount,
    );
    return { items, total: totalCount.value };
  },
  disposition: (
    token: string,
    source: SourceView,
    action: string,
    reason: string,
    confirm: boolean,
  ) =>
    request<{ status: number; reason?: string; applied: boolean }[]>(
      "/api/v2/admin/sources/dispositions",
      {
        method: "POST",
        body: JSON.stringify({
          sourceIds: [source.id],
          expectedRevisions: { [source.id]: source.revision ?? 0 },
          action,
          reason,
          confirm,
        }),
      },
      token,
    ),
  inventory: (token: string) =>
    request<{
      rows: {
        name: string;
        key: string;
        vendor: string;
        sourceUrl: string;
        snapshotId: string;
        excerpt: string;
        position: number;
        observedAt: string;
        ability: string;
        reason?: string;
        state: string;
        next: string;
        issues: string[];
        entityId?: string;
        requestId?: string;
        confirmed: boolean;
        lastHandled?: string;
        officialId?: string;
        aliases: string[];
        family?: string;
        lifecycle: string;
        scope: string;
      }[];
      groups: Record<string, Record<string, number>>;
      unique: number;
    }>("/api/v2/admin/entry-requests/inventory", {}, token),
  confirmInventory: (token: string, key: string, id: string) =>
    request<{ confirmed: boolean }>(
      `/api/v2/admin/entry-requests/inventory/${key}?snapshot_id=${encodeURIComponent(id)}`,
      { method: "POST" },
      token,
    ),
  auditRequests: (token: string, offset: number) =>
    request<
      {
        id: string;
        name?: string;
        kind?: import("./entry-request-types").EntryRequestKind;
        basis: string;
        state: string;
        next: string;
      }[]
    >(`/api/v2/admin/entry-requests/audit?offset=${offset}`, {}, token),
  reopenRequest: (token: string, id: string, version: number, reviewerNote: string) =>
    request<import("./entry-request-types").EntryRequestView>(
      `/api/v2/admin/entry-requests/${encodeURIComponent(id)}/reopen`,
      {
        method: "POST",
        body: JSON.stringify({
          version,
          reviewerNote,
          status: "in-review",
          conclusion: "确认重开",
        }),
      },
      token,
    ),
  reviewEntryRequest: (
    token: string,
    id: string,
    payload: import("./entry-request-types").EntryRequestDecision,
  ) =>
    request<import("./entry-request-types").EntryRequestView>(
      `/api/v2/admin/entry-requests/${encodeURIComponent(id)}`,
      { method: "PATCH", body: JSON.stringify(payload) },
      token,
    ),
  retryEntryRequest: (
    token: string,
    id: string,
    payload: import("./entry-request-types").EntryRequestRetry,
  ) =>
    request<import("./entry-request-types").EntryRequestView>(
      `/api/v2/admin/entry-requests/${encodeURIComponent(id)}/retry`,
      { method: "POST", body: JSON.stringify(payload) },
      token,
    ),
  saveVerificationParts: (
    token: string,
    id: string,
    payload: { version: number; parts: import("./entry-request-types").VerificationPart[] },
  ) =>
    request<import("./entry-request-types").EntryRequestView>(
      `/api/v2/admin/entry-requests/${encodeURIComponent(id)}/verification-parts`,
      { method: "PUT", body: JSON.stringify(payload) },
      token,
    ),
  entryModelDraft: (token: string, id: string) =>
    request<import("./entry-request-types").EntryModelDraft>(
      `/api/v2/admin/entry-requests/${encodeURIComponent(id)}/model-draft`,
      {},
      token,
    ),
  createRequestedModel: (
    token: string,
    id: string,
    payload: import("./entry-request-types").EntryModelCreate,
  ) =>
    request<import("./entry-request-types").EntryRequestView>(
      `/api/v2/admin/entry-requests/${encodeURIComponent(id)}/create-model`,
      { method: "POST", body: JSON.stringify(payload) },
      token,
    ),
  createRequestedEntity: (
    token: string,
    id: string,
    payload: import("./entry-request-types").EntryEntityCreate,
  ) =>
    request<import("./entry-request-types").EntryRequestView>(
      `/api/v2/admin/entry-requests/${encodeURIComponent(id)}/create-entity`,
      { method: "POST", body: JSON.stringify(payload) },
      token,
    ),
  configured: Boolean(apiBaseUrl),

  async login(email: string, password: string) {
    return request<{
      accessToken: string;
      user: AdminUser;
    }>(
      "/api/v2/auth/login",
      {
        method: "POST",
        body: JSON.stringify({ email, password }),
      },
      undefined,
      90_000,
    );
  },

  me: (token: string, signal?: AbortSignal) =>
    request<AdminUser>("/api/v2/auth/me", { signal }, token),

  operations: (token: string) =>
    request<OperationsDiagnostics>("/api/v2/admin/operations", {}, token),

  productionReadiness: (token: string) =>
    request<ProductionReadiness>("/api/v2/admin/production-readiness", {}, token),

  goldenQuestions: (token: string) =>
    request<GoldenQuestionReport>("/api/v2/admin/golden-questions", {}, token, 120_000),

  claimEntityRepair: (token: string, mode: "dry-run" | "apply", claimIds: string[] = []) =>
    request<ClaimEntityRepairReport>(
      "/api/v2/admin/claim-entity-repair",
      {
        method: "POST",
        body: JSON.stringify({ mode, claimIds }),
      },
      token,
    ),

  claimEntityResolution: (
    token: string,
    payload: {
      claimId: string;
      action: "assign" | "retract";
      entityId?: string;
      expectedVersion: number;
      reason: string;
    },
  ) =>
    request<ClaimEntityResolutionResult>(
      "/api/v2/admin/claim-entity-resolution",
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
      token,
    ),

  relationClaimRepair: (token: string, mode: "dry-run" | "apply", claimIds: string[] = []) =>
    request<RelationClaimRepairReport>(
      "/api/v2/admin/relation-claim-repair",
      {
        method: "POST",
        body: JSON.stringify({ mode, claimIds }),
      },
      token,
    ),

  async workspace(
    token: string,
    role: AdminUser["role"],
    {
      onQueue,
      signal,
    }: { onQueue?: (data: ReviewWorkspaceData) => void; signal?: AbortSignal } = {},
  ): Promise<ReviewWorkspaceData> {
    const options = { signal };
    const [openQueue, historyQueue, entities] = await Promise.all([
      request<ReviewQueueItem[]>("/api/v2/admin/review-queue?scope=open&limit=500", options, token),
      request<ReviewQueueItem[]>(
        "/api/v2/admin/review-queue?scope=history&limit=100",
        options,
        token,
      ),
      request<Entity[]>("/api/v2/entities", options, token),
    ]);
    signal?.throwIfAborted();
    const queueData: ReviewWorkspaceData = {
      queue: [...openQueue, ...historyQueue],
      entities,
      extractionPlan: [],
      sources: [],
      runs: [],
      audit: [],
      outbox: [],
      quality: null,
      integrations: null,
      operations: null,
      productionReadiness: null,
      reviewInventory: null,
      build: null,
      claimEntityAudit: null,
      relationClaimAudit: null,
      loadWarnings: [],
      diagnosticsPending: true,
    };
    onQueue?.(queueData);

    const [inventoryResult, healthResult, entityAuditResult, relationAuditResult] =
      await Promise.all([
        settle(
          "审核盘点",
          request<ReviewInventoryReport>("/api/v2/admin/review-queue-inventory", options, token),
          null,
        ),
        settle("构建信息", request<HealthStatus>("/health", options), null),
        settle(
          "Claim 实体审计",
          request<ClaimEntityAuditReport>("/api/v2/admin/claim-entity-audit", options, token),
          null,
        ),
        settle(
          "历史关系审计",
          request<RelationClaimAuditReport>("/api/v2/admin/relation-claim-audit", options, token),
          null,
        ),
      ]);
    signal?.throwIfAborted();
    const common = {
      ...queueData,
      reviewInventory: inventoryResult.value,
      build: healthResult.value,
      claimEntityAudit: entityAuditResult.value,
      relationClaimAudit: relationAuditResult.value,
      loadWarnings: [inventoryResult, healthResult, entityAuditResult, relationAuditResult].flatMap(
        ({ warning }) => (warning ? [warning] : []),
      ),
      diagnosticsPending: false,
    };
    if (role !== "admin") return common;
    const [extractionPlan, sources, runs, audit, outbox, quality, integrations, operations] =
      await Promise.all([
        settle(
          "批量抽取计划",
          request<ExtractionPlanItem[]>("/api/v2/admin/extraction-plan?limit=30", options, token),
          [],
        ),
        settle("信源", request<SourceView[]>("/api/v2/admin/sources", options, token), []),
        settle(
          "采集记录",
          request<IngestionRun[]>("/api/v2/admin/ingestion-runs", options, token),
          [],
        ),
        settle("审计日志", request<AuditEntry[]>("/api/v2/admin/audit-log", options, token), []),
        settle(
          "邮件 Outbox",
          request<OutboxEntry[]>("/api/v2/admin/email-outbox", options, token),
          [],
        ),
        settle(
          "数据质量",
          request<DataQualityReport>("/api/v2/admin/data-quality", options, token),
          null,
        ),
        settle(
          "外部集成",
          request<IntegrationStatus>("/api/v2/admin/integrations", options, token),
          null,
        ),
        settle(
          "运行诊断",
          request<OperationsDiagnostics>("/api/v2/admin/operations", options, token),
          null,
        ),
      ]);
    signal?.throwIfAborted();
    const sections = [
      extractionPlan,
      sources,
      runs,
      audit,
      outbox,
      quality,
      integrations,
      operations,
    ];
    return {
      ...common,
      extractionPlan: extractionPlan.value,
      sources: sources.value,
      runs: runs.value,
      audit: audit.value,
      outbox: outbox.value,
      quality: quality.value,
      integrations: integrations.value,
      operations: operations.value,
      loadWarnings: [
        ...common.loadWarnings,
        ...sections.flatMap(({ warning }) => (warning ? [warning] : [])),
      ],
    };
  },

  decide: (
    token: string,
    id: string,
    action: "approve" | "reject",
    expectedVersion: number,
    reason: string | undefined,
    reasonCategory?: ReviewReasonCategory,
    inferred?: { note?: string },
  ) =>
    request<ReviewQueueItem>(
      `/api/v2/admin/review-queue/${encodeURIComponent(id)}/${action}`,
      {
        method: "POST",
        body: JSON.stringify({
          expectedVersion,
          reason,
          reasonNote: reason,
          reasonCategory,
          ...(inferred
            ? {
                approvalBasis: "inferred",
                ...(inferred.note ? { inferenceNote: inferred.note } : {}),
              }
            : action === "approve"
              ? { approvalBasis: "stated" }
              : {}),
        }),
      },
      token,
    ),

  changePublicationState: (
    token: string,
    item: ReviewQueueItem,
    action: "retract" | "restore",
    reason: string,
  ) =>
    request<ReviewQueueItem>(
      `/api/v2/admin/review-queue/${encodeURIComponent(item.id)}/publication-state`,
      {
        method: "POST",
        body: JSON.stringify({ action, expectedVersion: item.version, reason }),
      },
      token,
    ),

  decideLifecycle: (
    token: string,
    id: string,
    action: "merged-evidence" | "superseding",
    target: ReviewQueueItem,
    expectedVersion: number,
    idempotencyKey: string,
    reason: string,
  ) =>
    request<ReviewQueueItem>(
      `/api/v2/admin/review-queue/${encodeURIComponent(id)}/${
        action === "merged-evidence" ? "merge-evidence" : "approve-superseding"
      }`,
      {
        method: "POST",
        body: JSON.stringify({
          expectedVersion,
          targetClaimId: target.claim.id,
          expectedTargetVersion: target.version,
          idempotencyKey,
          reason,
        }),
      },
      token,
    ),

  batchApprove: (
    token: string,
    items: Array<{ id: string; expectedVersion: number; reason: string }>,
  ) =>
    request<ReviewQueueItem[]>(
      "/api/v2/admin/review-queue/batch-approve",
      {
        method: "POST",
        body: JSON.stringify({ items }),
      },
      token,
    ),

  duplicateCleanup: (
    token: string,
    items: Array<{ id: string; claimId: string; version: number }>,
    confirm: boolean,
  ) =>
    request<
      Array<{
        id: string;
        claimId: string;
        version: number;
        pending: string;
        approved: string;
        basis: string;
        urls: string[];
        skip?: string;
      }>
    >(
      "/api/v2/admin/review-jobs/duplicate-cleanup",
      { method: "POST", body: JSON.stringify({ items, confirm }) },
      token,
    ),
  batchMergeDuplicates: (token: string, limit = 50) =>
    request<ReviewQueueItem[]>(
      `/api/v2/admin/review-queue/batch-merge-duplicates?limit=${limit}`,
      { method: "POST" },
      token,
    ),

  batchRejectInvalid: (token: string, limit = 50) =>
    request<ReviewQueueItem[]>(
      `/api/v2/admin/review-queue/batch-reject-invalid?limit=${limit}`,
      { method: "POST" },
      token,
    ),

  batchRejectRetired: (token: string, limit = 50) =>
    request<ReviewQueueItem[]>(
      `/api/v2/admin/review-queue/batch-reject-retired?limit=${limit}`,
      { method: "POST" },
      token,
    ),

  batchVerifyAutomation: (
    token: string,
    items: Array<{ id: string; expectedVersion: number; reason: string }>,
  ) =>
    request<ReviewQueueItem[]>(
      "/api/v2/admin/review-queue/batch-verify-automation",
      {
        method: "POST",
        body: JSON.stringify({ items }),
      },
      token,
    ),

  runIngestion: (token: string) =>
    request<{ due: number; succeeded: number; unchanged: number; failed: number }>(
      "/api/v2/admin/ingestion/run",
      { method: "POST" },
      token,
    ),

  updateSource: (
    token: string,
    id: string,
    changes: Partial<
      Pick<SourceView, "active" | "fetchEnabled" | "fetchIntervalMinutes" | "fallbackUrls">
    > & { fetchUrl?: string | null },
  ) =>
    request<SourceView>(
      `/api/v2/admin/sources/${encodeURIComponent(id)}`,
      { method: "PATCH", body: JSON.stringify(changes) },
      token,
    ),

  retrySource: (token: string, id: string, expectedFailureCount: number) =>
    request<SourceView>(
      `/api/v2/admin/sources/${encodeURIComponent(id)}/retry`,
      { method: "POST", body: JSON.stringify({ expectedFailureCount }) },
      token,
    ),

  probeSource: (token: string, id: string) =>
    request<SourceProbeResult>(
      `/api/v2/admin/sources/${encodeURIComponent(id)}/probe`,
      { method: "POST" },
      token,
    ),

  probeExtraction: (token: string) =>
    request<ExtractionProbeResult>(
      "/api/v2/admin/integrations/extraction/probe",
      { method: "POST" },
      token,
    ),

  collectSource: (token: string, id: string) =>
    request<{ due: number; succeeded: number; unchanged: number; failed: number }>(
      `/api/v2/admin/sources/${encodeURIComponent(id)}/collect`,
      { method: "POST" },
      token,
    ),

  sourceSnapshots: (token: string, id: string) =>
    request<DocumentSnapshotView[]>(
      `/api/v2/admin/sources/${encodeURIComponent(id)}/snapshots?limit=5`,
      {},
      token,
    ),

  createSource: (
    token: string,
    source: Pick<SourceView, "id" | "title" | "publisher" | "url"> & {
      fetchUrl?: string;
      fallbackUrls?: string[];
    },
  ) =>
    request<SourceView>(
      "/api/v2/admin/sources",
      { method: "POST", body: JSON.stringify(source) },
      token,
    ),

  specUpdateCandidates: (token: string) =>
    request<SpecUpdateCandidate[]>("/api/v2/admin/spec-update-candidates", {}, token),

  adoptSpecUpdate: (token: string, adoption: SpecAdoption) =>
    request<Entity>(
      "/api/v2/admin/spec-update-candidates/adopt",
      { method: "POST", body: JSON.stringify(adoption) },
      token,
    ),

  extractSource: (token: string, id: string, maxCandidates = 5, snapshotId?: string) =>
    request<ReviewQueueItem[]>(
      `/api/v2/admin/sources/${encodeURIComponent(id)}/extract`,
      { method: "POST", body: JSON.stringify({ maxCandidates, snapshotId }) },
      token,
      90_000,
    ),

  submitCandidate: (token: string, candidate: CandidateCreateRequest) =>
    request<ReviewQueueItem>(
      "/api/v2/admin/review-candidates",
      { method: "POST", body: JSON.stringify(candidate) },
      token,
    ),

  reviseCandidate: (
    token: string,
    item: ReviewQueueItem,
    revision: { textZh: string; textEn: string; reason: string; idempotencyKey: string },
  ) =>
    request<ReviewQueueItem>(
      `/api/v2/admin/review-queue/${encodeURIComponent(item.id)}/revise`,
      { method: "POST", body: JSON.stringify({ ...revision, expectedVersion: item.version }) },
      token,
    ),

  runDigest: (token: string) =>
    request<{ recipients: number; messagesQueued: number }>(
      "/api/v2/admin/digests/run",
      { method: "POST" },
      token,
    ),

  sendOutbox: (token: string) =>
    request<{ attempted: number; sent: number; failed: number }>(
      "/api/v2/admin/email-outbox/send",
      { method: "POST" },
      token,
    ),

  retryOutbox: (token: string, id: string, expectedAttemptCount: number) =>
    request<OutboxEntry>(
      `/api/v2/admin/email-outbox/${encodeURIComponent(id)}/retry`,
      { method: "POST", body: JSON.stringify({ expectedAttemptCount }) },
      token,
    ),

  modelPlacement: (token: string, entityId: string) =>
    request<ModelPlacementOptions>(
      `/api/v2/admin/entities/${encodeURIComponent(entityId)}/placement`,
      {},
      token,
    ),
  changeModelPlacement: (
    token: string,
    entityId: string,
    change: {
      familyId: string;
      productLineId?: string;
      newProductLineName?: string;
      reason?: string;
    },
  ) =>
    request<Entity>(
      `/api/v2/admin/entities/${encodeURIComponent(entityId)}/placement`,
      { method: "POST", body: JSON.stringify(change) },
      token,
    ),

  editEntity: (token: string, entityId: string, edit: import("./entity-edit-types").EntityEdit) =>
    request<Entity>(
      `/api/v2/admin/entities/${encodeURIComponent(entityId)}`,
      { method: "PATCH", body: JSON.stringify(edit) },
      token,
    ),
  createEntity: (token: string, create: import("./entity-edit-types").EntityCreate) =>
    request<Entity>(
      "/api/v2/admin/entities/new",
      { method: "POST", body: JSON.stringify(create) },
      token,
    ),
  revertLifecycle: (token: string, entityId: string) =>
    request<Entity>(
      `/api/v2/admin/entities/${encodeURIComponent(entityId)}/lifecycle/revert`,
      { method: "POST" },
      token,
    ),

  upsertEntity: (token: string, entity: Entity) =>
    request<Entity>(
      "/api/v2/admin/entities",
      { method: "POST", body: JSON.stringify(entity) },
      token,
    ),

  upsertRelation: (token: string, relation: GraphEdge) =>
    request<GraphEdge>(
      "/api/v2/admin/relations",
      { method: "POST", body: JSON.stringify(relation) },
      token,
    ),

  upsertTimeline: (token: string, entityId: string, entry: TimelineEntry) =>
    request<TimelineEntry>(
      `/api/v2/admin/entities/${encodeURIComponent(entityId)}/timeline`,
      { method: "POST", body: JSON.stringify(entry) },
      token,
    ),
};

async function settle<T>(label: string, promise: Promise<T>, fallback: T) {
  try {
    return { value: await promise, warning: null as string | null };
  } catch (error) {
    const detail = error instanceof Error ? error.message : "未知错误";
    return { value: fallback, warning: `${label}加载失败：${detail}` };
  }
}
