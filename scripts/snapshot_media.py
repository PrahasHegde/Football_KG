"""
Copy the local media cache (app_data/media.sqlite) to deploy/media_seed.sqlite, the committed snapshot a fresh
deployment starts from (see SEED_DB in server/media.py).

    python scripts/snapshot_media.py

Safe while the server is running (uses SQLite's online backup). Only metadata and Wikimedia URLs are copied;
image files stay out of git and are fetched on demand by the /api/img proxy.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "app_data" / "media.sqlite"
DST = ROOT / "deploy" / "media_seed.sqlite"


def main() -> int:
    if not SRC.exists():
        print(f"No cache at {SRC}: run the server once (online) to fill it.")
        return 1
    DST.parent.mkdir(parents=True, exist_ok=True)
    DST.unlink(missing_ok=True)
    src, dst = sqlite3.connect(SRC), sqlite3.connect(DST)
    with dst:
        src.backup(dst)
    dst.execute("VACUUM")
    n = dst.execute("SELECT count(*) FROM media").fetchone()[0]
    ready = [k for (k,) in dst.execute("SELECT id FROM media WHERE id IN ('__teams__', '__clubs_v2__')")]
    src.close()
    dst.close()
    print(f"{DST.relative_to(ROOT)}: {n} entries, {DST.stat().st_size // 1024} KB; bulk warm-ups done: {ready}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
