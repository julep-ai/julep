# tests/cli/test_run_cmd.py
import json
import shutil
from pathlib import Path

from julep.cli.main import main


def test_trace_ticket_walkthrough_reopens_the_cached_trace(tmp_path, capsys, monkeypatch):
    example = Path(__file__).resolve().parents[2] / "examples" / "cli_trace_ticket.py"
    shutil.copyfile(example, tmp_path / example.name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LANGFUSE_HOST", raising=False)

    assert main(["run", "trace_ticket", "--input", '"TICKET-42"', "--run-id", "ticket-demo"]) == 0
    run = capsys.readouterr()
    assert not run.err
    tree, output = run.out.strip().split("\n\noutput: ", 1)
    assert "call#" in tree
    assert json.loads(output) == {"output": "TICKET-42"}
    assert (tmp_path / ".julep" / "runs" / "ticket-demo.json").is_file()

    assert main(["trace", "ticket-demo"]) == 0
    replay = capsys.readouterr()
    assert not replay.err
    assert replay.out.strip() == tree


def test_run_prints_tree_and_caches(sample_module, capsys, monkeypatch):
    monkeypatch.chdir(sample_module)
    code = main(["run", "triage", "--input", json.dumps("TICKET-9"), "--run-id", "r-cmd-1"])
    out = capsys.readouterr().out
    assert code == 0
    assert "triage" in out or "[ok]" in out
    assert (sample_module / ".julep" / "runs" / "r-cmd-1.json").is_file()


def test_run_invalid_input_json_returns_2(sample_module, capsys, monkeypatch):
    monkeypatch.chdir(sample_module)
    code = main(["run", "triage", "--input", "not json", "--run-id", "r-bad"])
    err = capsys.readouterr().err
    assert code == 2
    assert "invalid --input JSON" in err
