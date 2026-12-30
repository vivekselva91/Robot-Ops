"""Live ROS 2 diagnostic and uptime agent."""

from __future__ import annotations

import json

from ..llm import ClaudeClient
from ..schemas import AgentReport, Finding, headline
from .model import DiagnosticStatus, aggregate, stale_nodes
from .sim import generate_stream

SYSTEM = """You are an SRE for a robot fleet reading ROS 2 diagnostics.
You get per-node uptime, failure counts, MTBF and resource usage.
Correlate failures across nodes: a node that goes stale at the same time another
node's CPU saturates is usually a victim, not the cause.

Return JSON:
{"headline": str, "fleet_state": "healthy"|"degraded"|"critical",
 "correlations": [{"observation": str, "implication": str}],
 "watch_list": [str], "actions": [str]}"""

SEVERITY = ["info", "warning", "critical"]
CRITICAL_NODES = {"camera_driver", "lidar_driver", "motor_bridge"}


def analyze(
    statuses: list[DiagnosticStatus] | None = None,
    *,
    client: ClaudeClient | None = None,
    uptime_target: float = 99.0,
) -> AgentReport:
    statuses = generate_stream() if statuses is None else statuses
    if not statuses:
        raise ValueError("no diagnostic messages to analyze")
    client = client or ClaudeClient()
    health = aggregate(statuses)
    now = max(status.stamp for status in statuses)
    stale = stale_nodes(statuses, now=now)

    findings: list[Finding] = []
    for name, node in sorted(health.items()):
        if node.uptime_pct < uptime_target:
            findings.append(
                Finding(
                    severity="critical" if name in CRITICAL_NODES else "warning",
                    title=f"{name} below uptime target",
                    detail=(
                        f"Uptime {node.uptime_pct}% against a {uptime_target}% target with "
                        f"{len(node.failures)} failure episode(s)"
                        + (f"; MTBF {node.mtbf_seconds}s." if node.mtbf_seconds else ".")
                    ),
                    source="rule",
                    evidence=node.to_dict(),
                )
            )
        if node.cpu and max(node.cpu) > 85:
            findings.append(
                Finding(
                    severity="warning",
                    title=f"{name} CPU saturation",
                    detail=f"Peak CPU {round(max(node.cpu), 1)}% during the window.",
                    source="rule",
                    evidence={"peak_cpu_pct": round(max(node.cpu), 1)},
                )
            )
    for name in stale:
        findings.append(
            Finding(
                severity="critical",
                title=f"{name} heartbeat stale",
                detail="No diagnostic message within the heartbeat timeout.",
                source="rule",
            )
        )

    table = [node.to_dict() for node in health.values()]
    verdict = client.ask_json(
        SYSTEM,
        "Per-node health over the window:\n"
        f"{json.dumps(table, indent=2)}\n\n"
        f"Currently stale nodes: {stale or 'none'}",
    )
    rule_summary = headline(findings, f"All {len(health)} nodes meet the uptime target.")
    findings += client.failure_finding()
    if verdict is None:
        worst_level = max((f.severity for f in findings), key=SEVERITY.index, default="info")
        verdict = {
            "fleet_state": {"info": "healthy", "warning": "degraded"}.get(worst_level, "critical")
        }

    for correlation in verdict.get("correlations") or []:
        findings.append(
            Finding(
                severity="warning",
                title=correlation.get("observation", "Correlation"),
                detail=correlation.get("implication", ""),
                source="claude",
            )
        )

    worst = min((n.uptime_pct for n in health.values()), default=100.0)
    return AgentReport(
        agent="ROS 2 diagnostics and uptime agent",
        summary=verdict.get("headline") or rule_summary,
        findings=findings,
        metrics={
            "nodes_tracked": len(health),
            "fleet_state": verdict.get("fleet_state", "unknown"),
            "worst_node_uptime_pct": worst,
            "stale_nodes": len(stale),
        },
        recommendations=list(verdict.get("actions") or []),
    )
