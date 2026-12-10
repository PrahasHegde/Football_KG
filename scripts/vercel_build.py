"""
Vercel build step (pyproject.toml [tool.vercel.scripts] build): runs after the Python dependencies are installed.

1. Builds the UI (web/) and copies it to public/, which Vercel serves from its CDN.
2. Builds app_data/football.duckdb from football_kg.gpickle, so the function only opens a file.

Also works locally: python scripts/vercel_build.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
PUBLIC = ROOT / "public"


def run(cmd: list[str], cwd: Path) -> None:
    exe = shutil.which(cmd[0])
    if exe is None:
        sys.exit(f"{cmd[0]} not found: the build needs Node.js to build the UI")
    print("$", " ".join(cmd), flush=True)
    subprocess.run([exe, *cmd[1:]], cwd=cwd, check=True)


def main() -> None:
    t0 = time.time()
    if not (WEB / "node_modules").exists():
        run(["npm", "ci", "--no-audit", "--no-fund"], WEB)
    # Type checking runs in CI (npm run check); the deploy only needs the bundle.
    run(["npx", "--no-install", "vite", "build"], WEB)
    if PUBLIC.exists():
        shutil.rmtree(PUBLIC)
    shutil.copytree(WEB / "dist", PUBLIC)
    print(f"UI -> {PUBLIC.relative_to(ROOT)}/", flush=True)

    sys.path.insert(0, str(ROOT))
    from server.build_db import build

    build()
    print(f"vercel build done in {time.time() - t0:.0f} s", flush=True)


if __name__ == "__main__":
    main()
