from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from vyper_upgrade_receipt.cli import main
from vyper_upgrade_receipt.core import (
    ReceiptError,
    fingerprint_compiler,
    load_receipt_manifest,
    run_trace_command,
)

ROOT = Path(__file__).parents[1]
FIXTURES = ROOT / "examples" / "controlled-upgrade"


def _copy_fixture(tmp_path: Path) -> Path:
    destination = tmp_path / "controlled-upgrade"
    shutil.copytree(FIXTURES, destination)
    return destination


def _replace(path: Path, old: str, new: str) -> None:
    content = path.read_text()
    assert old in content
    path.write_text(content.replace(old, new))


def _command(fixture: Path, output_dir: Path) -> int:
    return main([str(fixture / "receipt.toml"), "--output-dir", str(output_dir)])


def test_manifest_requires_v1_and_source_containment(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    manifest = fixture / "receipt.toml"
    _replace(manifest, "schema_version = 1", "schema_version = 2")
    with pytest.raises(ReceiptError, match="schema_version"):
        load_receipt_manifest(manifest)

    _replace(manifest, "schema_version = 2", "schema_version = 1")
    (tmp_path / "outside.vy").write_text("# fixture\n")
    _replace(manifest, 'source = "Counter.vy"', 'source = "../outside.vy"')
    with pytest.raises(ReceiptError, match="source must be inside project_root"):
        load_receipt_manifest(manifest)


def test_compiler_fingerprint_records_exact_binary(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    executable = fixture / "bin" / "fake-vyper-baseline"

    fingerprint = fingerprint_compiler(str(executable))

    assert fingerprint.version == "fake-vyper 0.4.3"
    assert fingerprint.sha256 == hashlib.sha256(executable.read_bytes()).hexdigest()


def test_runner_uses_argv_only_and_exact_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fixture = _copy_fixture(tmp_path)
    manifest = load_receipt_manifest(fixture / "receipt.toml")
    side = replace(
        manifest.baseline,
        trace_command=("./tests/write_traces.py", "{trace_output}"),
    )
    output = tmp_path / "trace.json"
    captured: dict[str, object] = {}

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["command"] = command
        captured.update(kwargs)
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        Path(str(environment["VYPER_UPGRADE_RECEIPT_TRACE_OUTPUT"])).write_text('{"traces": []}')
        return subprocess.CompletedProcess(command, 0, stdout="private", stderr="private")

    monkeypatch.setattr("vyper_upgrade_receipt.core.subprocess.run", fake_run)
    run_trace_command(side, output)

    assert captured["command"] == ["./tests/write_traces.py", str(output)]
    assert captured["shell"] is False
    environment = captured["env"]
    assert isinstance(environment, dict)
    assert environment["VYPER_UPGRADE_RECEIPT_SIDE"] == "baseline"
    assert environment["VYPER_UPGRADE_RECEIPT_VYPER_COMPILER"] == side.compiler


@pytest.mark.parametrize("argument", ["prefix{trace_output}", "{unknown}"])
def test_manifest_rejects_unsupported_placeholder(tmp_path: Path, argument: str):
    fixture = _copy_fixture(tmp_path)
    _replace(
        fixture / "receipt.toml",
        'trace_command = ["./tests/write_traces.py"]',
        f'trace_command = ["./tests/write_traces.py", "{argument}"]',
    )

    with pytest.raises(ReceiptError, match="placeholder"):
        load_receipt_manifest(fixture / "receipt.toml")


def test_invalid_trace_or_runner_failure_returns_two(tmp_path: Path):
    invalid = _copy_fixture(tmp_path / "invalid")
    _replace(
        invalid / "tests" / "write_traces.py",
        'json.dumps({"traces": traces})',
        '"not trace json"',
    )
    assert _command(invalid, tmp_path / "invalid-out") == 2

    failure = _copy_fixture(tmp_path / "failure")
    _replace(
        failure / "receipt.toml",
        'trace_command = ["./tests/write_traces.py"]',
        'trace_command = ["/bin/false"]',
    )
    assert _command(failure, tmp_path / "failure-out") == 2


def test_empty_trace_is_unassessed_even_with_artifact_only_policy(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    _replace(
        fixture / "tests" / "write_traces.py",
        'json.dumps({"traces": traces})',
        'json.dumps({"traces": []})',
    )
    _replace(fixture / "policy.toml", "require_traces = true", "require_traces = false")
    output_dir = tmp_path / "out"

    assert _command(fixture, output_dir) == 3
    result = json.loads((output_dir / "receipt.generated.json").read_text())
    assert result["status"] == "UNASSESSED"
    assert "Overall status: **UNASSESSED**" in (output_dir / "receipt.generated.md").read_text()


def test_policy_failure_and_pass_receipt_render_consistently(tmp_path: Path):
    failure = _copy_fixture(tmp_path / "failure")
    _replace(
        failure / "policy.toml",
        'fail_on = ["abi", "selectors", "storage", "traces"]',
        'fail_on = ["bytecode"]',
    )
    failure_output = tmp_path / "failure-out"
    assert _command(failure, failure_output) == 1
    assert json.loads((failure_output / "receipt.generated.json").read_text())["status"] == "FAIL"
    assert "Overall status: **FAIL**" in (failure_output / "receipt.generated.md").read_text()

    fixture = _copy_fixture(tmp_path / "pass")
    output_dir = tmp_path / "pass-out"
    assert _command(fixture, output_dir) == 0
    result = json.loads((output_dir / "receipt.generated.json").read_text())
    assert result["status"] == "PASS"
    assert result["trace_case_count"] == {"baseline": 2, "candidate": 2}
    assert {item["category"] for item in result["diff_report"]["differences"]} == {"bytecode"}
    assert "Overall status: **PASS**" in (output_dir / "receipt.generated.md").read_text()
    assert (
        result["baseline"]["source"]["sha256"]
        == hashlib.sha256((fixture / "Counter.vy").read_bytes()).hexdigest()
    )
    assert (
        result["baseline"]["trace"]["sha256"]
        == hashlib.sha256((output_dir / "baseline.trace.generated.json").read_bytes()).hexdigest()
    )


def test_generated_receipts_are_ignored():
    git = shutil.which("git")
    assert git is not None
    ignored = subprocess.run(
        [git, "check-ignore", "-q", "--no-index", "reports/receipt.generated.json"],
        cwd=ROOT,
        check=False,
    )
    assert ignored.returncode == 0
