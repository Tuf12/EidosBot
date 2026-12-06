"""Rebuild the React PWA when source is newer than web/dist.

The gateway serves production assets from web/dist, not Vite dev server. Without
a rebuild, browsers keep running an old hashed JS bundle even after src edits.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WEB_DIR = _REPO_ROOT / "web"
WEB_SRC_DIR = WEB_DIR / "src"
WEB_PUBLIC_DIR = WEB_DIR / "public"
WEB_DIST_DIR = WEB_DIR / "dist"

_STALE_WATCH_PATHS: tuple[Path, ...] = (
    WEB_SRC_DIR,
    WEB_PUBLIC_DIR,
    WEB_DIR / "index.html",
    WEB_DIR / "vite.config.ts",
    WEB_DIR / "tailwind.config.js",
    WEB_DIR / "postcss.config.js",
    WEB_DIR / "tsconfig.json",
    WEB_DIR / "package.json",
)


def _newest_mtime(paths: Iterable[Path]) -> float:
    newest = 0.0
    for root in paths:
        if not root.exists():
            continue
        if root.is_file():
            try:
                newest = max(newest, root.stat().st_mtime)
            except OSError:
                pass
            continue
        for file_path in root.rglob("*"):
            if not file_path.is_file():
                continue
            if "node_modules" in file_path.parts:
                continue
            try:
                newest = max(newest, file_path.stat().st_mtime)
            except OSError:
                pass
    return newest


def web_dist_is_stale() -> bool:
    """True when web/dist is missing or older than watched web source inputs."""
    index = WEB_DIST_DIR / "index.html"
    if not index.is_file():
        return True
    try:
        dist_mtime = index.stat().st_mtime
    except OSError:
        return True
    return _newest_mtime(_STALE_WATCH_PATHS) > dist_mtime + 0.5


def ensure_web_dist_built(*, force: bool = False) -> bool:
    """Run `npm run build` in web/ when the dist bundle is out of date.

    Returns True when a build was attempted (regardless of success).
    """
    if os.environ.get("EIDOS_WEB_SKIP_BUILD", "").strip().lower() in {"1", "true", "yes"}:
        logger.debug("Skipping web build (EIDOS_WEB_SKIP_BUILD is set).")
        return False

    should_build = force or os.environ.get("EIDOS_WEB_FORCE_BUILD", "").strip().lower() in {
        "1",
        "true",
        "yes",
    } or web_dist_is_stale()

    if not should_build:
        return False

    if not (WEB_DIR / "package.json").is_file():
        logger.warning("Web app package.json not found at %s", WEB_DIR)
        return False

    npm = "npm.cmd" if os.name == "nt" else "npm"
    logger.info("Web app source is newer than web/dist — running production build…")
    try:
        result = subprocess.run(
            [npm, "run", "build"],
            cwd=WEB_DIR,
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        logger.warning(
            "npm not found; web UI may be stale. Install Node.js and run: cd web && npm run build"
        )
        return True

    if result.returncode != 0:
        logger.error(
            "Web app build failed (exit %s). Gateway will serve the previous web/dist if present.\n%s",
            result.returncode,
            (result.stderr or result.stdout or "").strip(),
        )
        return True

    logger.info("Web app build finished; gateway will serve updated assets from web/dist.")
    return True