from pathlib import Path
import shutil

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def workflows_dir(tmp_path):
    target = tmp_path / "workflows"
    shutil.copytree(ROOT / "workflows" / "upstream_examples", target)
    return target
