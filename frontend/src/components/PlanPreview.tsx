import type { PlanPreview } from "../api";

/** "Total + grouping by category · Medium risk": the operations and the risk class (RC-20). */
export function previewSummary(preview: PlanPreview): string {
  const ops = preview.operations.join(" + ");
  return `${ops.charAt(0).toUpperCase()}${ops.slice(1)} · ${preview.risk_label} risk`;
}

/**
 * Screen 5's preview (TMP-26, Issue #36): shown once the plan is checked, before the read-only
 * query runs. Nothing waits for the user. It describes the work and its checks only.
 */
export default function PlanPreviewBlock({ preview }: { preview: PlanPreview }) {
  const extra = preview.extra_checks.length
    ? preview.extra_checks.join("; ")
    : `none beyond the checks every query gets`;
  return (
    <div className="plan-preview" role="status" aria-label="Plan checked, preview before running">
      <b className="plan-preview-title">Plan checked · preview before running</b>
      <span>{previewSummary(preview)}.</span>
      <span className="small">{preview.reason}</span>
      <span className="small">Extra checks for {preview.risk_label} risk: {extra}.</span>
      <span className="muted small">The preview describes the work and its checks; it does not promise accuracy or timing.</span>
    </div>
  );
}
