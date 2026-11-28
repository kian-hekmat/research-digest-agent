"""Load the seed catalog through the admin API.

`python -m app.load_catalog [--file scripts/catalog_seed.json] [--base-url http://127.0.0.1:8000]`

Posts each topic in the file to POST /admin/catalog, which measures it on
arXiv (one request) and refuses it under the bar. Topics already in the
catalog (by name, ignoring case) are skipped, so it's safe to re-run, e.g.
after arXiv timed out on a few. The admin token comes from ADMIN_TOKEN, as
for the API itself; it's never printed. On the server, run it inside the api
container.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

from app.config import get_settings

DEFAULT_FILE = Path("scripts/catalog_seed.json")
_ATTEMPTS = 3


def load(client, seed: list[dict], *, pause: float = 10.0) -> dict[str, list]:
    """Post each new topic; a 5xx or a dropped connection is retried, with
    `pause` seconds times the attempt number in between. Returns what
    happened to each: added (name, per_week), skipped (name), refused
    (name, reason) and failed (name, what went wrong)."""
    resp = client.get("/admin/catalog")
    resp.raise_for_status()
    existing = {t["name"].lower() for t in resp.json()}
    report: dict[str, list] = {"added": [], "skipped": [], "refused": [], "failed": []}
    for topic in seed:
        name = topic["name"]
        if name.lower() in existing:
            report["skipped"].append(name)
            continue
        outcome = "no response"
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                resp = client.post("/admin/catalog", json=topic)
            except httpx.TransportError as exc:
                outcome = type(exc).__name__
            else:
                if resp.status_code < 500:
                    break
                outcome = f"HTTP {resp.status_code}"
            if attempt < _ATTEMPTS:
                time.sleep(pause * attempt)
        else:
            report["failed"].append((name, outcome))
            continue
        if resp.status_code == 201:
            report["added"].append((name, resp.json()["per_week"]))
            existing.add(name.lower())
        elif resp.status_code == 422:
            report["refused"].append((name, resp.json()["detail"]))
        else:
            report["failed"].append((name, f"HTTP {resp.status_code}: {resp.text[:200]}"))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--file", type=Path, default=DEFAULT_FILE)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args(argv)

    token = get_settings().admin_token
    if not token:
        print("ADMIN_TOKEN is not set.", file=sys.stderr)
        return 2
    seed = json.loads(args.file.read_text())
    # Each POST makes an arXiv request, which can take a while.
    with httpx.Client(base_url=args.base_url, headers={"X-Admin-Token": token}, timeout=120) as client:
        report = load(client, seed)

    for name, per_week in report["added"]:
        print(f"added    {name} ({per_week:.1f}/week)")
    for name in report["skipped"]:
        print(f"skipped  {name} (already in the catalog)")
    for name, reason in report["refused"]:
        print(f"refused  {name}: {reason}")
    for name, reason in report["failed"]:
        print(f"FAILED   {name}: {reason}")
    print({k: len(v) for k, v in report.items()})
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
