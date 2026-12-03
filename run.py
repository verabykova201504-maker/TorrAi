"""Entry point: python run.py"""
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from torr_ai.ui.app import main

if __name__ == "__main__":
    raise SystemExit(main())
