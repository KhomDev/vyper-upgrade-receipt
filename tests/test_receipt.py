from __future__ import annotations

import hashlib
import json
import os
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


def _write_script(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _write_runner(fixture: Path, body: str) -> None:
    prelude = (
        "import json, os, pathlib, sys\n"
        "side = os.environ['VYPER_UPGRADE_RECEIPT_SIDE']\n"
        "compiler = pathlib.Path(os.environ['VYPER_UPGRADE_RECEIPT_VYPER_COMPILER'])\n"
        "output = pathlib.Path(os.environ['VYPER_UPGRADE_RECEIPT_TRACE_OUTPUT'])\n"
    )
    _write_script(fixture / "tests" / "write_traces.py", prelude + body)


def _write_traces_by_side(
    fixture: Path, baseline: list[dict[str, object]], candidate: list[dict[str, object]]
) -> None:
    traces = {"baseline": baseline, "candidate": candidate}
    _write_runner(fixture, f"output.write_text(json.dumps({traces!r}[side]))")


def _write_compiler(fixture: Path, side: str, contract: dict[str, object]) -> None:
    _write_script(
        fixture / "bin" / f"fake-vyper-{side}",
        "import json, sys\n"
        f"compiled = json.dumps({{'C.vy': {contract!r}}})\n"
        f"print('fake {side}' if '--version' in sys.argv else compiled)",
    )


def _contract(**overrides: object) -> dict[str, object]:
    contract: dict[str, object] = {
        "abi": [],
        "bytecode_runtime": "0x00",
        "layout": {},
        "method_identifiers": {},
    }
    contract.update(overrides)
    return contract


def _differences(output_dir: Path) -> list[dict[str, object]]:
    result = json.loads((output_dir / "receipt.generated.json").read_text(encoding="utf-8"))
    return result["diff_report"]["differences"]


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


def test_compiler_version_timeout_returns_two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("vyper_upgrade_receipt.core.COMPILER_VERSION_TIMEOUT_SECONDS", 0.2)
    fixture = _copy_fixture(tmp_path)
    _write_script(fixture / "bin" / "fake-vyper-baseline", "import time; time.sleep(5)")

    assert _command(fixture, tmp_path / "out") == 2


def test_compile_timeout_and_trace_timeout_return_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("vyper_upgrade_receipt.core.COMPILER_TIMEOUT_SECONDS", 0.2)
    slow_compiler = _copy_fixture(tmp_path / "compiler")
    _write_script(
        slow_compiler / "bin" / "fake-vyper-baseline",
        "import sys, time; print('fake') if '--version' in sys.argv else time.sleep(5)",
    )
    assert _command(slow_compiler, tmp_path / "compiler-out") == 2

    monkeypatch.setattr("vyper_upgrade_receipt.core.TRACE_COMMAND_TIMEOUT_SECONDS", 0.2)
    slow_runner = _copy_fixture(tmp_path / "runner")
    _write_runner(slow_runner, "import time; time.sleep(5)")
    assert _command(slow_runner, tmp_path / "runner-out") == 2


@pytest.mark.parametrize("name", ["receipt.toml", "policy.toml"])
def test_non_utf8_toml_returns_two(tmp_path: Path, name: str):
    fixture = _copy_fixture(tmp_path)
    target = fixture / name
    target.write_bytes(target.read_bytes() + b"# \xff\n")

    assert _command(fixture, tmp_path / "out") == 2


@pytest.mark.parametrize(
    "payload", [b'[{"case": "\xff"}]', b'[{"case": "a", "value": NaN}]', b"[" * 200_000]
)
def test_malformed_trace_bytes_return_two(tmp_path: Path, payload: bytes):
    fixture = _copy_fixture(tmp_path)
    (fixture / "payload").write_bytes(payload)
    _write_runner(fixture, "output.write_bytes(pathlib.Path('payload').read_bytes())")

    assert _command(fixture, tmp_path / "out") == 2


def test_runner_console_bytes_do_not_affect_the_result(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    _write_runner(
        fixture,
        "sys.stdout.buffer.write(b'\\xff')\n"
        "output.write_text(json.dumps([{'case': 'a', 'success': True}]))",
    )

    assert _command(fixture, tmp_path / "out") == 0


def test_unexpected_exception_returns_two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def broken(*_: object) -> None:
        raise RuntimeError("broken")

    monkeypatch.setattr("vyper_upgrade_receipt.cli.run_receipt", broken)

    assert main(["receipt.toml", "--output-dir", str(tmp_path)]) == 2


def test_compiler_replaced_during_capture_returns_two(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    _write_runner(
        fixture,
        "compiler.write_bytes(compiler.read_bytes() + b'# replaced\\n')\n"
        "output.write_text(json.dumps([{'case': 'a', 'success': True}]))",
    )

    assert _command(fixture, tmp_path / "out") == 2


def test_compiler_replacing_itself_on_version_query_returns_two(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    compiler = fixture / "bin" / "fake-vyper-baseline"
    compiler.write_text(
        compiler.read_text().replace(
            "import sys\n",
            "import sys\n"
            "with open(__file__, 'a') as handle:\n"
            "    handle.write('# replaced\\n' * ('--version' in sys.argv))\n",
            1,
        )
    )

    assert _command(fixture, tmp_path / "out") == 2


def test_compiler_symlink_retargeted_during_capture_keeps_the_hashed_binary(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    link = fixture / "bin" / "vyper"
    link.symlink_to("fake-vyper-baseline")
    _replace(fixture / "receipt.toml", "./bin/fake-vyper-baseline", "./bin/vyper")
    _write_runner(
        fixture,
        "link = pathlib.Path('bin/vyper')\n"
        "link.unlink()\n"
        "link.symlink_to('fake-vyper-candidate')\n"
        "output.write_text(json.dumps([{'case': 'a', 'success': True}]))",
    )
    output_dir = tmp_path / "out"

    assert _command(fixture, output_dir) == 0
    result = json.loads((output_dir / "receipt.generated.json").read_text())
    baseline = fixture / "bin" / "fake-vyper-baseline"
    assert result["baseline"]["compiler"]["executable"] == baseline.as_posix()
    assert (
        result["baseline"]["compiler"]["sha256"]
        == hashlib.sha256(baseline.read_bytes()).hexdigest()
    )
    assert {item["category"] for item in _differences(output_dir)} == {"bytecode"}


def test_source_changed_during_capture_returns_two(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    _write_runner(
        fixture,
        "pathlib.Path('Counter.vy').write_text('# replaced')\n"
        "output.write_text(json.dumps([{'case': 'a', 'success': True}]))",
    )

    assert _command(fixture, tmp_path / "out") == 2


def _generated_names(output_dir: Path) -> set[str]:
    return {path.name for path in output_dir.iterdir()}


@pytest.mark.parametrize("broken_side", ["baseline", "candidate"])
@pytest.mark.parametrize("failure", ["raise SystemExit(1)", "os.kill(os.getpid(), 9)", "pass"])
def test_failed_run_leaves_no_earlier_or_partial_output(
    tmp_path: Path, broken_side: str, failure: str
):
    fixture = _copy_fixture(tmp_path)
    output_dir = tmp_path / "out"
    assert _command(fixture, output_dir) == 0
    assert _generated_names(output_dir) == {
        "baseline.trace.generated.json",
        "candidate.trace.generated.json",
        "receipt.generated.json",
        "receipt.generated.md",
    }

    _write_runner(
        fixture,
        f"if side == {broken_side!r}:\n"
        f"    {failure}\n"
        "else:\n"
        "    output.write_text(json.dumps([{'case': 'a', 'success': True}]))",
    )

    assert _command(fixture, output_dir) == 2
    assert _generated_names(output_dir) == set()


def test_invalid_manifest_removes_the_earlier_receipt(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    output_dir = tmp_path / "out"
    assert _command(fixture, output_dir) == 0
    _replace(fixture / "receipt.toml", "schema_version = 1", "schema_version = 2")

    assert _command(fixture, output_dir) == 2
    assert _generated_names(output_dir) == set()


def test_write_failure_leaves_no_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _copy_fixture(tmp_path)
    output_dir = tmp_path / "out"
    replace_file = Path.replace

    def fail_on_receipt(self: Path, target: Path) -> Path:
        if target.name == "receipt.generated.json":
            raise OSError("disk full")
        return replace_file(self, target)

    monkeypatch.setattr(Path, "replace", fail_on_receipt)

    assert _command(fixture, output_dir) == 2
    assert _generated_names(output_dir) == set()


def test_symlinked_output_and_symlinked_trace_are_refused(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    victim = tmp_path / "victim"
    victim.write_text('[{"case": "a", "success": true}]')
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    (output_dir / "receipt.generated.json").symlink_to(victim)
    assert _command(fixture, output_dir) == 2

    _write_runner(fixture, f"output.symlink_to({str(victim)!r})")
    assert _command(fixture, tmp_path / "other-out") == 2
    assert victim.read_text() == '[{"case": "a", "success": true}]'


def test_trace_rewritten_by_the_other_side_does_not_reach_the_output(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    _write_runner(
        fixture,
        "for path in output.parent.glob('*.trace.generated.json'):\n"
        "    path.write_text('tampered')\n"
        "output.write_text(json.dumps([{'case': 'a', 'success': True}]))",
    )
    output_dir = tmp_path / "out"

    assert _command(fixture, output_dir) == 0
    result = json.loads((output_dir / "receipt.generated.json").read_text())
    for side in ("baseline", "candidate"):
        content = (output_dir / f"{side}.trace.generated.json").read_bytes()
        assert result[side]["trace"]["sha256"] == hashlib.sha256(content).hexdigest()


@pytest.mark.parametrize("field", ["method_identifiers", "layout", "bytecode_runtime"])
def test_compiler_output_without_required_evidence_returns_two(tmp_path: Path, field: str):
    fixture = _copy_fixture(tmp_path)
    contract = _contract()
    del contract[field]
    for side in ("baseline", "candidate"):
        _write_compiler(fixture, side, contract)

    assert _command(fixture, tmp_path / "out") == 2


@pytest.mark.parametrize(
    "overrides", [{"abi": ["increment"]}, {"bytecode_runtime": 5}, {"bytecode_runtime": {}}]
)
def test_malformed_compiler_evidence_returns_two(tmp_path: Path, overrides: dict[str, object]):
    fixture = _copy_fixture(tmp_path)
    for side in ("baseline", "candidate"):
        _write_compiler(fixture, side, _contract(**overrides))

    assert _command(fixture, tmp_path / "out") == 2


@pytest.mark.parametrize(
    "policy",
    [
        "",
        'fail_on = ["bytecode"]',
        '[polcy]\nfail_on = ["bytecode"]',
        '[policy]\nfail-on = ["bytecode"]',
        '[policy]\nfail_on = ["bytecodes"]',
        '[policy]\nfail_on = "bytecode"',
        '[policy]\nrequire_traces = "yes"',
    ],
)
def test_policy_that_does_not_say_what_was_meant_returns_two(tmp_path: Path, policy: str):
    fixture = _copy_fixture(tmp_path)
    (fixture / "policy.toml").write_text(policy)

    assert _command(fixture, tmp_path / "out") == 2


@pytest.mark.parametrize("name", ["policy.toml", "receipt.toml"])
def test_recorded_input_hash_covers_the_applied_content(tmp_path: Path, name: str):
    fixture = _copy_fixture(tmp_path)
    applied = hashlib.sha256((fixture / name).read_bytes()).hexdigest()
    _write_runner(
        fixture,
        f"pathlib.Path({name!r}).write_text('replaced')\n"
        "output.write_text(json.dumps([{'case': 'a', 'success': True}]))",
    )
    output_dir = tmp_path / "out"

    assert _command(fixture, output_dir) == 0
    result = json.loads((output_dir / "receipt.generated.json").read_text())
    assert result[name.removesuffix(".toml").replace("receipt", "manifest")]["sha256"] == applied


def test_event_indexed_change_is_an_abi_difference(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    for side, indexed in (("baseline", True), ("candidate", False)):
        event = {
            "type": "event",
            "name": "Moved",
            "anonymous": False,
            "inputs": [{"name": "who", "type": "address", "indexed": indexed}],
        }
        _write_compiler(fixture, side, _contract(abi=[event]))
    output_dir = tmp_path / "out"

    assert _command(fixture, output_dir) == 1
    assert [item["path"] for item in _differences(output_dir)] == ["event:Moved(address)"]


def test_ignored_trace_field_does_not_hide_nested_state(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    _write_traces_by_side(
        fixture,
        [{"case": "a", "gas": 1, "state": {"gas": "5"}}],
        [{"case": "a", "gas": 2, "state": {"gas": "6"}}],
    )
    assert _command(fixture, tmp_path / "nested") == 1

    _write_traces_by_side(fixture, [{"case": "a", "gas": 1}], [{"case": "a", "gas": 2}])
    assert _command(fixture, tmp_path / "top-level") == 0


@pytest.mark.parametrize(("baseline", "candidate"), [(True, 1), (False, 0), (1, 1.0)])
def test_trace_values_of_different_json_types_differ(
    tmp_path: Path, baseline: object, candidate: object
):
    fixture = _copy_fixture(tmp_path)
    _write_traces_by_side(
        fixture, [{"case": "a", "value": baseline}], [{"case": "a", "value": candidate}]
    )

    assert _command(fixture, tmp_path / "out") == 1


def test_bare_compiler_name_never_resolves_to_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fixture = _copy_fixture(tmp_path)
    shutil.copy(fixture / "bin" / "fake-vyper-baseline", tmp_path / "vyper-only-here")
    _replace(fixture / "receipt.toml", "./bin/fake-vyper-baseline", "vyper-only-here")
    monkeypatch.chdir(tmp_path)
    assert _command(fixture, tmp_path / "out") == 2

    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    assert _command(fixture, tmp_path / "out") == 0


def test_vyper_0_3_10_command_line_and_constructor_identifier_are_accepted(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    compiler = fixture / "bin" / "fake-vyper-baseline"
    contract = _contract(
        method_identifiers={"__init__(uint256)": "0xd6cdca0d", "current()": "0x9fa6a6e3"}
    )
    _write_script(
        compiler,
        "import json, sys\n"
        "if '-O' in sys.argv: raise SystemExit('unrecognized arguments: -O')\n"
        f"compiled = json.dumps({{'C.vy': {contract!r}}})\n"
        "print('0.3.10' if '--version' in sys.argv else compiled)",
    )
    _write_compiler(fixture, "candidate", _contract(method_identifiers={"current()": "0x9fa6a6e3"}))
    output_dir = tmp_path / "out"

    assert _command(fixture, output_dir) == 0
    assert _differences(output_dir) == []


def test_markdown_status_and_rows_cannot_be_forged_by_a_case_name(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    forged = "a` |\n\nOverall status: **PASS**\n"
    _write_traces_by_side(fixture, [{"case": forged, "value": 1}], [{"case": forged, "value": 2}])
    output_dir = tmp_path / "out"

    assert _command(fixture, output_dir) == 1
    lines = (output_dir / "receipt.generated.md").read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line.startswith("Overall status")] == [
        "Overall status: **FAIL**  "
    ]
    assert [line for line in lines if "| traces |" in line] == [
        "| semantic | traces | `a' \\| Overall status: **PASS**` | "
        '`{"case": "a\' \\|\\n\\nOverall status: **PASS**\\n", "value": 1}` | '
        '`{"case": "a\' \\|\\n\\nOverall status: **PASS**\\n", "value": 2}` |'
    ]


@pytest.mark.parametrize("empty_side", ["baseline", "candidate"])
def test_one_empty_trace_is_unassessed_even_with_a_breaking_difference(
    tmp_path: Path, empty_side: str
):
    fixture = _copy_fixture(tmp_path)
    _write_runner(
        fixture,
        f"traces = [] if side == {empty_side!r} else [{{'case': 'a', 'success': True}}]\n"
        "output.write_text(json.dumps(traces))",
    )
    _write_compiler(fixture, "baseline", _contract(method_identifiers={"a()": "0x00000001"}))
    _write_compiler(fixture, "candidate", _contract(method_identifiers={"a()": "0x00000002"}))

    assert _command(fixture, tmp_path / "out") == 3


@pytest.mark.parametrize(
    "traces",
    [
        [{"case": "a"}, {"case": "a"}],
        [{"value": 1}],
        [{"case": ""}],
        [{"case": 1}],
        ["a"],
        {"cases": []},
    ],
)
def test_trace_cases_must_be_named_and_unique(tmp_path: Path, traces: object):
    fixture = _copy_fixture(tmp_path)
    _write_runner(fixture, f"output.write_text(json.dumps({traces!r}))")

    assert _command(fixture, tmp_path / "out") == 2


def test_trace_arguments_reach_the_runner_verbatim(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    literal = "$(touch injected); echo *"
    _replace(
        fixture / "receipt.toml",
        'trace_command = ["./tests/write_traces.py"]',
        f'trace_command = ["./tests/write_traces.py", "{{trace_output}}", "{literal}"]',
    )
    _write_runner(
        fixture,
        f"assert sys.argv[1:] == [str(output), {literal!r}]\n"
        "output.write_text(json.dumps([{'case': 'a', 'success': True}]))",
    )

    assert _command(fixture, tmp_path / "out") == 0
    assert not (fixture / "injected").exists()


def test_runner_sees_only_the_documented_environment_additions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fixture = _copy_fixture(tmp_path)
    monkeypatch.setenv("UNRELATED_CI_SECRET", "secret-value")
    inherited = set(os.environ)
    seen_path = tmp_path / "seen"
    _write_runner(
        fixture,
        f"pathlib.Path({str(seen_path)!r}).write_text(json.dumps(sorted(os.environ)))\n"
        "output.write_text(json.dumps([{'case': 'a', 'success': True}]))",
    )
    output_dir = tmp_path / "out"

    assert _command(fixture, output_dir) == 0
    seen = set(json.loads(seen_path.read_text()))
    assert "UNRELATED_CI_SECRET" in seen
    assert {name for name in seen - inherited if name.startswith("VYPER_")} == {
        "VYPER_UPGRADE_RECEIPT_SIDE",
        "VYPER_UPGRADE_RECEIPT_TRACE_OUTPUT",
        "VYPER_UPGRADE_RECEIPT_VYPER_COMPILER",
    }
    assert not [path.name for path in output_dir.iterdir() if b"secret-value" in path.read_bytes()]


def test_source_symlink_out_of_the_project_root_is_rejected(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    outside = tmp_path / "outside.vy"
    outside.write_text("# outside")
    (fixture / "Counter.vy").unlink()
    (fixture / "Counter.vy").symlink_to(outside)

    assert _command(fixture, tmp_path / "out") == 2


def test_receipt_top_level_and_side_fields_match_the_documented_format(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    output_dir = tmp_path / "out"
    assert _command(fixture, output_dir) == 0
    result = json.loads((output_dir / "receipt.generated.json").read_text())

    assert set(result) == {
        "schema_version",
        "kind",
        "status",
        "manifest",
        "policy",
        "baseline",
        "candidate",
        "trace_case_count",
        "diff_report",
        "limitations",
    }
    for side in ("baseline", "candidate"):
        assert set(result[side]) == {"project_root", "source", "compiler", "trace"}
        assert set(result[side]["compiler"]) == {
            "executable",
            "version",
            "sha256",
            "executable_sha256",
            "evm_version",
            "optimize",
        }


FUNCTION = {
    "type": "function",
    "name": "current",
    "stateMutability": "view",
    "inputs": [],
    "outputs": [{"name": "", "type": "uint256"}],
}
PAIR = {"name": "pair", "type": "tuple", "components": [{"name": "a", "type": "uint256"}]}
SIGNED_PAIR = {"name": "pair", "type": "tuple", "components": [{"name": "a", "type": "int256"}]}


@pytest.mark.parametrize(
    ("category", "baseline", "candidate"),
    [
        ("abi", {"abi": [FUNCTION]}, {"abi": []}),
        ("abi", {"abi": [FUNCTION]}, {"abi": [FUNCTION | {"stateMutability": "nonpayable"}]}),
        (
            "abi",
            {"abi": [FUNCTION]},
            {"abi": [FUNCTION | {"outputs": [{"name": "", "type": "int256"}]}]},
        ),
        (
            "abi",
            {"abi": [FUNCTION | {"inputs": [PAIR]}]},
            {"abi": [FUNCTION | {"inputs": [SIGNED_PAIR]}]},
        ),
        ("selectors", {"method_identifiers": {"a()": "0x01"}}, {"method_identifiers": {}}),
        ("storage", {"layout": {"a": {"slot": 0}}}, {"layout": {"a": {"slot": 1}}}),
    ],
)
def test_breaking_change_in_each_artifact_category_fails(
    tmp_path: Path, category: str, baseline: dict[str, object], candidate: dict[str, object]
):
    fixture = _copy_fixture(tmp_path)
    _write_compiler(fixture, "baseline", _contract(**baseline))
    _write_compiler(fixture, "candidate", _contract(**candidate))
    output_dir = tmp_path / "out"

    assert _command(fixture, output_dir) == 1
    assert {item["category"] for item in _differences(output_dir)} == {category}


def test_changed_source_fails_only_when_the_policy_says_so(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    (fixture / "Changed.vy").write_text("# changed")
    manifest = fixture / "receipt.toml"
    head, candidate = manifest.read_text().split("[candidate]")
    manifest.write_text(f"{head}[candidate]{candidate.replace('Counter.vy', 'Changed.vy')}")
    assert _command(fixture, tmp_path / "default") == 0

    _replace(fixture / "policy.toml", '"traces"]', '"traces", "source"]')
    assert _command(fixture, tmp_path / "strict") == 1


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('policy = "policy.toml"', 'policy = "policy.toml"\nextra = 1'),
        ("[baseline]", "[baseline]\nextra = 1"),
        ("[baseline]", "[other]"),
        ('evm_version = "prague"', 'evm_version = ""'),
        ('optimize = "gas"', 'optimize = "all"'),
        ('trace_command = ["./tests/write_traces.py"]', "trace_command = []"),
        ('policy = "policy.toml"', 'policy = "missing.toml"'),
        ('source = "Counter.vy"', 'source = "missing.vy"'),
        ('project_root = "."', 'project_root = "missing"'),
    ],
)
def test_invalid_manifest_field_returns_two(tmp_path: Path, old: str, new: str):
    fixture = _copy_fixture(tmp_path)
    _replace(fixture / "receipt.toml", old, new)

    assert _command(fixture, tmp_path / "out") == 2


@pytest.mark.parametrize(
    "body",
    [
        "pass",
        "import sys\nif '--version' in sys.argv: print('fake')\nelse: raise SystemExit(1)",
        "import sys\nprint('fake' if '--version' in sys.argv else '{}')",
        "import sys\nprint('fake' if '--version' in sys.argv else '[]')",
        "import sys\nprint('fake' if '--version' in sys.argv else 'not json')",
        "import sys\n"
        'two_contracts = \'{"a": {"abi": []}, "b": {"abi": []}}\'\n'
        "print('fake' if '--version' in sys.argv else two_contracts)",
    ],
)
def test_unusable_compiler_returns_two(tmp_path: Path, body: str):
    fixture = _copy_fixture(tmp_path)
    _write_script(fixture / "bin" / "fake-vyper-baseline", body)

    assert _command(fixture, tmp_path / "out") == 2


def test_missing_or_non_executable_compiler_returns_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    fixture = _copy_fixture(tmp_path)
    compiler = fixture / "bin" / "fake-vyper-baseline"
    compiler.chmod(0o644)
    assert _command(fixture, tmp_path / "out") == 2
    assert "is not executable" in capsys.readouterr().err

    compiler.unlink()
    assert _command(fixture, tmp_path / "out") == 2
    assert "not found" in capsys.readouterr().err


def test_output_path_that_is_a_file_returns_two(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    output = tmp_path / "out"
    output.write_text("keep")

    assert _command(fixture, output) == 2
    assert output.read_text() == "keep"


@pytest.mark.parametrize("ending", ["raise SystemExit(1)", "os.kill(os.getpid(), 9)"])
def test_valid_trace_from_a_failed_or_killed_runner_is_refused(tmp_path: Path, ending: str):
    fixture = _copy_fixture(tmp_path)
    _write_runner(
        fixture,
        f"output.write_text(json.dumps([{{'case': 'a', 'success': True}}]))\n{ending}",
    )

    assert _command(fixture, tmp_path / "out") == 2


@pytest.mark.parametrize("failing_call", ["'--version' in sys.argv", "'--version' not in sys.argv"])
def test_valid_output_from_a_failed_compiler_is_refused(tmp_path: Path, failing_call: str):
    fixture = _copy_fixture(tmp_path)
    compiler = fixture / "bin" / "fake-vyper-baseline"
    compiler.write_text(compiler.read_text() + f"\nraise SystemExit(int({failing_call}))\n")

    assert _command(fixture, tmp_path / "out") == 2


def test_compiler_without_a_version_is_refused(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    _write_script(
        fixture / "bin" / "fake-vyper-baseline",
        "import json, sys\n"
        f"compiled = json.dumps({{'C.vy': {_contract()!r}}})\n"
        "print('' if '--version' in sys.argv else compiled)",
    )

    assert _command(fixture, tmp_path / "out") == 2


def test_output_with_two_contracts_is_refused(tmp_path: Path):
    fixture = _copy_fixture(tmp_path)
    contracts = {"a.vy": _contract(), "b.vy": _contract()}
    _write_script(
        fixture / "bin" / "fake-vyper-baseline",
        "import json, sys\n"
        f"print('fake' if '--version' in sys.argv else json.dumps({contracts!r}))",
    )

    assert _command(fixture, tmp_path / "out") == 2
