"""PrismPic Desktop (棱镜图库) — Windows entry point."""
from __future__ import annotations

import multiprocessing
import sys


def main() -> int:
    multiprocessing.freeze_support()
    from jmdownloader.app import main as run_app

    return run_app()


if __name__ == "__main__":
    raise SystemExit(main())
