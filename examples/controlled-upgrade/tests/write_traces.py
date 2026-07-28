#!/usr/bin/env python3
import json
import os
from pathlib import Path

side = os.environ["VYPER_UPGRADE_RECEIPT_SIDE"]
if side not in {"baseline", "candidate"}:
    raise SystemExit(f"unexpected fixture receipt side: {side}")

traces = [
    {
        "case": "increment-from-zero",
        "events": [],
        "gas_used": 43120,
        "return_data": "0x",
        "state": {"value": "7"},
        "success": True,
    },
    {
        "case": "overflow-reverts",
        "gas_used": 23890,
        "revert_class": "arithmetic",
        "state": {"value": "max"},
        "success": False,
    },
]
Path(os.environ["VYPER_UPGRADE_RECEIPT_TRACE_OUTPUT"]).write_text(json.dumps({"traces": traces}))
