# Agent instructions

## Agents-first code: no docstrings

Code is the only source of truth in this repository.

- Write no docstrings or doc comments: no Python or Vyper docstrings, Rust `///` or `//!`, NatSpec, JSDoc or
  TSDoc. This applies to new code, tests and scripts.
- Put the meaning in names, types, constants, assertions and tests. If code needs a docstring to be understood,
  change the code.
- When you edit a file that still has one, delete it. Then fix every `file:line` reference to that file.
- Text that a program shows or reads is data, so keep it explicit: `#[arg(help = "...")]`, a named constant
  passed to `argparse`, a `description=` argument. Never read it from `__doc__` or a doc comment.
- Leave alone: comments a tool requires (Anchor `/// CHECK:`, `@solidity memory-safe-assembly`,
  `@custom:oz-*`, `@type` in checked JavaScript), third-party code, test fixtures, corpora and frozen
  evaluation data.
