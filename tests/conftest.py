"""共享测试夹具：只使用本地文件，不依赖外部接口。"""

from __future__ import annotations

from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture
def default_config_path() -> Path:
    return PROJECT_ROOT / "configs" / "default.yaml"


@pytest.fixture
def fixture_dir() -> Path:
    return FIXTURE_DIR
