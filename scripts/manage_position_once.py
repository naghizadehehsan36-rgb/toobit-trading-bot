"""Run one authenticated position-manager cycle from GitHub Actions."""
from __future__ import annotations
import json, os, sys
from decimal import Decimal
from toobit.client import ToobitFuturesClient
from toobit.position_manager import manage_position_once

def encode(value):
    if isinstance(value,Decimal): return str(value)
    raise TypeError(f"Unsupported result value: {type(value).__name__}")

def main() -> int:
    if os.getenv("TOOBIT_POSITION_MANAGER_ENABLED","").lower()!="true":
        raise SystemExit("Position manager gate is closed")
    if os.getenv("TOOBIT_LIVE_TRADING_ENABLED","").lower()!="true":
        raise SystemExit("Live mutation gate is closed")
    if not os.getenv("TOOBIT_API_KEY") or not os.getenv("TOOBIT_API_SECRET"):
        raise SystemExit("Toobit API credentials are missing")
    client=ToobitFuturesClient()
    result=manage_position_once(client)
    print(json.dumps(result,default=encode,sort_keys=True))
    return 0

if __name__=="__main__":
    sys.exit(main())
