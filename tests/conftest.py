"""pytest 全局配置：在导入 app 之前固定默认 DB 路径到临时目录。"""

import os
import tempfile

os.environ.setdefault(
    "AD_DB_PATH", os.path.join(tempfile.gettempdir(), "ad_pytest_app.db")
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    db = tmp_path / "test_ad.db"
    app = create_app(str(db), str(tmp_path / "media"))
    with TestClient(app) as c:
        yield c
