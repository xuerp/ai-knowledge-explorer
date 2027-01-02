import type { EntryRequestCategory } from "@/domain/taxonomy";

export type EntryRequestStatus = "pending" | "in-review" | "resolved" | "rejected";
export interface EntryRequestPayload {
  directoryIntent?: { directoryId: string | null; subtypeId: string | null };
  requestId: string;
  name: string;
  /** A browse category from the taxonomy, or an older kind on requests saved before it. */
  entityType: EntryRequestCategory | "product" | "organization" | "tool" | "paper" | "benchmark";
  sourceUrl: string;
  reason: string;
}
export interface EntryRequestReceipt {
  existingIds?: string[];
  id: string;
  status: EntryRequestStatus;
  createdAt: string;
}
export interface EntryRequestView
  extends EntryRequestReceipt, Omit<EntryRequestPayload, "requestId"> {
  reviewedAt: string | null;
  reviewedBy: string | null;
  reviewerNote: string | null;
  entityId: string | null;
  version: number;
  kind: EntryRequestKind;
  targetId?: string | null;
  conclusion?: string | null;
  original?: { name?: string; sourceUrl?: string; entityType?: string; reason?: string };
  origin?: string | null;
  context?: {
    directoryIntent?: EntryRequestPayload["directoryIntent"];
    manualReview?: boolean;
    dimensions?: string[];
    progress?: string;
    candidateId?: string;
    matches?: {
      id: string;
      name: string;
      english: string;
      vendor?: string;
      type: string;
      basis: string;
      pending: boolean;
      status: string;
      familyId?: string;
    }[];
    facts?: { id: string; entityId?: string; group: string; status: string }[];
    excerpt?: string;
    vendor?: string;
    discoveredAt?: string;
    officialUrl?: string;
    familyId?: string;
    objectType?: string;
    documentDate?: string;
  };
  autoState: EntryRequestAutoState | null;
  autoDetail: string | null;
  autoAttemptedAt: string | null;
  candidateIds: string[];
  candidatesOpen: number;
  candidatesApproved: number;
  candidatesRejected: number;
  verificationParts: VerificationPart[];
}
export type VerificationVerdict = "pending" | "stated" | "inferred" | "contradicted" | "unfound";
export interface VerificationPart {
  text: string;
  verdict: VerificationVerdict;
  sourceUrl: string | null;
  quote: string;
  note: string;
}
export type EntryRequestKind = "release" | "verification" | "evidence" | "visitor";
export type EntryRequestAutoState = "candidates" | "no-evidence" | "failed" | "skipped";
export interface EntryRequestDecision {
  conclusion?: string;
  status: Exclude<EntryRequestStatus, "pending">;
  version: number;
  reviewerNote?: string;
  entityId?: string;
}
export interface EntryRequestRetry {
  version: number;
  reviewerNote?: string;
  sourceUrl?: string;
  name?: string;
  entityType?:
    "model" | "coding" | "work" | "builder" | "infrastructure" | "research" | "organizations";
}
export interface EntryModelDraft {
  name: string;
  slug: string;
  entityId: string;
  familyId: string | null;
  familyName: string | null;
  siblingName: string | null;
  vendor: string | null;
  officialUrl: string;
  families: { id: string; name: string; vendor: string }[];
  exists: boolean;
}
export interface EntryModelCreate {
  directory?: import("@/domain/types").EntityDirectory;
  version: number;
  name: string;
  familyId: string;
  officialUrl: string;
  reviewerNote?: string;
}
export interface EntryEntityCreate {
  directory?: import("@/domain/types").EntityDirectory;
  version: number;
  name: string;
  category: string;
  entityType?: string;
  officialUrl: string;
  reviewerNote?: string;
}
