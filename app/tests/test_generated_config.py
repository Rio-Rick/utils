"""Keep shipped configuration files and their documentation in sync with schemas."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_generated_configuration_is_up_to_date() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/gen_config.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
