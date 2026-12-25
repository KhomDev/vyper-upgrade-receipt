# Vyper Upgrade Receipt

**One Vyper upgrade. One reproducible evidence receipt.**

`vyper-upgrade-receipt` captures declared baseline and candidate compiler output, source
identity, replay traces, and an explicit diff policy. It is a dependency-light, offline
evidence tool. It does not download compilers, run Docker, sign transactions, call RPC
endpoints, or prove production safety.

This is the standalone extraction of the upgrade-receipt surface originally incubated in
[`vyper-scales`](https://github.com/KhomDev/vyper-scales). It owns one narrow job: make a
compiler upgrade reviewable in CI without turning it into a registry, SaaS, or scanner.

## Install

```bash
uv sync --dev
```

The caller supplies exact compiler executables. V1 intentionally does not fetch, install,
or version-select them.

## Run a receipt

```bash
uv run vyper-upgrade-receipt \
  examples/controlled-upgrade/receipt.toml \
  --output-dir reports/controlled-upgrade
```

The controlled example uses fake compiler executables and one contract. It demonstrates an
expected informational runtime-bytecode drift; it is fixture evidence, not protocol evidence.

Each manifest requires a policy plus explicit `baseline` and `candidate` tables:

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
```

`trace_command` is argv, never a shell string. It runs from the declared project root. The
only interpolation is whole-argument `{trace_output}`. Trace runners inherit the complete
environment of this process, **including any CI secrets in it**, plus only three
receipt-specific additions:

- `VYPER_UPGRADE_RECEIPT_SIDE`
- `VYPER_UPGRADE_RECEIPT_TRACE_OUTPUT`
- `VYPER_UPGRADE_RECEIPT_VYPER_COMPILER`

## Output and exit codes

The requested output directory receives:

- `baseline.trace.generated.json`
- `candidate.trace.generated.json`
- `receipt.generated.json`
- `receipt.generated.md`

The receipt records manifest, policy, source, trace, and compiler-executable SHA-256 values;
compiler versions; trace-case counts; the diff report; and limitations. It also contains
absolute paths of the manifest, policy, project root and compiler, so the same upgrade gives
different bytes in a different directory.

It does not serialize the command environment. Trace-runner console output is discarded. From
the compiler it records the version text and any ABI, selector, storage or bytecode difference;
when a compiler fails, its error text is printed to this tool's stderr and no receipt is written.

Every run first removes these four files from the output directory. A run that exits `2` leaves
none of them behind, unless the command line itself is invalid or one of them is a symlink, which
the tool refuses to touch.

| Exit | Meaning |
|---:|---|
| `0` | `PASS` — no policy-failing difference. |
| `1` | `FAIL` — explicit policy failure. |
| `2` | Invalid manifest/policy/output, missing compiler, runner or compiler failure, incomplete compiler output, a compiler or source that changed during the run, timeout, or I/O error. |
| `3` | `UNASSESSED` — either valid trace output is empty, whatever else differs. CI must block. |

## What a receipt does not prove

A receipt records declared evidence. It does not prove that the trace command is honest, that
the captured cases are complete, that two compiler versions are equivalent, that deployed
runtime matches the captured source, or that the upgrade is safe in production. Those limits
are part of the interface, not fine print. The [evidence limits](docs/receipt-format.md#evidence-limits)
list what the hashes and the comparison leave out.

See [the receipt format](docs/receipt-format.md) for the complete V1 contract.

## Development

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

The tests and the controlled example use executable `#!` scripts as fake compilers, so they need
Linux or macOS. Windows is not supported: CI does not cover it, those scripts cannot start there,
and a relative `trace_command` executable is not resolved from the project root.

Licensed under [MITNC-1.0](LICENSE) (MIT + NO CLAUDE), which is not the MIT license. Security reports: [SECURITY.md](SECURITY.md).
