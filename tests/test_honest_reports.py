"""Reports must describe the data they were given, whether or not a model is available."""

import pytest

from robotops.config import Config
from robotops.diagnostics import agent as diagnostics
from robotops.diagnostics.model import DiagnosticStatus, aggregate
from robotops.fusion import agent as fusion
from robotops.fusion.sim import generate_run
from robotops.latency import agent as latency
from robotops.latency.trace import STAGES, Trace
from robotops.llm import ClaudeClient
from robotops.maintenance import agent as maintenance
from robotops.maintenance.features import MotorSample, joint_features
from robotops.maintenance.sim import generate_telemetry
from robotops.rca import agent as rca
from robotops.rca.buffer import IncidentBuffer, LogRecord

AGENTS = [fusion, diagnostics, latency, rca, maintenance]
OFFLINE = ClaudeClient(offline=True)


def client_that(reply):
    """A client whose API returns `reply`, or raises it."""

    class Messages:
        def create(self, **kwargs):
            if isinstance(reply, Exception):
                raise reply
            block = type("Block", (), {"type": "text", "text": reply})
            return type("Response", (), {"content": [block]})

    client = ClaudeClient(Config(None, "test", 100, None, None), offline=True)
    client.offline = False
    client._client = type("Api", (), {"messages": Messages()})
    return client


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("robotops.llm.time.sleep", lambda seconds: None)


@pytest.mark.parametrize("agent", AGENTS)
def test_offline_never_speaks_for_claude(agent):
    assert all(f.source == "rule" for f in agent.analyze(client=OFFLINE).findings)


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("reply", [ConnectionError("api down"), "not json"])
def test_rule_findings_survive_a_failed_call(agent, reply):
    expected = [f.title for f in agent.analyze(client=OFFLINE).findings]
    titles = [f.title for f in agent.analyze(client=client_that(reply)).findings]
    assert "Model explanation unavailable" in titles
    assert set(expected) <= set(titles)


@pytest.mark.parametrize("agent", AGENTS)
def test_an_empty_model_answer_is_tolerated(agent):
    report = agent.analyze(client=client_that("{}"))
    assert report.summary
    assert all(f.source == "rule" for f in report.findings)


def test_a_model_answer_is_labeled_as_such():
    report = rca.analyze(client=client_that('{"title": "T", "root_cause": "R", "layer": "L"}'))
    assert report.summary == "T"
    assert [f.detail for f in report.findings if f.source == "claude"] == ["R"]


def test_healthy_robots_get_a_clean_report():
    reports = [
        fusion.analyze(generate_run(slip_window=(999.0, 999.0)), client=OFFLINE),
        diagnostics.analyze(
            [DiagnosticStatus(float(t), "arm", 0) for t in range(60)], client=OFFLINE
        ),
        latency.analyze([Trace("a", 0.0, dict.fromkeys(STAGES, 5.0))] * 20, client=OFFLINE),
        maintenance.analyze(
            [s for s in generate_telemetry(hours=2) if "elbow" not in s.joint], client=OFFLINE
        ),
    ]
    for report in reports:
        assert report.worst_severity == "info", report
        assert not report.recommendations


@pytest.mark.parametrize("agent", [fusion, diagnostics, latency, maintenance])
def test_empty_input_is_an_error_not_the_demo(agent):
    with pytest.raises(ValueError):
        agent.analyze([], client=OFFLINE)


def test_battery_incident_is_not_reported_as_a_lidar_fault():
    buffer = IncidentBuffer()
    for t in range(30):
        buffer.add_metrics(float(t), {"battery_v": 24.0 if t < 20 else 24.0 - (t - 19)})
        if t > 25:
            buffer.add_log(LogRecord(float(t), "battery", "ERROR", "cell 3 undervoltage"))
    report = rca.analyze(buffer.freeze("E_STOP:battery", 30.0), client=OFFLINE)
    text = str(report.to_dict()).lower()
    assert "battery_v left its normal range" in text and "undervoltage" in text
    assert "lidar" not in text and "cause not determined" in text


def test_rca_orders_shifts_by_time_and_ignores_steady_metrics():
    names = [f.title for f in rca.analyze(client=OFFLINE).findings]
    cpu = names.index("cpu_core3_pct left its normal range")
    assert cpu < names.index("lidar_msg_age_ms left its normal range")
    assert not any("mem_used" in n or "core0" in n for n in names)


def test_silence_counts_as_downtime():
    steady = [DiagnosticStatus(float(t), "arm", 0) for t in range(600)]
    crashed = [DiagnosticStatus(float(t), "lidar_driver", 0) for t in range(60)]
    health = aggregate(steady + crashed)
    assert health["arm"].uptime_pct == 100.0
    assert health["lidar_driver"].uptime_pct == pytest.approx(10.0, abs=0.5)
    assert len(health["lidar_driver"].failures) == 1


@pytest.mark.parametrize("sensor", ["odom", "imu", "lidar"])
def test_the_faulty_sensor_is_named(sensor):
    run = generate_run(slip_window=(5.0, 8.0) if sensor == "odom" else (999.0, 999.0))
    for s in run:
        if 5 <= s.t < 8:
            s.imu_velocity += 0.8 if sensor == "imu" else 0.0
            s.lidar_position += 0.8 * (s.t - 5) if sensor == "lidar" else 0.0
    assert fusion.run_fusion(run)["cross_checks"]["outlier_sensor"] == sensor


def test_short_slip_in_a_long_run_is_found_without_false_alarms():
    long_run = generate_run(duration=120.0, slip_window=(50.0, 51.0))
    assert fusion.run_fusion(long_run)["cross_checks"]["outlier_sensor"] == "odom"
    for seed in range(50):
        clean = fusion.run_fusion(generate_run(slip_window=(999.0, 999.0), seed=seed))
        assert clean["cross_checks"]["outlier_sensor"] is None


def test_a_joint_holding_still_is_not_wear():
    def sample(t, velocity):
        return MotorSample(float(t), "elbow", 1.5, 40.0, 48.0, velocity, velocity)

    moving_then_holding = [sample(t, 0.6 if t < 50 else 0.0) for t in range(100)]
    assert joint_features(moving_then_holding)["efficiency_drift_pct"] == 0.0
    assert joint_features([sample(t, 0.0) for t in range(10)])["efficiency_drift_pct"] == 0.0
