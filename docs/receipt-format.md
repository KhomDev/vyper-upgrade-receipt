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

The process inherits the complete environment of `vyper-upgrade-receipt`, including any secrets in
it, and receives only these receipt-specific values. The compiler inherits the same environment
without them.

```text
VYPER_UPGRADE_RECEIPT_SIDE=baseline|candidate
VYPER_UPGRADE_RECEIPT_TRACE_OUTPUT=/absolute/path/inside/output-dir
VYPER_UPGRADE_RECEIPT_VYPER_COMPILER=/resolved/exact/compiler
```

The runner must write either a JSON array of trace objects or an object with a `traces` array.
Every non-empty trace array needs unique, non-empty `case` strings. A missing or malformed
file is exit `2`. An empty but valid trace array is deliberately `UNASSESSED` and exits `3`, even
when another category differs.

Values are compared as JSON, so `true` and `1` differ. A case that holds nothing except `case` and
ignored fields still counts as a compared case.

## Policy

```toml
[policy]
fail_on = ["abi", "selectors", "storage", "traces"]
ignore_trace_fields = ["gas", "gas_used", "execution_time_ns"]
require_traces = true
```

The `[policy]` table is required. The values above are the defaults for fields it leaves out. An
unknown table, field or category is exit `2`. `ignore_trace_fields` removes fields only at the top
level of each trace, never inside nested objects.

Supported `fail_on` categories are `abi`, `selectors`, `storage`, `traces`, `bytecode`, and
`source`. Receipt mode remains strict: empty trace output is `UNASSESSED` even when a policy
sets `require_traces = false`.

## Generated evidence

The JSON receipt includes SHA-256 values for the exact manifest, selected policy, each source,
each trace file, and each compiler executable. It includes the compiler's `--version` output,
EVM/optimization settings, trace-case counts, the diff report, and limitations.

The Markdown receipt contains the same status and evidence summary, with long values shortened.
Neither renderer records the command environment or trace-runner stdout/stderr. Compiler stdout
is recorded only as the version text and as the differences found in it.

Every run first removes its four generated files from `--output-dir`. They are written only after
both sides were captured, so exit `2` leaves none of them behind. Two cases remove nothing: an
invalid command line, and a generated path that is a symlink, which is refused.

## Evidence limits

- The compiler hash covers the one resolved executable file. It is taken before the first use and
  checked again after compilation. A `vyper` command installed by `pip` or `uv` is a small launcher:
  its hash does not cover the installed compiler package. Use a standalone compiler binary when
  the hash has to identify the compiler.
- The source hash covers the declared file, not the modules or interfaces it imports.
- Runtime bytecode is compared. Creation bytecode, and so constructor code, is not.
- The compiler must accept `-f combined_json`, `--evm-version`, `--optimize` and `-p`. Vyper 0.3.10,
  0.4.0 and 0.4.3 were checked.
- Vyper 0.4 adds `n_slots` to each storage entry. Comparing 0.3.10 with 0.4 therefore reports a
  `storage` difference even when every slot is the same.

## Exit codes

| Exit | Status | Meaning |
|---:|---|---|
| `0` | `PASS` | No policy-failing difference. |
| `1` | `FAIL` | A configured difference failed the policy. |
| `2` | `ERROR` | Bad input, unavailable compiler, runner/compiler failure, incomplete compiler output, a compiler or source that changed during the run, timeout, or I/O error. |
| `3` | `UNASSESSED` | One or both valid trace outputs contain no cases. |

`UNASSESSED` blocks CI. Treating missing behavior evidence as a pass defeats the receipt.
