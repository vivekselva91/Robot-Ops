import json
import re
from pathlib import Path
from types import SimpleNamespace as Msg

import pytest

from robotops.cli import AGENTS, main
from robotops.config import Config
from robotops.diagnostics.alerts import send_alert
from robotops.ros2.bridge import convert_diagnostic_array
from robotops.schemas import AgentReport


@pytest.mark.parametrize("agent", AGENTS)
def test_json_output_is_only_json(agent, tmp_path, capsys):
    code = main([agent, "--offline", "--json", "--alert", "--markdown", str(tmp_path / "r.md")])
    assert code == 2  # every bundled demo contains a critical fault
    assert json.loads(capsys.readouterr().out)["agent"]
    assert (tmp_path / "r.md").read_text().startswith("# ")


def test_every_documented_input_line_works(tmp_path, capsys):
    text = Path(__file__).parent.parent.joinpath("docs/input-formats.md").read_text()
    examples = re.findall(r"^\| `(\w+)` \| `(\{.*\})` \|$", text, re.M)
    assert len(examples) == 4
    for agent, line in examples:
        row, rows = json.loads(line), []
        for i in range(3):
            rows.append({k: v + i if k in ("t", "stamp") else v for k, v in row.items()})
        path = tmp_path / f"{agent}.jsonl"
        path.write_text("\n".join(map(json.dumps, rows)))
        assert main([agent, "--offline", "--input", str(path)]) in (0, 2)


@pytest.mark.parametrize("line,problem", [
    ("{oops", ":1: not valid JSON"), ("[1]", ":1: expected"), ("", "no records"),
    ('{"stamp": 1}', ":1: missing level, name"),
    ('{"stamp": NaN, "name": "a", "level": 0}', ":1: NaN"),
    ('{"stamp": 1, "name": "a", "level": 0, "x": 1}', ":1: unknown x"),
])
def test_bad_input_is_explained(line, problem, tmp_path, capsys):
    path = tmp_path / "in.jsonl"
    path.write_text(line)
    assert main(["diagnostics", "--offline", "--input", str(path)]) == 1
    assert problem in capsys.readouterr().err


def test_incomplete_incident_bundle_is_explained(tmp_path, capsys):
    path = tmp_path / "in.json"
    path.write_text('{"trigger": "x"}')
    assert main(["rca", "--offline", "--input", str(path)]) == 1
    assert "missing triggered_at" in capsys.readouterr().err


def test_alert_reports_each_target(monkeypatch):
    import urllib.error

    sent = []

    def urlopen(request, timeout):
        sent.append(json.loads(request.data))
        raise urllib.error.URLError("refused")

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    config = Config(None, "m", 1, "https://slack.invalid", "https://discord.invalid")
    result = send_alert(AgentReport("agent", "all good"), config)
    assert result == "slack:failed (refused), discord:failed (refused)"
    assert "all good" in sent[0]["text"] and "all good" in sent[1]["content"]


def test_ros_message_conversion():
    status = Msg(name="cam", level=b"\x02", message="bad",
                 values=[Msg(key="cpu_pct", value="91.5"), Msg(key="mem_mb", value="n/a")])
    header = Msg(stamp=Msg(sec=5, nanosec=500_000_000))
    [record] = convert_diagnostic_array(Msg(header=header, status=[status]))
    assert (record.stamp, record.level, record.values) == (5.5, 2, {"cpu_pct": 91.5})
