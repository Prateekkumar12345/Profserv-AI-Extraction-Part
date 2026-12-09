type UnmatchedSuggestionSource = {
  fieldName: string;
  recognizedNames?: string[];
  suggestedNames?: string[];
  unit?: string;
  suggestedUnits?: string[];
};

export type SuggestedTemplate = {
  recognizedNames: string[];
  unit: { standardUnit: string; acceptedUnits: string[] } | null;
};

function uniqueIgnoringCase(items: string[]) {
  const seen = new Set<string>();
  return items.filter((item) => {
    const key = item.trim().toLowerCase();
    if (!key || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

export function templateFromUnmatched(
  source: UnmatchedSuggestionSource,
): SuggestedTemplate {
  const seen = source.recognizedNames?.length
    ? source.recognizedNames
    : [source.fieldName];
  const standardUnit = source.unit ?? "";

  // Suggested accepted units are shown as a placeholder, not filled in, so only
  // units the reviewer types end up in the master.
  return {
    recognizedNames: uniqueIgnoringCase([
      ...seen,
      ...(source.suggestedNames ?? []),
    ]),
    unit: standardUnit ? { standardUnit, acceptedUnits: [] } : null,
  };
}

export function acceptedUnitsPlaceholder(suggestedUnits?: string[]) {
  const suggestions = uniqueIgnoringCase(suggestedUnits ?? []);
  return suggestions.length
    ? `Suggested: ${suggestions.join(", ")}`
    : "Other spellings, e.g. ug/dl, mcg/dL";
}

export function hasSuggestions(source: {
  suggestedNames?: string[];
  suggestedUnits?: string[];
}) {
  return Boolean(
    source.suggestedNames?.length || source.suggestedUnits?.length,
  );
}
