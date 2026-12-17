#!/usr/bin/env python3
"""Downloads the 19-file (73.07 MB) public CAD/BIM stress corpus listed in benchmarks/corpus/real_world_manifest.json."""

from __future__ import annotations

import hashlib
import json
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "corpus" / "real_world_manifest.json"
DEST_DIR = HERE / "corpus" / "real_world"


def main() -> None:
    DEST_DIR.mkdir(parents=True, exist_ok=True)
    items = json.loads(MANIFEST.read_text(encoding="utf-8"))
    for idx, item in enumerate(items, start=1):
        out_p = DEST_DIR / item["local_name"]
        if out_p.exists() and out_p.stat().st_size > 0:
            print(f"[{idx:02d}/{len(items)}] Exists: {out_p.name}")
            continue
        print(f"[{idx:02d}/{len(items)}] Downloading {out_p.name} ...")
        req = urllib.request.Request(item["url"], headers={"User-Agent": "OpenQTO-Benchmark-Fetcher/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = resp.read()
        out_p.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()[:16]
        print(f"    Saved {len(data) / 1024:.1f} KB (sha256={sha}...)")


if __name__ == "__main__":
    main()
