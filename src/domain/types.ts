export type LocalizedText = {
  zh: string;
  en: string;
};

export type EntityType =
  | "model"
  | "agent"
  | "framework"
  | "paper"
  | "benchmark"
  | "company"
  | "dataset"
  | "api"
  | "tool"
  | "application";

export type Confidence = "verified" | "inferred" | "unverified" | "conflict";
export type ReadingMode = "general" | "product" | "technical";
export type Lang = "zh" | "en";
export type Theme = "light" | "dark";
export type DataMode = "demo" | "live";
export type Freshness = "fresh" | "cached" | "stale" | "offline";

export interface Evidence {
  id: string;
  title: LocalizedText;
  url: string;
  publisher: string;
  publishedAt: string;
  collectedAt: string;
  verifiedAt?: string;
  sourceExcerpt?: string;
  sourceExcerptKind?: "quote" | "summary" | "unclassified";
  originalLanguage?: Lang;
  type: "official" | "paper" | "news" | "community" | "benchmark";
  supportsClaimIds?: string[];
  contradictsClaimIds?: string[];
}

export type Source = Evidence;

export interface Claim {
  id: string;
  entityId?: string;
  text: LocalizedText & { technical?: LocalizedText };
  confidence: Confidence;
  sourceIds: string[];
  updatedAt: string;
  validFrom?: string;
  validTo?: string;
  observedAt?: string;
  subject?: string;
  predicate?: string;
  objectOrValue?: string;
}

export interface TimelineEntry {
  id: string;
  date: string;
  dateKind?: "release" | "announcement" | "catalog-review" | null;
  releaseEntityId?: string | null;
  changeKind?: ChangeEvent["kind"] | null;
  detail?: ChangeDetail | null;
  title: LocalizedText;
  summary: LocalizedText;
  kind: "release" | "update" | "paper" | "benchmark" | "incident" | "deprecation";
  sourceIds: string[];
  confidence: Confidence;
}

export type TimelineEvent = TimelineEntry;

export type RelationKind =
  | "developed-by"
  | "based-on"
  | "competes-with"
  | "benchmarked-on"
  | "uses"
  | "cited-by"
  | "part-of"
  | "successor-of"
  | "integrates-with";

export interface GraphEdge {
  id: string;
  fromId: string;
  toId: string;
  kind: RelationKind;
  label?: LocalizedText;
  confidence: Confidence;
  sourceIds: string[];
  validFrom?: string;
  validTo?: string;
}

export type Relation = GraphEdge;

export interface DirectoryRelation {
  kind: string;
  targetId: string;
  evidenceRef: string;
  validFrom?: string | null;
  validUntil?: string | null;
}

export interface EntityDirectory {
  directoryId: string;
  subtypeId?: string | null;
  useIds: string[];
  evidenceRefs: string[];
  relations: DirectoryRelation[];
}

export interface EntitySummary {
  directory?: EntityDirectory;
  id: string;
  type: EntityType;
  slug: string;
  name: LocalizedText;
  summary: LocalizedText;
  vendor?: string;
  origin?: LocalizedText;
  status: "active" | "deprecated" | "preview" | "rumor";
  tags: string[];
  /** Browse category chosen by staff; absent means it is derived from type and tags. */
  category?: string;
  /** Model versions only: what the model makes (chat, image, speech…); absent means derived. */
  modelKind?: string;
  latestVersion?: string;
  firstReleasedAt?: string;
  lastUpdatedAt: string;
}

export type ModelReleaseStage = "stable" | "preview" | "pending" | "deprecated" | "retired";

export type ModelAccessChannelType =
  "official-api" | "first-party-product" | "managed-cloud" | "open-weights" | "restricted-access";

export interface ModelAccessChannel {
  type: ModelAccessChannelType;
  provider: string;
  modelId?: string;
  url?: string;
}

export interface ModelProductLine {
  id: string;
  name: LocalizedText;
  positioning: LocalizedText;
}

export interface ModelReleaseMetadata {
  generation: string;
  variant: string;
  positioning?: LocalizedText;
  releaseId: string;
  apiModelIds: string[];
  stage: ModelReleaseStage;
  productLine?: ModelProductLine;
  /** Current representative in the reviewed official catalog, independent of a known release date. */
  catalogCurrent?: boolean;
  releasedAt?: string;
  retirementNotBefore?: string;
  /** Successor chosen by staff; automatic updates record theirs in lifecycleUpdate. */
  replacementId?: string;
  lastVerifiedAt: string;
  accessChannels: ModelAccessChannel[];
  /** Set when an approved official lifecycle fact changed the stage or shutdown date. */
  lifecycleUpdate?: {
    claimId?: string | null;
    sourceUrl?: string | null;
    appliedAt: string;
    replacementId?: string | null;
  };
}

export interface EntityDetail extends EntitySummary {
  aliases?: string[];
  /** Present only on a concrete model release; points to its model-family entity. */
  familyId?: string;
  /** Version identity and availability for a concrete model release. */
  release?: ModelReleaseMetadata;
  specs?: {
    contextWindow?: string;
    inputPrice?: string;
    outputPrice?: string;
    modalities?: string;
    toolUse?: string;
    availability?: string;
  };
  capabilities?: Array<LocalizedText & { confidence: Confidence }>;
  metrics?: Array<{
    name: string;
    value: string;
    benchmark: string;
    date: string;
    confidence: Confidence;
    sourceIds?: string[];
  }>;
  knowledge?: {
    introduction: LocalizedText[];
    significance: LocalizedText;
    keyPoints: Array<{
      title: LocalizedText;
      description: LocalizedText;
      sourceIds?: string[];
    }>;
    useCases: Array<{
      title: LocalizedText;
      description: LocalizedText;
    }>;
    limitations: LocalizedText[];
    officialUrl?: string;
    sections?: Array<{
      id: string;
      title: LocalizedText;
      summary: LocalizedText;
      items: LocalizedText[];
      sourceIds: string[];
    }>;
  };
}

export type Entity = EntityDetail;

export interface GraphNode {
  id: string;
  entityId: string;
  type: EntityType;
  importance: number;
}

export interface GraphSnapshot {
  nodes: GraphNode[];
  edges: GraphEdge[];
  capturedAt: string;
  validAt: string;
}

export interface ChangeDetail {
  description: LocalizedText;
  before: LocalizedText;
  after: LocalizedText;
  affected: LocalizedText;
  action: LocalizedText;
}

export interface ChangeEvent {
  id: string;
  entityId: string;
  date: string;
  summary: LocalizedText;
  kind: "new" | "updated" | "deprecated" | "benchmark" | "rumor" | "pricing" | "availability";
  detail?: ChangeDetail | null;
  confidence: Confidence;
  sourceIds?: string[];
}

export type ChangeItem = ChangeEvent;

export interface ComparisonResult {
  entityIds: string[];
  generatedAt: string;
  dimensions: Array<{
    id: string;
    label: LocalizedText;
    values: Record<string, string | null>;
    sourceIds: string[];
  }>;
}

export type ResearchStepStatus = "pending" | "running" | "complete" | "failed" | "cancelled";

export interface ResearchStep {
  id: string;
  label: LocalizedText;
  status: ResearchStepStatus;
  detail?: LocalizedText;
}

export interface ResearchAnswer {
  id: string;
  question: LocalizedText;
  summary: LocalizedText;
  claimIds: string[];
  steps: ResearchStep[];
  generatedAt: string;
  status: "ready" | "insufficient-evidence" | "failed" | "cancelled";
}

export interface FollowPreference {
  entityId: string;
  intensity: "silent" | "digest" | "instant";
  addedAt: string;
  reason: LocalizedText;
}

export type FollowItem = FollowPreference;

export interface InterestProfileItem {
  id: string;
  label: LocalizedText;
  score: number;
}

export interface Notification {
  id: string;
  entityId: string;
  changeId: string;
  createdAt: string;
  readAt?: string;
  priority: "normal" | "important";
}

export interface ReviewCandidate {
  id: string;
  entityId?: string;
  claim: Claim;
  evidenceIds: string[];
  status: "pending" | "approved" | "rejected" | "needs-more-evidence";
  createdAt: string;
  reviewedAt?: string;
}

export interface SyncRun {
  id: string;
  sourceId: string;
  startedAt: string;
  finishedAt?: string;
  status: "running" | "succeeded" | "failed" | "partial";
  documentsSeen: number;
  candidatesCreated: number;
  error?: string;
}

export interface DataMeta {
  mode: DataMode;
  freshness: Freshness;
  retrievedAt: string;
  cachedAt?: string;
  message?: LocalizedText;
}

export interface KnowledgeSnapshot {
  meta: DataMeta;
  entities: EntityDetail[];
  evidence: Evidence[];
  claims: Claim[];
  timeline: Record<string, TimelineEntry[]>;
  graph: GraphSnapshot;
  changes: ChangeEvent[];
  following: FollowPreference[];
  interestProfile: InterestProfileItem[];
  researchQuestions: LocalizedText[];
  researchAnswers: ResearchAnswer[];
  notifications: Notification[];
  reviewCandidates: ReviewCandidate[];
  syncRuns: SyncRun[];
}
