"""pytest 全局配置：在导入 app 之前固定默认 DB 路径到临时目录。"""

import os
import tempfile

os.environ.setdefault(
    "AD_DB_PATH", os.path.join(tempfile.gettempdir(), "ad_pytest_app.db")
)
