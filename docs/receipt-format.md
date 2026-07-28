# Receipt format and exit codes

## Scope

One receipt compares one declared Vyper contract upgrade. The tool captures compiler output,
source identity, and current behavioral traces before applying an explicit policy.

It does not infer a policy, download a compiler, or authenticate an execution environment.

## Manifest

Receipt manifests are UTF-8 TOML with `schema_version = 1`:

```toml
schema_version = 1
policy = "policy.toml"

[baseline]
project_root = "."
source = "contracts/Counter.vy"
compiler = "./toolchains/vyper-0.4.3"
evm_version = "prague"
optimize = "gas"
trace_command = ["./scripts/capture-traces.py", "{trace_output}"]

[candidate]
project_root = "."
source = "contracts/Counter.vy"
compiler = "./toolchains/vyper-0.5.0"
evm_version = "prague"
optimize = "gas"
trace_command = ["./scripts/capture-traces.py", "{trace_output}"]
```

`project_root` and `policy` resolve relative to the manifest. `source` resolves relative to
its project root and must remain inside it, including after symlink resolution. A compiler
path resolves relative to its project root; a bare compiler name resolves through `PATH`.

`optimize` is one of `gas`, `codesize`, or `none`. `evm_version` is passed directly to the
declared compiler.

## Trace runner contract

`trace_command` is a non-empty argv array executed with `shell=False` from its side's project
root. The only accepted placeholder is a whole argument equal to `{trace_output}`. It is
replaced with a generated path inside `--output-dir`.

The process inherits its normal environment and receives only these receipt-specific values:

```text
VYPER_UPGRADE_RECEIPT_SIDE=baseline|candidate
VYPER_UPGRADE_RECEIPT_TRACE_OUTPUT=/absolute/path/inside/output-dir
VYPER_UPGRADE_RECEIPT_VYPER_COMPILER=/resolved/exact/compiler
```

The runner must write either a JSON array of trace objects or an object with a `traces` array.
Every non-empty trace array needs unique, non-empty `case` strings. A missing or malformed
file is exit `2`. An empty but valid trace array is deliberately `UNASSESSED` and exits `3`.

## Policy

```toml
[policy]
fail_on = ["abi", "selectors", "storage", "traces"]
ignore_trace_fields = ["gas", "gas_used", "execution_time_ns"]
require_traces = true
```

Supported `fail_on` categories are `abi`, `selectors`, `storage`, `traces`, `bytecode`, and
`source`. Receipt mode remains strict: empty trace output is `UNASSESSED` even when a policy
sets `require_traces = false`.

## Generated evidence

The JSON receipt includes SHA-256 values for the exact manifest, selected policy, each source,
each trace file, and each compiler executable. It includes the compiler's `--version` output,
EVM/optimization settings, trace-case counts, the diff report, and limitations.

The Markdown receipt contains the same status and evidence summary. Neither renderer records
the command environment or captured command stdout/stderr.

## Exit codes

| Exit | Status | Meaning |
|---:|---|---|
| `0` | `PASS` | No policy-failing difference. |
| `1` | `FAIL` | A configured difference failed the policy. |
| `2` | `ERROR` | Bad input, unavailable compiler, runner/compiler failure, timeout, or I/O error. |
| `3` | `UNASSESSED` | One or both valid trace outputs contain no cases. |

`UNASSESSED` blocks CI. Treating missing behavior evidence as a pass defeats the receipt.
