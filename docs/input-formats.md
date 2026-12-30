# Input formats

`robotops <agent> --input FILE` reads one JSON object per line. Times are in seconds. Missing or
unknown fields are errors that name the line.

| Agent | Example line |
|---|---|
| `fusion` | `{"t": 0.0, "odom_velocity": 0.8, "imu_velocity": 0.79, "lidar_position": 0.0}` |
| `diagnostics` | `{"stamp": 0.0, "name": "lidar_driver", "level": 0, "message": "ok", "values": {"cpu_pct": 18}}` |
| `latency` | `{"trace_id": "a", "t_start": 0.0, "stages": {"uplink": 22.0, "cloud_inference": 35.0}}` |
| `maintenance` | `{"t": 0, "joint": "elbow", "current_a": 1.4, "temperature_c": 42, "voltage_v": 48, "commanded_velocity": 0.6, "actual_velocity": 0.6}` |

- `fusion` expects evenly spaced samples.
- `level` uses the ROS values: 0 OK, 1 WARN, 2 ERROR, 3 STALE.
- `latency` stages are in milliseconds and use the names in `latency/trace.py`.
- `maintenance` assumes 0.5 samples per second per joint when it estimates remaining hours.
- `rca` takes one JSON file with the bundle that `IncidentBuffer.freeze()` returns.
