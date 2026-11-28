"""Find the latest state artifact, preferring the manager's unified snapshot."""
from __future__ import annotations
import json, os, sys, urllib.request, urllib.error


def fetch_artifacts(repository: str, token: str, name: str) -> list[dict]:
    url = f"https://api.github.com/repos/{repository}/actions/artifacts?name={name}&per_page=100"
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return [item for item in payload.get("artifacts", [])
            if item.get("name") == name and not item.get("expired", True)]


def main() -> int:
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    output = os.environ.get("GITHUB_OUTPUT")
    if not repository or not token or not output:
        raise SystemExit("Missing GitHub Actions environment; cannot safely restore position state")
    try:
        unified = fetch_artifacts(repository, token, "bot-state")
        legacy = fetch_artifacts(repository, token, "position-state")
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise SystemExit(f"Cannot locate previous position state; fail closed: {exc}")

    current = os.environ.get("GITHUB_RUN_ID", "")
    all_items = [item for item in unified + legacy
                 if str((item.get("workflow_run") or {}).get("id", "")) != current]
    manager_unified = [item for item in unified
                       if "position manager" in str((item.get("workflow_run") or {}).get("name", "")).lower()
                       and str((item.get("workflow_run") or {}).get("id", "")) != current]
    # Migrate safely: until the manager has produced a unified bot-state artifact,
    # use its legacy position-state artifact rather than an entry-only snapshot.
    candidates = manager_unified or legacy or unified
    candidates = [item for item in candidates
                  if str((item.get("workflow_run") or {}).get("id", "")) != current]
    candidates.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    run_id = str((candidates[0].get("workflow_run") or {}).get("id", "")) if candidates else ""
    with open(output, "a", encoding="utf-8") as handle:
        handle.write(f"run_id={run_id}\n")
    print("Previous unified position state found." if run_id else "No prior state artifact.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
