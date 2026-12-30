"""Sensor-fusion sanity-check agent.

Deterministic code owns detection: it runs the EKF, tracks per-sensor residuals
and NIS, and flags windows where sensors disagree. Claude owns interpretation:
given the residual summary it names the physical cause and proposes measurement
noise adjustments. That split matters because a language model should never sit
in the hard real-time path of a state estimator.
"""

from __future__ import annotations

import json
import statistics
from typing import Any

from ..llm import ClaudeClient
from ..schemas import AgentReport, Finding, headline
from .ekf import EKF
from .sim import SensorSample, generate_run

SYSTEM = """You are a robotics state-estimation engineer reviewing a sensor fusion run.
You are given residual statistics from an EKF fusing wheel odometry, IMU and LiDAR.
Large odometry residuals with small IMU and LiDAR residuals imply wheel slip.
Large IMU residuals alone imply bias or saturation. Large LiDAR residuals alone
imply a localization or scan-matching failure.

Return JSON with this shape:
{"diagnosis": str, "likely_cause": str, "confidence": float,
 "weight_adjustments": [{"sensor": str, "current_r": float, "suggested_r": float, "reason": str}],
 "actions": [str]}
Suggested R values must stay within 0.1x to 100x of the current value."""

DEFAULT_R = {"odom": 0.02, "imu": 0.05, "lidar": 0.04}


def _windowed_velocity(samples: list[SensorSample], dt: float, window: int = 10) -> list[float]:
    """Differentiate LiDAR position over a window, not sample to sample.

    With 2 cm position noise at 20 Hz, a single-step difference carries roughly
    0.57 m/s of noise, which swamps the signal it is meant to check. Differencing
    across `window` samples divides that noise by the window length.
    """
    velocities: list[float] = []
    for i, _ in enumerate(samples):
        start = max(0, i - window)
        span = (i - start) * dt
        if span <= 0:
            velocities.append(0.0)
            continue
        velocities.append((samples[i].lidar_position - samples[start].lidar_position) / span)
    return velocities


def _cross_checks(samples: list[SensorSample], dt: float, threshold: float = 0.25) -> dict[str, Any]:
    """Compare sensors against each other, not against the fused state.

    A confident but wrong sensor drags the filter toward itself, which shrinks its
    own residual and inflates everyone else's. Pairwise agreement is what actually
    identifies the liar: the sensor that disagrees with both others is the outlier.
    """
    lidar_velocity = _windowed_velocity(samples, dt)

    pairs = {"odom_vs_imu": [], "odom_vs_lidar": [], "imu_vs_lidar": []}
    for sample, lidar_v in zip(samples, lidar_velocity):
        pairs["odom_vs_imu"].append(abs(sample.odom_velocity - sample.imu_velocity))
        pairs["odom_vs_lidar"].append(abs(sample.odom_velocity - lidar_v))
        pairs["imu_vs_lidar"].append(abs(sample.imu_velocity - lidar_v))

    # A sensor is the outlier while it disagrees with both others. Looking for sustained
    # windows, not a percentile of the whole run, keeps short faults in long runs visible.
    times = [sample.t for sample in samples]
    windows = {
        sensor: _sustained(
            times, [a > threshold and b > threshold for a, b in zip(pairs[x], pairs[y])], 10
        )
        for sensor, (x, y) in {
            "odom": ("odom_vs_imu", "odom_vs_lidar"),
            "imu": ("odom_vs_imu", "imu_vs_lidar"),
            "lidar": ("odom_vs_lidar", "imu_vs_lidar"),
        }.items()
    }
    length = {sensor: sum(end - start for start, end in spans) for sensor, spans in windows.items()}
    outlier = max(length, key=length.get)
    p90 = {name: round(_percentile(values, 90), 4) for name, values in pairs.items()}
    return {
        "pairwise_mean_abs_diff": {k: round(statistics.fmean(v), 4) for k, v in pairs.items()},
        "pairwise_p90_abs_diff": p90,
        "outlier_sensor": outlier if windows[outlier] else None,
        "disagreement_score": round(max(p90.values()), 4),
        "divergent_windows": windows[outlier],
    }


def _sustained(times: list[float], flags: list[bool], minimum: int) -> list[tuple[float, float]]:
    """(start, end) of every run of at least `minimum` consecutive true flags."""
    spans, start = [], None
    for i, flag in enumerate([*flags, False]):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            if i - start >= minimum:
                spans.append((round(times[start], 2), round(times[min(i, len(times) - 1)], 2)))
            start = None
    return spans


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * (len(ordered) - 1))))
    return ordered[index]


def _innovation(
    state: list[float], cov: list[list[float]], measurement: float, index: int, noise: float
) -> dict[str, float]:
    """Residual and normalized innovation squared against a frozen prediction."""
    residual = measurement - state[index]
    innovation_cov = cov[index][index] + noise
    return {
        "residual": residual,
        "innovation_cov": innovation_cov,
        "nis": residual * residual / innovation_cov,
    }


def run_fusion(samples: list[SensorSample], noise: dict[str, float] | None = None) -> dict[str, Any]:
    """Fuse a run and return per-sensor residual statistics."""
    noise = noise or dict(DEFAULT_R)
    ekf = EKF(dt=samples[1].t - samples[0].t if len(samples) > 1 else 0.05)
    residuals: dict[str, list[float]] = {"odom": [], "imu": [], "lidar": []}
    nis: dict[str, list[float]] = {"odom": [], "imu": [], "lidar": []}
    timeline: list[dict[str, Any]] = []

    for sample in samples:
        ekf.predict()
        # Innovations are measured against the *prediction*, before any sensor has
        # pulled the state. Updating first would let whichever sensor ran earliest
        # make every later sensor look like the outlier.
        predicted = list(ekf.state)
        predicted_cov = [row[:] for row in ekf.cov]
        stats = {
            "odom": _innovation(predicted, predicted_cov, sample.odom_velocity, 1, noise["odom"]),
            "imu": _innovation(predicted, predicted_cov, sample.imu_velocity, 1, noise["imu"]),
            "lidar": _innovation(predicted, predicted_cov, sample.lidar_position, 0, noise["lidar"]),
        }
        ekf.update(sample.odom_velocity, 1, noise["odom"])
        ekf.update(sample.imu_velocity, 1, noise["imu"])
        ekf.update(sample.lidar_position, 0, noise["lidar"])
        for sensor, value in stats.items():
            residuals[sensor].append(value["residual"])
            nis[sensor].append(value["nis"])
        timeline.append(
            {
                "t": round(sample.t, 2),
                "fused_v": round(ekf.state[1], 3),
                "odom_resid": round(stats["odom"]["residual"], 3),
                "imu_resid": round(stats["imu"]["residual"], 3),
                "lidar_resid": round(stats["lidar"]["residual"], 3),
            }
        )

    cross = _cross_checks(samples, dt=ekf.dt)

    summary = {
        sensor: {
            "mean_abs_residual": round(statistics.fmean(abs(r) for r in values), 4),
            "max_abs_residual": round(max(abs(r) for r in values), 4),
            "mean_nis": round(statistics.fmean(nis[sensor]), 3),
            "pct_outside_3_sigma": round(
                100 * sum(1 for v in nis[sensor] if v > 9.0) / len(nis[sensor]), 1
            ),
        }
        for sensor, values in residuals.items()
    }
    return {"per_sensor": summary, "cross_checks": cross, "timeline": timeline, "noise": noise}


def detect_disagreement(stats: dict[str, Any], nis_threshold: float = 3.0) -> list[Finding]:
    """Deterministic detection. Claude never gates a state estimate; this does."""
    findings: list[Finding] = []
    cross = stats["cross_checks"]
    outlier = cross["outlier_sensor"]
    if outlier:
        windows = cross["divergent_windows"]
        findings.append(
            Finding(
                severity="critical",
                title=f"{outlier} disagrees with the other two sensors",
                detail=(
                    f"Sustained divergence from both others over {len(windows)} window(s): "
                    f"{windows}. Pairwise p90 differences: {cross['pairwise_p90_abs_diff']}."
                ),
                source="rule",
                evidence=cross,
            )
        )
    for sensor, values in stats["per_sensor"].items():
        if values["mean_nis"] > nis_threshold:
            findings.append(
                Finding(
                    severity="warning",
                    title=f"{sensor} innovations exceed the chi-square gate",
                    detail=(
                        f"Mean NIS {values['mean_nis']} against a {nis_threshold} gate; "
                        f"{values['pct_outside_3_sigma']}% of updates fell outside 3 sigma. "
                        "A sensor the filter over-trusts can still show a small NIS, so read "
                        "this alongside the cross-sensor check."
                    ),
                    source="rule",
                    evidence={sensor: values},
                )
            )
    return findings


def analyze(
    samples: list[SensorSample] | None = None,
    *,
    client: ClaudeClient | None = None,
) -> AgentReport:
    samples = generate_run() if samples is None else samples
    if len(samples) < 2:
        raise ValueError("fusion needs at least 2 samples")
    client = client or ClaudeClient()
    stats = run_fusion(samples)
    findings = detect_disagreement(stats)

    worst_window = sorted(stats["timeline"], key=lambda row: -abs(row["odom_resid"]))[:12]
    prompt = (
        "Cross-sensor agreement:\n"
        f"{json.dumps(stats['cross_checks'], indent=2)}\n\n"
        "Per-sensor residual statistics for the run:\n"
        f"{json.dumps(stats['per_sensor'], indent=2)}\n\n"
        f"Current measurement noise (R): {json.dumps(stats['noise'])}\n\n"
        "Worst 12 timesteps by odometry residual:\n"
        f"{json.dumps(worst_window, indent=2)}"
    )
    verdict = client.ask_json(SYSTEM, prompt)
    rule_summary = headline(findings, "All three sensors agree.")
    findings += client.failure_finding()
    outlier = stats["cross_checks"]["outlier_sensor"]
    if verdict is None:
        cause = {
            "odom": "Check for wheel slip or an encoder fault.",
            "imu": "Check for IMU bias or saturation.",
            "lidar": "Check scan matching and localization.",
        }
        verdict = {"actions": [cause[outlier]] if outlier else []}
    elif verdict.get("diagnosis"):
        findings.append(
            Finding(
                severity="warning" if outlier else "info",
                title=verdict.get("likely_cause") or "Model diagnosis",
                detail=verdict["diagnosis"],
                source="claude",
                evidence={"confidence": verdict.get("confidence")},
            )
        )

    recommendations = list(verdict.get("actions") or [])
    for adjustment in verdict.get("weight_adjustments") or []:
        recommendations.append(
            f"Set R[{adjustment['sensor']}] {adjustment.get('current_r')} -> "
            f"{adjustment.get('suggested_r')}: {adjustment.get('reason', '')}".strip()
        )

    return AgentReport(
        agent="Sensor fusion anomaly agent",
        summary=verdict.get("diagnosis") or rule_summary,
        findings=findings,
        metrics={
            **{f"{k}_mean_nis": v["mean_nis"] for k, v in stats["per_sensor"].items()},
            "outlier_sensor": stats["cross_checks"]["outlier_sensor"],
            "disagreement_score": stats["cross_checks"]["disagreement_score"],
        },
        recommendations=recommendations,
    )
