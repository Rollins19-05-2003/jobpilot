"""Vercel entrypoint.

Vercel's Python runtime builds the whole FastAPI app into one function and
routes every request to it, so this file only has to expose `app`. The real
application lives in app/main.py and is unchanged — nothing here is
Vercel-specific beyond the import path.
"""
import sys
from pathlib import Path

# The function's working directory is this file's parent, not the project
# root, so app/ is not importable without help.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import app  # noqa: E402

__all__ = ["app"]
