"""Find the latest non-expired position-manager state artifact."""
from __future__ import annotations
import json, os, sys, urllib.request, urllib.error

def main() -> int:
    repository=os.environ.get("GITHUB_REPOSITORY","")
    token=os.environ.get("GITHUB_TOKEN","")
    output=os.environ.get("GITHUB_OUTPUT")
    if not repository or not token or not output:
        raise SystemExit("Missing GitHub Actions environment; cannot safely restore position state")
    url=f"https://api.github.com/repos/{repository}/actions/artifacts?name=position-state&per_page=100"
    request=urllib.request.Request(url,headers={
        "Accept":"application/vnd.github+json",
        "Authorization":f"Bearer {token}",
        "X-GitHub-Api-Version":"2022-11-28",
    })
    try:
        with urllib.request.urlopen(request,timeout=15) as response:
            payload=json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError,TimeoutError,ValueError) as exc:
        raise SystemExit(f"Cannot locate previous position state; fail closed: {exc}")
    current=os.environ.get("GITHUB_RUN_ID","")
    items=[x for x in payload.get("artifacts",[])
           if x.get("name")=="position-state" and not x.get("expired",True)
           and str((x.get("workflow_run") or {}).get("id",""))!=current]
    items.sort(key=lambda x:x.get("created_at",""),reverse=True)
    run_id=str((items[0].get("workflow_run") or {}).get("id","")) if items else ""
    with open(output,"a",encoding="utf-8") as f:
        f.write(f"run_id={run_id}\n")
    print("Previous position state artifact found." if run_id else "No prior state artifact.")
    return 0

if __name__=="__main__":
    sys.exit(main())
