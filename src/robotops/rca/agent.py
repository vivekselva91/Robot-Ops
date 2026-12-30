"""Automated root cause analysis for robot incidents."""

from __future__ import annotations

import json
import statistics
from typing import Any

from ..llm import ClaudeClient
from ..schemas import AgentReport, Finding
from .sim import build_incident

SYSTEM = """You are a robotics reliability engineer writing a root cause analysis.
You receive a frozen incident bundle: logs from application, middleware and kernel
layers, system metrics, and robot state snapshots from the seconds before a failure.

Work backwards from the trigger. Separate the proximate cause (what asserted the
fault) from the root cause (what made it inevitable). A watchdog firing is a symptom.
Name the layer the root cause lives in: hardware, kernel/scheduling, middleware, or
application logic. Say explicitly if the evidence does not support a confident root cause.

Return JSON:
{"title": str, "timeline": [{"t": number, "event": str}],
 "proximate_cause": str, "root_cause": str, "layer": str, "confidence": float,
 "contributing_factors": [str], "corrective_actions": [str],
 "evidence_gaps": [str]}"""


def preprocess(bundle: dict[str, Any]) -> dict[str, Any]:
    """Cheap deterministic reductions, so the model gets signal instead of noise."""
    metrics = bundle.get("metrics", [])
    peaks: dict[str, float] = {}
    for row in metrics:
        for key, value in row.items():
            if key == "t" or not isinstance(value, (int, float)):
                continue
            peaks[key] = max(peaks.get(key, float("-inf")), float(value))
    errors = [log for log in bundle["logs"] if log["lvl"] in ("ERROR", "FATAL")]
    first_error = min((log["t"] for log in errors), default=None)
    return {
        "peaks": {k: round(v, 1) for k, v in peaks.items()},
        "error_count": len(errors),
        "first_error_t": first_error,
        "seconds_from_first_error_to_trigger": (
            round(bundle["triggered_at"] - first_error, 2) if first_error is not None else None
        ),
        "sources_reporting_errors": sorted({log["src"] for log in errors}),
    }


def metric_shifts(metrics: list[dict[str, Any]], min_sigma: float = 6.0) -> list[dict[str, Any]]:
    """Metrics that left their own normal range, earliest first.

    Normal is the first half of the window. A shift needs three readings in a row beyond
    `min_sigma`, so single spikes do not count.
    """
    half = metrics[: len(metrics) // 2]
    shifts = []
    for key in sorted({k for row in metrics for k in row if k != "t"}):
        normal = [r[key] for r in half if isinstance(r.get(key), (int, float))]
        if len(normal) < 5:
            continue
        mean = statistics.fmean(normal)
        spread = max(statistics.pstdev(normal), abs(mean) * 0.01, 1e-9)
        rows = [r for r in metrics if isinstance(r.get(key), (int, float))]
        for trio in zip(rows, rows[1:], rows[2:]):
            if all(abs(r[key] - mean) > min_sigma * spread for r in trio):
                last = rows[-1][key]
                shifts.append(
                    {"metric": key, "t": trio[0]["t"], "normal": round(mean, 1), "last": last}
                )
                break
    return sorted(shifts, key=lambda s: s["t"])


def analyze(
    bundle: dict[str, Any] | None = None,
    *,
    client: ClaudeClient | None = None,
) -> AgentReport:
    bundle = build_incident() if bundle is None else bundle
    client = client or ClaudeClient()
    derived = preprocess(bundle)
    derived["metric_shifts"] = metric_shifts(bundle["metrics"])

    tail_logs = bundle["logs"][-40:]
    metric_tail = bundle["metrics"][-40:]
    verdict = client.ask_json(
        SYSTEM,
        f"Trigger: {bundle['trigger']} at t={bundle['triggered_at']}\n"
        f"Window: last {bundle['window_s']} s\n\n"
        f"Derived signals:\n{json.dumps(derived, indent=2)}\n\n"
        f"Logs (tail):\n{json.dumps(tail_logs, indent=2)}\n\n"
        f"Metrics (tail):\n{json.dumps(metric_tail, indent=2)}\n\n"
        f"State snapshots:\n{json.dumps(bundle['snapshots'][-6:], indent=2)}",
    )

    errors = [log for log in bundle["logs"] if log["lvl"] in ("ERROR", "FATAL")]
    findings = client.failure_finding()
    if errors:
        first = min(errors, key=lambda log: log["t"])
        findings.append(
            Finding(
                severity="critical",
                title=f"First error came from {first['src']}",
                detail=f"t={first['t']}: {first['msg']}",
                source="rule",
                evidence=derived,
            )
        )
    for shift in derived["metric_shifts"]:
        findings.append(
            Finding(
                severity="warning",
                title=f"{shift['metric']} left its normal range",
                detail=(
                    f"From t={shift['t']}: normally {shift['normal']}, last {shift['last']}. "
                    "Earlier is not proof of cause."
                ),
                source="rule",
                evidence=shift,
            )
        )
    if verdict is None:
        verdict = {"corrective_actions": []}
    else:
        for title, key in (
            ("Proximate cause", "proximate_cause"),
            (f"Root cause ({verdict.get('layer') or 'unknown'} layer)", "root_cause"),
        ):
            if verdict.get(key):
                findings.append(
                    Finding(
                        severity="critical",
                        title=title,
                        detail=verdict[key],
                        source="claude",
                        evidence={"confidence": verdict.get("confidence")},
                    )
                )
    for factor in verdict.get("contributing_factors") or []:
        findings.append(Finding("warning", "Contributing factor", factor, "claude"))
    for gap in verdict.get("evidence_gaps") or []:
        findings.append(Finding("info", "Evidence gap", gap, "claude"))

    return AgentReport(
        agent="Automated root cause analysis",
        summary=verdict.get("title") or f"{bundle['trigger']}: evidence collected, cause not determined.",
        findings=findings,
        metrics={
            "trigger": bundle["trigger"],
            "logs_captured": bundle["counts"]["logs"],
            "errors_captured": bundle["counts"]["errors"],
            "lead_time_s": derived["seconds_from_first_error_to_trigger"],
            "confidence": verdict.get("confidence"),
        },
        recommendations=list(verdict.get("corrective_actions") or []),
    )
