const DEFAULT_DEFECT_LABEL = "(дефект)";

export type TitleRules = Record<string, unknown> | null | undefined;

export function defectMarkerLabel(rules: TitleRules): string {
  const configured = typeof rules?.defect_suffix === "string" ? rules.defect_suffix.trim() : "";
  return configured || DEFAULT_DEFECT_LABEL;
}

export function defectMarkerPosition(rules: TitleRules): "prefix" | "suffix" {
  return rules?.defect_position === "prefix" ? "prefix" : "suffix";
}

export function hasDefectMarker(rawTitle: string, rules: TitleRules): boolean {
  const trimmed = rawTitle.trim();
  const label = defectMarkerLabel(rules);
  const markers = label === DEFAULT_DEFECT_LABEL ? [label] : [label, DEFAULT_DEFECT_LABEL];
  return markers.some((marker) => trimmed.startsWith(`${marker} `) || trimmed.endsWith(` ${marker}`));
}

export function applyDefectMarker(rawTitle: string, hasDefect: boolean, rules: TitleRules): string {
  const label = defectMarkerLabel(rules);
  const isPrefix = defectMarkerPosition(rules) === "prefix";
  const markers = label === DEFAULT_DEFECT_LABEL ? [label] : [label, DEFAULT_DEFECT_LABEL];

  let title = rawTitle.trim();
  let changed = true;
  while (changed && title) {
    changed = false;
    for (const marker of markers) {
      if (title.endsWith(` ${marker}`)) {
        title = title.slice(0, -(marker.length + 1)).trimEnd();
        changed = true;
      }
      if (title.startsWith(`${marker} `)) {
        title = title.slice(marker.length + 1).trimStart();
        changed = true;
      }
    }
  }
  if (!title || !hasDefect) return title;
  return isPrefix ? `${label} ${title}` : `${title} ${label}`;
}

