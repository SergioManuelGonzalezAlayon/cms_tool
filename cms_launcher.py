"""Entry point for the checkout-bound CMS Client command."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys


REPOSITORY_ROOT = Path(__file__).resolve().parent


def main() -> int:
    """Run CMS Client using the checkout's locked project environment."""

    return subprocess.run(
        [
            "uv",
            "run",
            "--locked",
            "--project",
            str(REPOSITORY_ROOT),
            "python",
            str(REPOSITORY_ROOT / "cms_client.py"),
            *sys.argv[1:],
        ],
        cwd=REPOSITORY_ROOT,
        check=False,
    ).returncode
