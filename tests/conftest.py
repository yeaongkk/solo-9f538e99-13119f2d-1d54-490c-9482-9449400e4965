"""pytest 公共夹具：确保演练数据已生成。"""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session", autouse=True)
def ensure_data() -> None:
    data_dir = ROOT / "data"
    if not (data_dir / "dim_store_shard_0.csv").exists():
        subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "generate_data.py")],
            check=True, cwd=str(ROOT),
        )
