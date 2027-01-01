/**
 * Mirrors backend/app/claim_normalization.py and SINGLE_VALUED_PREDICATES in
 * backend/app/quality.py, so queue hints agree with backend deduplication.
 */
const predicateAliases: Record<string, readonly string[]> = {
  "integrates-with": ["supports-automatic-connection-to", "supports-automatic-integration-with"],
  "input-price": [
    "base-input-price",
    "base-input-price-per-million-tokens",
    "standard-input-price",
    "input-token-price",
    "input-price-per-million-tokens",
    "api-input-price",
  ],
  "output-price": [
    "base-output-price",
    "base-output-price-per-million-tokens",
    "standard-output-price",
    "output-token-price",
    "output-price-per-million-tokens",
    "api-output-price",
  ],
  "context-window": [
    "has-context-window",
    "maximum-context-window",
    "supports-context-window",
    "context-length",
    "context-tokens",
  ],
  "max-output-tokens": ["maximum-output-tokens", "output-token-limit", "output-limit"],
};
const canonicalByAlias = new Map(
  Object.entries(predicateAliases).flatMap(([canonical, aliases]) =>
    [canonical, ...aliases].map((alias) => [alias, canonical] as const),
  ),
);

/** A model holds one value at a time, so a new value can replace the old one. */
const singleValuedPredicates = new Set([
  ...Object.keys(predicateAliases).filter((key) => key !== "integrates-with"),
  "released-on",
  "released-at",
  "release-date",
  "deprecated-on",
  "deprecated-at",
  "scheduled-for-retirement-on",
  "scheduled-api-shutdown-date",
  "licensed-under",
  "total-parameters",
  "active-parameters",
  "layer-count",
  "legal-form",
]);

/** Facts that record a dated event; without a date they cannot be placed in time. */
const datedEventPredicate =
  /^(release|released|launched|announced|introduced)|-(on|at)$|-date$|deprecat|retire|shutdown|changed/;
/** Matched by the pattern above but describing a standing property, not an event. */
const standingLookalikePredicate =
  /^(based|trained|focuses|collaborates|benchmarked)-on$|^(signup|accessed)-at$|^release-(stage|status|type|model)$|-status-code$/;

export function canonicalPredicate(predicate: string | null | undefined): string {
  const key = (predicate ?? "")
    .trim()
    .toLocaleLowerCase("en-US")
    .replaceAll(/[\s_]+/g, "-");
  return canonicalByAlias.get(key) ?? key;
}

export function isSingleValuedPredicate(predicate: string | null | undefined): boolean {
  return singleValuedPredicates.has(canonicalPredicate(predicate));
}

export function isDatedEventPredicate(predicate: string | null | undefined): boolean {
  const key = canonicalPredicate(predicate);
  return datedEventPredicate.test(key) && !standingLookalikePredicate.test(key);
}
