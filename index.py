"""Vercel entry point (see server/app/cloud.py). For a laptop, use server/run.py."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "server"))

from app.cloud import app  # noqa: E402,F401
