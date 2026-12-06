"""Run both independent daily strategy engines under the shared account risk controller."""
from __future__ import annotations

import json
from toobit.client import ToobitFuturesClient
from toobit.portfolio import run_portfolio_cycle


def main() -> None:
    result = run_portfolio_cycle(
        ToobitFuturesClient(),
        allow_entries=True,
        allow_exits=True,
    )
    print(json.dumps(result, indent=2, default=str, sort_keys=True))
    if result.get("fatal_error"):
        raise RuntimeError(result["fatal_error"])
    if result["mode"] == "PREVIEW_ONLY":
        print("STRATEGY_PREVIEW_ONLY: no exchange mutations were attempted.")


if __name__ == "__main__":
    main()
