"""Load recorded data for the command line. Formats: docs/input-formats.md."""

from __future__ import annotations

import json
import math
from dataclasses import MISSING, fields
from pathlib import Path
from typing import Any

from .diagnostics.model import DiagnosticStatus
from .fusion.sim import SensorSample
from .latency.trace import Trace
from .maintenance.features import MotorSample

RECORDS = {
    "fusion": SensorSample,
    "diagnostics": DiagnosticStatus,
    "latency": Trace,
    "maintenance": MotorSample,
}
BUNDLE_KEYS = ("trigger", "triggered_at", "window_s", "logs", "metrics", "snapshots", "counts")


def load_input(agent: str, path: str) -> Any:
    """JSON Lines, one record per line; for `rca`, one JSON incident bundle."""
    text = Path(path).read_text(encoding="utf-8")
    if agent == "rca":
        bundle = json.loads(text)
        missing = [k for k in BUNDLE_KEYS if not isinstance(bundle, dict) or k not in bundle]
        if missing:
            raise ValueError(f"{path}: incident bundle is missing {', '.join(missing)}")
        return bundle

    kind = RECORDS[agent]
    known = {f.name for f in fields(kind)}
    required = {
        f.name for f in fields(kind) if f.default is MISSING and f.default_factory is MISSING
    }
    records = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{number}: not valid JSON ({exc.msg})") from exc
        if not isinstance(row, dict):
            raise ValueError(f"{path}:{number}: expected a JSON object")
        if required - row.keys():
            raise ValueError(f"{path}:{number}: missing {', '.join(sorted(required - row.keys()))}")
        if row.keys() - known:
            raise ValueError(f"{path}:{number}: unknown {', '.join(sorted(row.keys() - known))}")
        if any(isinstance(v, float) and not math.isfinite(v) for v in row.values()):
            raise ValueError(f"{path}:{number}: NaN and infinity are not accepted")
        records.append(kind(**row))
    if not records:
        raise ValueError(f"{path}: no records")
    return records
