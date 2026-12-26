from __future__ import annotations

import argparse
import sys

from .core import ReceiptError, run_receipt


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vyper-upgrade-receipt",
        description="Capture one reproducible Vyper contract-upgrade evidence receipt.",
    )
    parser.add_argument("receipt", help="receipt TOML manifest")
    parser.add_argument(
        "--output-dir", required=True, help="directory for generated receipt artifacts"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        receipt = run_receipt(args.receipt, args.output_dir)
    except (OSError, ReceiptError) as exc:
        print(f"vyper-upgrade-receipt: ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(
            f"vyper-upgrade-receipt: ERROR: unexpected {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2
    print(f"vyper-upgrade-receipt: {receipt.status}")
    return receipt.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
