"""Find the latest non-expired bot-state artifact from this repository."""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request


def main() -> int:
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    output = os.environ.get("GITHUB_OUTPUT")
    if not repository or not token or not output:
        print("Missing GitHub Actions environment; starting OI warm-up.")
        return 0

    url = f"https://api.github.com/repos/{repository}/actions/artifacts?name=oi-history&per_page=100"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        print(f"Could not list prior bot-state artifacts; starting warm-up: {exc}")
        return 0

    current_run = os.environ.get("GITHUB_RUN_ID")
    artifacts = [
        item for item in payload.get("artifacts", [])
        if item.get("name") == "bot-state"
        and not item.get("expired", True)
        and str((item.get("workflow_run") or {}).get("id", "")) != current_run
    ]
    artifacts.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    previous_run = ""
    if artifacts:
        previous_run = str((artifacts[0].get("workflow_run") or {}).get("id", ""))

    with open(output, "a", encoding="utf-8") as handle:
        handle.write(f"run_id={previous_run}\n")
    print("Previous bot-state artifact found." if previous_run else "No prior bot-state artifact; starting warm-up.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
