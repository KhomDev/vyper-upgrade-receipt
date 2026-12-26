from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import tomllib
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
TRACE_OUTPUT_PLACEHOLDER = "{trace_output}"
TRACE_COMMAND_TIMEOUT_SECONDS = 120
COMPILER_TIMEOUT_SECONDS = 120
COMPILER_VERSION_TIMEOUT_SECONDS = 10
RECEIPT_JSON_NAME = "receipt.generated.json"
RECEIPT_MARKDOWN_NAME = "receipt.generated.md"
GENERATED_NAMES = (
    RECEIPT_JSON_NAME,
    RECEIPT_MARKDOWN_NAME,
    "baseline.trace.generated.json",
    "candidate.trace.generated.json",
)
CONSTRUCTOR_IDENTIFIER_PREFIX = "__init__("
LIMITATIONS = (
    "This receipt records declared source, compiler, policy, and trace evidence.",
    "It does not prove test-command integrity or that the traces exercised intended behavior.",
    "It does not prove compiler equivalence, production deployment identity, or production safety.",
)


class ReceiptError(ValueError):
    pass


@dataclass(frozen=True)
class Artifact:
    path: str
    compiler: dict[str, Any]
    source: dict[str, Any]
    abi: tuple[dict[str, Any], ...]
    method_identifiers: dict[str, str]
    storage_layout: dict[str, Any]
    bytecode_runtime: str
    traces: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class Policy:
    fail_on: frozenset[str] = field(
        default_factory=lambda: frozenset({"abi", "selectors", "storage", "traces"})
    )
    ignore_trace_fields: frozenset[str] = field(
        default_factory=lambda: frozenset({"gas", "gas_used", "execution_time_ns"})
    )
    require_traces: bool = True


@dataclass(frozen=True)
class Difference:
    category: str
    path: str
    severity: str
    baseline: Any
    candidate: Any


@dataclass(frozen=True)
class DiffReport:
    status: str
    behavior_status: str
    differences: tuple[Difference, ...]
    compared_trace_cases: tuple[str, ...]
    notes: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        if self.status == "FAIL":
            return 1
        if self.status == "UNASSESSED":
            return 3
        return 0


@dataclass(frozen=True)
class CompilerFingerprint:
    executable: str
    version: str
    sha256: str


@dataclass(frozen=True)
class ReceiptSide:
    name: str
    project_root: str
    source: str
    compiler: str
    evm_version: str
    optimize: str
    trace_command: tuple[str, ...]


@dataclass(frozen=True)
class ReceiptManifest:
    path: str
    sha256: str
    policy: str
    baseline: ReceiptSide
    candidate: ReceiptSide


@dataclass(frozen=True)
class FileDigest:
    path: str
    sha256: str


@dataclass(frozen=True)
class TraceProvenance:
    path: str
    sha256: str
    case_count: int


@dataclass(frozen=True)
class ReceiptSideProvenance:
    project_root: str
    source: FileDigest
    compiler: CompilerFingerprint
    evm_version: str
    optimize: str
    trace: TraceProvenance


@dataclass(frozen=True)
class ReceiptReport:
    status: str
    manifest: FileDigest
    policy: FileDigest
    baseline: ReceiptSideProvenance
    candidate: ReceiptSideProvenance
    diff_report: DiffReport
    limitations: tuple[str, ...] = LIMITATIONS

    @property
    def exit_code(self) -> int:
        return self.diff_report.exit_code


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _require_unchanged(path: Path, expected_sha256: str, role: str) -> None:
    if _sha256(path) != expected_sha256:
        raise ReceiptError(f"{role} changed while the receipt was captured: {path}")


def _required_string(table: dict[str, Any], field: str, context: str) -> str:
    value = table.get(field)
    if not isinstance(value, str) or not value:
        raise ReceiptError(f"{context}.{field} must be a non-empty string")
    return value


def _validate_keys(table: dict[str, Any], allowed: set[str], context: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ReceiptError(f"unsupported {context} fields: {', '.join(unknown)}")


def _resolve_from(base: Path, value: str) -> Path:
    candidate = Path(value)
    return candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()


def _resolve_compiler(project_root: Path, value: str) -> str:
    candidate = Path(value)
    if candidate.is_absolute() or candidate.parent != Path(".") or value.startswith("."):
        return _resolve_from(project_root, value).as_posix()
    return value


def _trace_command(table: dict[str, Any], context: str) -> tuple[str, ...]:
    value = table.get("trace_command")
    if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value):
        raise ReceiptError(f"{context}.trace_command must be a non-empty argv array of strings")
    if not value[0]:
        raise ReceiptError(f"{context}.trace_command executable must not be empty")
    for argument in value:
        if ("{" in argument or "}" in argument) and argument != TRACE_OUTPUT_PLACEHOLDER:
            raise ReceiptError(
                f"{context}.trace_command has unsupported placeholder {argument!r}; "
                f"only {TRACE_OUTPUT_PLACEHOLDER!r} is supported as a whole argument"
            )
    return tuple(value)


def _load_side(manifest_dir: Path, name: str, raw: object) -> ReceiptSide:
    if not isinstance(raw, dict):
        raise ReceiptError(f"[{name}] must be a table")
    fields = {
        "project_root",
        "source",
        "compiler",
        "evm_version",
        "optimize",
        "trace_command",
    }
    _validate_keys(raw, fields, name)
    project_root = _resolve_from(manifest_dir, _required_string(raw, "project_root", name))
    if not project_root.is_dir():
        raise ReceiptError(f"{name}.project_root is not a directory: {project_root}")
    source = _resolve_from(project_root, _required_string(raw, "source", name))
    if not source.is_relative_to(project_root):
        raise ReceiptError(f"{name}.source must be inside project_root")
    if not source.is_file():
        raise ReceiptError(f"{name}.source is not a file: {source}")
    optimize = _required_string(raw, "optimize", name)
    if optimize not in {"gas", "codesize", "none"}:
        raise ReceiptError(f"{name}.optimize must be gas, codesize, or none")
    return ReceiptSide(
        name=name,
        project_root=project_root.as_posix(),
        source=source.as_posix(),
        compiler=_resolve_compiler(project_root, _required_string(raw, "compiler", name)),
        evm_version=_required_string(raw, "evm_version", name),
        optimize=optimize,
        trace_command=_trace_command(raw, name),
    )


def load_receipt_manifest(path: str | Path) -> ReceiptManifest:
    manifest_path = Path(path).resolve()
    try:
        content = manifest_path.read_bytes()
        raw = tomllib.loads(content.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ReceiptError(f"invalid receipt TOML in {manifest_path}: {exc}") from exc
    except OSError as exc:
        raise ReceiptError(f"could not read receipt manifest {manifest_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ReceiptError("receipt manifest root must be a table")
    _validate_keys(raw, {"schema_version", "policy", "baseline", "candidate"}, "receipt manifest")
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != SCHEMA_VERSION:
        raise ReceiptError(f"schema_version must be {SCHEMA_VERSION}")
    policy = _resolve_from(
        manifest_path.parent, _required_string(raw, "policy", "receipt manifest")
    )
    if not policy.is_file():
        raise ReceiptError(f"receipt manifest.policy is not a file: {policy}")
    return ReceiptManifest(
        path=manifest_path.as_posix(),
        sha256=hashlib.sha256(content).hexdigest(),
        policy=policy.as_posix(),
        baseline=_load_side(manifest_path.parent, "baseline", raw.get("baseline")),
        candidate=_load_side(manifest_path.parent, "candidate", raw.get("candidate")),
    )


def _executable(value: str) -> str:
    if not value:
        raise ReceiptError("compiler executable must not be empty")
    resolved = shutil.which(value)
    if resolved is None:
        candidate = Path(value).resolve()
        if not Path(value).is_absolute() or not candidate.is_file():
            raise ReceiptError(f"compiler executable not found: {value}")
        resolved = str(candidate)
    executable = Path(resolved).resolve()
    if not executable.is_file():
        raise ReceiptError(f"compiler executable not found: {value}")
    if not os.access(executable, os.X_OK):
        raise ReceiptError(f"compiler executable is not executable: {executable}")
    return executable.as_posix()


def _run_compiler(
    command: list[str], *, timeout: int, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            command, cwd=cwd, check=False, capture_output=True, timeout=timeout, shell=False
        )
    except subprocess.TimeoutExpired as exc:
        raise ReceiptError(f"compiler timed out after {timeout} seconds: {command[0]}") from exc
    except OSError as exc:
        raise ReceiptError(f"could not execute compiler: {exc}") from exc
    stderr = completed.stderr.decode("utf-8", errors="replace")
    try:
        stdout = completed.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReceiptError(f"compiler output is not UTF-8: {command[0]}") from exc
    if completed.returncode != 0:
        message = stderr.strip() or stdout.strip()
        raise ReceiptError(f"compiler exited {completed.returncode}: {message}")
    return subprocess.CompletedProcess(command, completed.returncode, stdout, stderr)


def fingerprint_compiler(compiler: str) -> CompilerFingerprint:
    executable = _executable(compiler)
    sha256 = _sha256(Path(executable))
    version_result = _run_compiler(
        [executable, "--version"], timeout=COMPILER_VERSION_TIMEOUT_SECONDS
    )
    version = version_result.stdout.strip() or version_result.stderr.strip()
    if not version:
        raise ReceiptError("compiler version command returned no version")
    return CompilerFingerprint(
        executable=executable,
        version=version,
        sha256=sha256,
    )


def _contract_payload(raw: dict[str, Any]) -> dict[str, Any]:
    if raw.get("schema_version") == 1 and isinstance(raw.get("contract"), dict):
        return raw["contract"]
    if any(key in raw for key in ("abi", "method_identifiers", "layout", "storage_layout")):
        return raw
    candidates = [
        value
        for key, value in raw.items()
        if key != "version" and isinstance(value, dict) and isinstance(value.get("abi"), list)
    ]
    if len(candidates) != 1:
        raise ReceiptError("compiler artifact must contain exactly one contract payload")
    return candidates[0]


def compile_artifact(
    fingerprint: CompilerFingerprint,
    source: str | Path,
    *,
    source_sha256: str,
    evm_version: str,
    optimize: str,
    project_root: str | Path,
    traces: tuple[dict[str, Any], ...],
) -> Artifact:
    source_path = Path(source).resolve()
    root = Path(project_root).resolve()
    if not source_path.is_relative_to(root):
        raise ReceiptError("source must be inside project_root")
    command = [
        fingerprint.executable,
        "-f",
        "combined_json",
        "--evm-version",
        evm_version,
        "--optimize",
        optimize,
        "-p",
        root.as_posix(),
        source_path.as_posix(),
    ]
    completed = _run_compiler(command, timeout=COMPILER_TIMEOUT_SECONDS, cwd=root)
    try:
        raw = json.loads(completed.stdout)
    except (ValueError, RecursionError) as exc:
        raise ReceiptError("compiler did not return combined_json") from exc
    if not isinstance(raw, dict):
        raise ReceiptError("combined_json root must be an object")
    _require_unchanged(Path(fingerprint.executable), fingerprint.sha256, "compiler executable")
    _require_unchanged(source_path, source_sha256, "source")
    contract = _contract_payload(raw)
    captured = {
        "compiler": {
            "executable": fingerprint.executable,
            "version": fingerprint.version,
            "evm_version": evm_version,
            "optimize": optimize,
        },
        "source": {
            "path": source_path.relative_to(root).as_posix(),
            "sha256": source_sha256,
        },
        "contract": contract,
        "traces": list(traces),
    }
    return _artifact_from_data(captured, "captured-artifact")


def _artifact_from_data(raw: object, path: str) -> Artifact:
    if not isinstance(raw, dict):
        raise ReceiptError("artifact root must be a JSON object")
    payload = _contract_payload(raw)
    evidence = {
        "abi": payload.get("abi"),
        "method_identifiers": payload.get("method_identifiers"),
        "storage layout": payload.get("storage_layout", payload.get("layout")),
        "bytecode_runtime": payload.get("bytecode_runtime", payload.get("deployed_bytecode")),
    }
    missing = [name for name, value in evidence.items() if value is None]
    if missing:
        raise ReceiptError(f"compiler output is missing: {', '.join(missing)}")
    abi, methods, layout, bytecode = evidence.values()
    traces = raw.get("traces", payload.get("traces", []))
    if isinstance(bytecode, dict):
        bytecode = bytecode.get("bytecode")
    if not isinstance(bytecode, str):
        raise ReceiptError("bytecode_runtime must be a string")
    compiler = raw.get("compiler", {})
    source = raw.get("source", {})
    if not isinstance(abi, list) or not all(isinstance(item, dict) for item in abi):
        raise ReceiptError("abi must be an array of objects")
    if not isinstance(methods, dict):
        raise ReceiptError("method_identifiers must be an object")
    if not isinstance(layout, dict):
        raise ReceiptError("storage layout must be an object")
    if not isinstance(traces, list) or not all(isinstance(item, dict) for item in traces):
        raise ReceiptError("traces must be an array of objects")
    if not isinstance(compiler, dict) or not isinstance(source, dict):
        raise ReceiptError("compiler and source metadata must be objects")
    return Artifact(
        path=path,
        compiler=compiler,
        source=source,
        abi=tuple(abi),
        method_identifiers={
            str(key): str(value)
            for key, value in methods.items()
            if not str(key).startswith(CONSTRUCTOR_IDENTIFIER_PREFIX)
        },
        storage_layout=layout,
        bytecode_runtime=bytecode,
        traces=tuple(traces),
    )


def _set_of_strings(value: object, field: str) -> frozenset[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ReceiptError(f"{field} must be a list of strings")
    return frozenset(value)


def load_policy(path: str | Path) -> tuple[Policy, str]:
    try:
        content = Path(path).read_bytes()
        raw = tomllib.loads(content.decode("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ReceiptError(f"could not load policy: {exc}") from exc
    _validate_keys(raw, {"policy"}, "policy file")
    table = raw.get("policy")
    if not isinstance(table, dict):
        raise ReceiptError("[policy] must be a table")
    _validate_keys(table, {"fail_on", "ignore_trace_fields", "require_traces"}, "policy")
    fail_on = _set_of_strings(
        table.get("fail_on", ["abi", "selectors", "storage", "traces"]), "policy.fail_on"
    )
    unknown = fail_on - {"abi", "selectors", "storage", "traces", "bytecode", "source"}
    if unknown:
        raise ReceiptError(f"unsupported fail_on categories: {', '.join(sorted(unknown))}")
    ignored = _set_of_strings(
        table.get("ignore_trace_fields", ["gas", "gas_used", "execution_time_ns"]),
        "policy.ignore_trace_fields",
    )
    require_traces = table.get("require_traces", True)
    if not isinstance(require_traces, bool):
        raise ReceiptError("policy.require_traces must be a boolean")
    policy = Policy(fail_on=fail_on, ignore_trace_fields=ignored, require_traces=require_traces)
    return policy, hashlib.sha256(content).hexdigest()


def _abi_type(parameter: dict[str, Any]) -> str:
    value = str(parameter.get("type", ""))
    if value.startswith("tuple"):
        suffix = value[5:]
        components = parameter.get("components", [])
        if isinstance(components, list):
            return f"({','.join(_abi_type(item) for item in components)}){suffix}"
    return value


def _abi_index(abi: tuple[dict[str, Any], ...]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for item in abi:
        kind = str(item.get("type", "function"))
        name = str(item.get("name", kind))
        inputs = item.get("inputs", [])
        signature = f"{name}({','.join(_abi_type(value) for value in inputs)})"
        entry = {
            "stateMutability": item.get("stateMutability", ""),
            "outputs": [_abi_type(value) for value in item.get("outputs", [])],
            "anonymous": item.get("anonymous", False),
        }
        if kind == "event":
            entry["indexed"] = [value.get("indexed", False) for value in inputs]
        indexed[f"{kind}:{signature}"] = entry
    return indexed


def _without_ignored_top_level_fields(
    trace: dict[str, Any], ignored: frozenset[str]
) -> dict[str, Any]:
    return {key: value for key, value in trace.items() if key not in ignored}


def _trace_index(traces: tuple[dict[str, Any], ...], ignored: frozenset[str]) -> dict[str, Any]:
    indexed: dict[str, Any] = {}
    for trace in traces:
        case = trace.get("case")
        if not isinstance(case, str) or not case:
            raise ReceiptError("every trace requires a non-empty case string")
        if case in indexed:
            raise ReceiptError(f"duplicate trace case: {case}")
        indexed[case] = _without_ignored_top_level_fields(trace, ignored)
    return indexed


def _same_json(left: Any, right: Any) -> bool:
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _mapping_differences(
    category: str,
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    severity: str,
) -> list[Difference]:
    differences: list[Difference] = []
    for key in sorted(set(baseline) | set(candidate)):
        left = baseline.get(key, "<missing>")
        right = candidate.get(key, "<missing>")
        if not _same_json(left, right):
            differences.append(Difference(category, key, severity, left, right))
    return differences


def compare(baseline: Artifact, candidate: Artifact, policy: Policy) -> DiffReport:
    differences: list[Difference] = []
    differences.extend(
        _mapping_differences("abi", _abi_index(baseline.abi), _abi_index(candidate.abi), "breaking")
    )
    differences.extend(
        _mapping_differences(
            "selectors", baseline.method_identifiers, candidate.method_identifiers, "breaking"
        )
    )
    if baseline.storage_layout != candidate.storage_layout:
        differences.append(
            Difference(
                "storage", "layout", "breaking", baseline.storage_layout, candidate.storage_layout
            )
        )
    if baseline.bytecode_runtime != candidate.bytecode_runtime:
        differences.append(
            Difference(
                "bytecode",
                "runtime",
                "informational",
                baseline.bytecode_runtime,
                candidate.bytecode_runtime,
            )
        )
    if baseline.source != candidate.source:
        differences.append(
            Difference("source", "metadata", "informational", baseline.source, candidate.source)
        )

    baseline_traces = _trace_index(baseline.traces, policy.ignore_trace_fields)
    candidate_traces = _trace_index(candidate.traces, policy.ignore_trace_fields)
    trace_cases = tuple(sorted(set(baseline_traces) | set(candidate_traces)))
    if not baseline_traces and not candidate_traces:
        behavior_status = "UNASSESSED"
    else:
        trace_differences = _mapping_differences(
            "traces", baseline_traces, candidate_traces, "semantic"
        )
        differences.extend(trace_differences)
        behavior_status = "FAIL" if trace_differences else "PASS"

    failing = [difference for difference in differences if difference.category in policy.fail_on]
    if failing:
        status = "FAIL"
    elif behavior_status == "UNASSESSED" and policy.require_traces:
        status = "UNASSESSED"
    else:
        status = "PASS"
    notes: list[str] = []
    if behavior_status == "UNASSESSED":
        notes.append("no execution traces were present on either side")
    if any(difference.category == "bytecode" for difference in differences):
        notes.append("runtime bytecode changed; informational unless policy fails on bytecode")
    return DiffReport(
        status=status,
        behavior_status=behavior_status,
        differences=tuple(differences),
        compared_trace_cases=trace_cases,
        notes=tuple(notes),
    )


def _expanded_trace_command(side: ReceiptSide, trace_output: Path) -> list[str]:
    return [
        trace_output.as_posix() if argument == TRACE_OUTPUT_PLACEHOLDER else argument
        for argument in side.trace_command
    ]


def run_trace_command(side: ReceiptSide, trace_output: str | Path) -> None:
    output_path = Path(trace_output).resolve()
    environment = os.environ.copy()
    environment.update(
        {
            "VYPER_UPGRADE_RECEIPT_SIDE": side.name,
            "VYPER_UPGRADE_RECEIPT_TRACE_OUTPUT": output_path.as_posix(),
            "VYPER_UPGRADE_RECEIPT_VYPER_COMPILER": side.compiler,
        }
    )
    try:
        completed = subprocess.run(  # noqa: S603 - validated manifest argv is explicit input.
            _expanded_trace_command(side, output_path),
            cwd=side.project_root,
            env=environment,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=TRACE_COMMAND_TIMEOUT_SECONDS,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ReceiptError(
            f"{side.name}.trace_command timed out after {TRACE_COMMAND_TIMEOUT_SECONDS} seconds"
        ) from exc
    except OSError as exc:
        raise ReceiptError(f"could not run {side.name}.trace_command: {exc}") from exc
    if completed.returncode != 0:
        raise ReceiptError(f"{side.name}.trace_command exited {completed.returncode}")


def _reject_json_constant(name: str) -> None:
    raise ReceiptError(f"{name} is not valid JSON")


def _read_trace_output(trace_path: Path) -> bytes:
    if not trace_path.is_file():
        raise ReceiptError(f"trace output was not written: {trace_path}")
    return trace_path.read_bytes()


def _parse_traces(content: bytes, trace_path: Path) -> tuple[dict[str, Any], ...]:
    try:
        raw = json.loads(content.decode("utf-8"), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ReceiptError(f"invalid trace JSON in {trace_path}: {exc}") from exc
    traces = raw.get("traces") if isinstance(raw, dict) else raw
    if not isinstance(traces, list) or not all(isinstance(trace, dict) for trace in traces):
        raise ReceiptError("trace output must be an array or an object with a traces array")
    _trace_index(tuple(traces), frozenset())
    return tuple(traces)


def _ensure_inside_output(path: Path, output_dir: Path) -> None:
    if not path.resolve().is_relative_to(output_dir.resolve()):
        raise ReceiptError(f"output path is outside requested output directory: {path}")


def _prepare_output_dir(value: str | Path) -> Path:
    output_dir = Path(value).resolve()
    if output_dir.exists() and not output_dir.is_dir():
        raise ReceiptError(f"output directory is not a directory: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir


def _temporary_trace_path(output_dir: Path, side_name: str) -> Path:
    descriptor, value = tempfile.mkstemp(
        prefix=f".{side_name}.trace.", suffix=".json", dir=output_dir
    )
    os.close(descriptor)
    path = Path(value).resolve()
    _ensure_inside_output(path, output_dir)
    return path


def _trace_name(side_name: str) -> str:
    return f"{side_name}.trace.generated.json"


def _remove_generated_outputs(output_dir: Path) -> None:
    for name in GENERATED_NAMES:
        path = output_dir / name
        if path.is_symlink():
            raise ReceiptError(f"refusing symlink output path: {path}")
        path.unlink(missing_ok=True)


def _write_atomically(path: Path, content: bytes) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    try:
        with temporary.open("xb") as handle:
            handle.write(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _capture_side(
    side: ReceiptSide, output_dir: Path
) -> tuple[ReceiptSideProvenance, Artifact, bytes]:
    source_path = Path(side.source)
    source_sha256 = _sha256(source_path)
    fingerprint = fingerprint_compiler(side.compiler)
    executable_side = replace(side, compiler=fingerprint.executable)
    temporary_trace = _temporary_trace_path(output_dir, side.name)
    try:
        temporary_trace.unlink()
        run_trace_command(executable_side, temporary_trace)
        if temporary_trace.is_symlink():
            raise ReceiptError(f"refusing symlink trace output path: {temporary_trace}")
        trace_bytes = _read_trace_output(temporary_trace)
        traces = _parse_traces(trace_bytes, temporary_trace)
    finally:
        temporary_trace.unlink(missing_ok=True)
    artifact = compile_artifact(
        fingerprint,
        source_path,
        source_sha256=source_sha256,
        evm_version=executable_side.evm_version,
        optimize=executable_side.optimize,
        project_root=executable_side.project_root,
        traces=traces,
    )
    project_root = Path(executable_side.project_root)
    provenance = ReceiptSideProvenance(
        project_root=project_root.as_posix(),
        source=FileDigest(
            path=source_path.relative_to(project_root).as_posix(),
            sha256=source_sha256,
        ),
        compiler=fingerprint,
        evm_version=executable_side.evm_version,
        optimize=executable_side.optimize,
        trace=TraceProvenance(
            path=_trace_name(side.name),
            sha256=hashlib.sha256(trace_bytes).hexdigest(),
            case_count=len(traces),
        ),
    )
    return provenance, artifact, trace_bytes


def _strict_unassessed(
    report: DiffReport, baseline: ReceiptSideProvenance, candidate: ReceiptSideProvenance
) -> DiffReport:
    if baseline.trace.case_count and candidate.trace.case_count:
        return report
    note = "one or both trace outputs were empty; receipt behavior is unassessed"
    return replace(
        report,
        status="UNASSESSED",
        behavior_status="UNASSESSED",
        notes=tuple((*report.notes, note)),
    )


def run_receipt(manifest_path: str | Path, output_dir: str | Path) -> ReceiptReport:
    destination = _prepare_output_dir(output_dir)
    _remove_generated_outputs(destination)
    manifest = load_receipt_manifest(manifest_path)
    policy, policy_sha256 = load_policy(manifest.policy)
    baseline_provenance, baseline_artifact, baseline_trace = _capture_side(
        manifest.baseline, destination
    )
    candidate_provenance, candidate_artifact, candidate_trace = _capture_side(
        manifest.candidate, destination
    )
    diff_report = _strict_unassessed(
        compare(baseline_artifact, candidate_artifact, policy),
        baseline_provenance,
        candidate_provenance,
    )
    receipt = ReceiptReport(
        status=diff_report.status,
        manifest=FileDigest(path=manifest.path, sha256=manifest.sha256),
        policy=FileDigest(path=manifest.policy, sha256=policy_sha256),
        baseline=baseline_provenance,
        candidate=candidate_provenance,
        diff_report=diff_report,
    )
    contents = {
        _trace_name("baseline"): baseline_trace,
        _trace_name("candidate"): candidate_trace,
        RECEIPT_MARKDOWN_NAME: render_receipt_markdown(receipt).encode("utf-8"),
        RECEIPT_JSON_NAME: render_receipt_json(receipt).encode("utf-8"),
    }
    _remove_generated_outputs(destination)
    try:
        for name, content in contents.items():
            _write_atomically(destination / name, content)
    except BaseException:
        _remove_generated_outputs(destination)
        raise
    return receipt


def receipt_data(receipt: ReceiptReport) -> dict[str, Any]:
    def side_data(side: ReceiptSideProvenance) -> dict[str, Any]:
        return {
            "project_root": side.project_root,
            "source": asdict(side.source),
            "compiler": {
                "executable": side.compiler.executable,
                "version": side.compiler.version,
                "sha256": side.compiler.sha256,
                "executable_sha256": side.compiler.sha256,
                "evm_version": side.evm_version,
                "optimize": side.optimize,
            },
            "trace": asdict(side.trace),
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "vyper-upgrade-receipt",
        "status": receipt.status,
        "manifest": asdict(receipt.manifest),
        "policy": asdict(receipt.policy),
        "baseline": side_data(receipt.baseline),
        "candidate": side_data(receipt.candidate),
        "trace_case_count": {
            "baseline": receipt.baseline.trace.case_count,
            "candidate": receipt.candidate.trace.case_count,
        },
        "diff_report": asdict(receipt.diff_report),
        "limitations": list(receipt.limitations),
    }


def render_receipt_json(receipt: ReceiptReport) -> str:
    return json.dumps(receipt_data(receipt), indent=2, sort_keys=True) + "\n"


def _markdown_code(value: str) -> str:
    one_line = " ".join(value.split())
    return f"`{one_line.replace('`', "'").replace('|', '\\|')}`"


def _markdown_cell(value: object, limit: int = 64) -> str:
    rendered = json.dumps(value, sort_keys=True, default=str)
    if len(rendered) > limit:
        rendered = rendered[: limit - 1] + "…"
    return _markdown_code(rendered)


def render_receipt_markdown(receipt: ReceiptReport) -> str:
    lines = [
        "# Vyper upgrade receipt",
        "",
        f"Overall status: **{receipt.status}**  ",
        f"Behavior status: **{receipt.diff_report.behavior_status}** "
        f"({len(receipt.diff_report.compared_trace_cases)} compared trace cases)",
        "",
        "## Evidence",
        "",
        "| Input | Path | SHA-256 |",
        "|---|---|---|",
        f"| manifest | {_markdown_code(receipt.manifest.path)} | `{receipt.manifest.sha256}` |",
        f"| policy | {_markdown_code(receipt.policy.path)} | `{receipt.policy.sha256}` |",
        "",
        "| Side | Source | Compiler | Compiler SHA-256 | Trace | Cases |",
        "|---|---|---|---|---|---:|",
    ]
    for name, side in (("baseline", receipt.baseline), ("candidate", receipt.candidate)):
        lines.append(
            f"| {name} | {_markdown_code(side.source.path)} `{side.source.sha256}` | "
            f"{_markdown_code(side.compiler.version)} | `{side.compiler.sha256}` | "
            f"`{side.trace.path}` `{side.trace.sha256}` | {side.trace.case_count} |"
        )
    lines.extend(
        [
            "",
            "## Diff report",
            "",
            "| Severity | Category | Path | Baseline | Candidate |",
            "|---|---|---|---|---|",
        ]
    )
    for difference in receipt.diff_report.differences:
        lines.append(
            f"| {difference.severity} | {difference.category} | "
            f"{_markdown_code(difference.path)} | "
            f"{_markdown_cell(difference.baseline)} | "
            f"{_markdown_cell(difference.candidate)} |"
        )
    if not receipt.diff_report.differences:
        lines.append("| — | — | — | no differences | no differences |")
    if receipt.diff_report.notes:
        lines.extend(["", "## Notes", ""])
        lines.extend(f"- {note}" for note in receipt.diff_report.notes)
    lines.extend(["", "## Limitations", ""])
    lines.extend(f"- {limitation}" for limitation in receipt.limitations)
    return "\n".join(lines) + "\n"
