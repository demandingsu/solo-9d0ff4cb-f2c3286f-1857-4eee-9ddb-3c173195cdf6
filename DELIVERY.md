# 交付说明（DELIVERY）

本次迭代在原有「口述影像补录排期」服务上，补齐了**解说原音 WAV 上传 / 下载**
与**混音师交接包（ZIP + 清单）发布**闭环。下面按任务条目逐条对照，并如实记录
验证情况与余项。原 v1 能力（排期 DP、碰撞原子流程等）保持不变，102 个旧测试
全部继续通过。

---

## 一、需求逐条对照（实际实现）

| 任务要求 | 实现与入口 |
| --- | --- |
| 给混音师一个下载解说原音的入口 | 固定地址 **`GET /films/{id}/handoff/download`**：返回最近一次成功发布的交接 ZIP；另有 `.zip` 形态 `GET /films/{id}/handoff.zip`、`/handoff/latest/download`、`/handoff-package/download`、`/mixer/films/{id}/handoff.zip`。单段原音：`GET /segments/{sid}/recording/wav`（别名 `/segments/{sid}/wav`、`/recordings/{sid}/wav`）。`/demo/handoff-seed` 发布一个现成包，/docs 可直接下载 |
| 提交实录时可附 PCM WAV | `POST /segments/{sid}/recording` 同一端点兼容 **JSON**（v1 老调用不破）与 **multipart/form-data**（区间字段 + 文件）；/docs 另有带文件选择器的 `POST /segments/{sid}/recording/upload`。文件字段名兼容 `wav/file/audio/wav_file/recording_wav/...`，并对“任意唯一文件 part”兜底；JSON 也支持 `wav_base64` |
| 文件时长须与实录一致 | `app/wavutil.py` 用标准库 `wave` 解析，时长 `nframes/framerate` 必须等于 `end-start`（容差 0.1s）；不符 → `422 wav_duration_mismatch`（带期望/实际秒数）。非 PCM / 损坏 → `422 invalid_wav` / `unsupported_wav_format`；另写了 RIFF 兜底解析，兼容 `WAVE_FORMAT_EXTENSIBLE` PCM |
| 锁定仍按现有排期 | 判定逻辑一字未放宽：提交区间必须与当前 `scheduled_start/end` 逐秒相等才 `locked`，否则 `409 interval_mismatch`；未排期 `409 segment_not_scheduled`。旧测试全绿 |
| 校验失败时保留原实录和文件 | 所有 WAV 解析/时长校验都在任何 `UPDATE` 与文件替换**之前**完成；WAV 按 SHA-256 内容寻址写入 `media/wavs/`，旧文件永不被覆盖。区间不符、WAV 损坏、时长不符均不改 DB、不动旧指针，旧 WAV 仍可字节一致下载（有专门测试） |
| 同时段重交但未附新 WAV，不能沿用旧文件 | 每次成功提交 `recording_revision+1`，并在同一条 UPDATE 中把 `wav_relpath/wav_sha256/wav_duration/...` 显式写为本次值；本次无文件则全部置 NULL。即使 `[start,end]` 与上次逐秒相同，`GET .../recording/wav` 也变为 `404 wav_not_attached`。旧哈希 blob 保留在磁盘仅供审计，不再被任何当前 take 引用 |
| 发布时每段都须有 locked 实录 + 本次实录 WAV，缺哪段报哪段 | `handoff.evaluate_handoff` 按剧情顺序逐段检查；`POST /films/{id}/handoff-packages` / `.../selections` 在不完整时返回 `409 handoff_incomplete`，`detail.missing[]`（同时展开到响应顶层 `missing`）给出每段 `segment_id/order_index/missing`，代码含 `locked_recording`、`recording_wav`、`wav_file_missing`，并附中文 `missing_zh`；`message` 直接写“第 N 段(id=..) 缺少 …” |
| ZIP 放各段 WAV + 按剧情顺序列文件名和片中起止秒的清单 | ZIP 内：`NN_seg<id>_<start>-<end>.wav`（顺序前缀，唯一、ASCII），以及 `manifest.csv`（utf-8-sig，Excel 不乱码）、`manifest.json`、`MANIFEST.txt`（中文表）。三份清单都按 `order_index` 排序，含 `filename/start_sec/end_sec`（另给同义 `start/end`、`duration_sec`、`sha256`） |
| 打包期间补标对白、提交实录仍能生效 | 两阶段：选定事务提交并关闭后才打包；`build_package_zip` **不拿连接/不开事务**。其它请求用独立短事务 + SQLite WAL 正常写入。测试用打包钩子在“ZIP 组装中”开第二个连接成功追加对白/重交实录；真实 uvicorn + `AD_HANDOFF_BUILD_DELAY_SEC=3` 实测：打包耗时 3.08s 期间，对白 POST 0.01s 返回 200 |
| 选定后解说清单/所用实录/WAV 有变则退回本次发布 | 选定瞬间计算规范化材料 SHA-256（段 id/顺序/窗口/时长、排期、`record_status`、实录区间、WAV 哈希/时长/大小、片长）；`POST /handoff-packages/{pid}/publish` 在新事务重算，不一致或当前不再完整 → 包置 `rejected`、返回 `409 selection_changed`，`changes[]` 区分 `narration_list/order_index/segment_definition/schedule/recording/wav`。一步发布接口内部走同一套“选定→打包→复核” |
| 发布失败仍能下载上次成功包 | 只有复核通过才把临时 ZIP 原子 `os.replace` 为不可变正式文件 `handoff_f<film>_n<no>_<sha12>.zip` 并置 `ready`；`selected/rejected` 包没有 ZIP 或保留临时文件，“最近成功包”查询只认 `status='ready'`。冲突后固定入口字节不变（有测试与实测） |
| 用现有 Docker Compose 启动，在 /docs 演示交接 | 沿用原 `docker-compose.yml`（同端口 8000、同命名卷），仅新增 `AD_MEDIA_DIR=/data/media`；Dockerfile 建 `/data/media/{wavs,packages}`，`requirements.txt` 增加 `python-multipart==0.0.34`。/docs 分组含 `handoff / mixer / recording / demo`，关键接口有中文 summary、OpenAPI 示例与 multipart 请求体；`POST /demo/handoff-seed` 一键给出可下载包与分步 walkthrough |

额外做的兼容/健壮性：

- 路径别名较多，方便对接：`/films/{id}/handoff`(GET/POST)、`/handoff-package(s)`、
  `/handoff/selections|select`、`/handoff-packages/{id}/publish|finalize`、
  `/handoff/packages/{id}/download`、`/api`、`/api/v1` 前缀同样挂载。
- `GET /films/{id}` 增加 `handoff` 摘要（可否发布、缺料、最近成功包、混音 URL）。
- v1 旧 SQLite 库平滑升级：启动时 `PRAGMA table_info` + `ALTER TABLE ADD COLUMN`
  补 WAV/revision 列，并 `CREATE TABLE IF NOT EXISTS handoff_packages`（有迁移测试）。
- `/health` 增加媒体目录可写性检查。

---

## 二、主要实现位置

```
app/wavutil.py   新增：PCM WAV 解析/时长校验、EXTENSIBLE 兜底、演示提示音
app/media.py     新增：MediaStore（SHA-256 内容寻址 WAV、不可变包、路径约束）
app/handoff.py   新增：完整性评估、材料指纹、选定快照、变化对比、ZIP+清单、转正/退回、视图
app/services.py  改动：submit_recording 支持 wav_*（先校验后写、take 语义）；
                 新增 get_current_wav_file；film_detail 加 handoff 摘要
app/db.py        改动：segments 加 7 个 wav/revision 列；handoff_packages 表；_migrate
app/main.py      改动：JSON/multipart 双模式解析、录音/WAV 下载、全套 handoff 路由、
                 媒体目录初始化、错误 extra 同时展开到响应顶层
app/demo.py      改动：经典 demo 锁定段带演示 WAV；新增 seed_handoff_demo
tests/test_handoff.py  新增 20 个用例
```

数据模型要点：当前 WAV 指针直接放在 `segments`（`wav_sha256/wav_relpath/
wav_duration_sec/wav_size_bytes/wav_filename/wav_updated_at` +
`recording_revision`）；`handoff_packages` 保存每次尝试的
`status(selected/ready/rejected)`、指纹、选定快照 JSON、清单 JSON、错误/变化
JSON 与正式 ZIP 的路径/哈希/大小。

---

## 三、验证情况（实际执行）

环境：沙箱 Python 3.11.2；先修复了系统无 pip 的问题（`get-pip.py` +
`--without-pip` venv），在 `/workspace/.venv` 安装
`requirements-dev.txt` 与 `python-multipart`。

### 1. 自动化测试

```
pytest
# 123 passed
```

- 原 `tests/test_scheduler.py` + `tests/test_api_flow.py`：**102 passed**，
  证明排期 DP、原子回滚、状态口径、v1 JSON 录音接口均无回归。
- 新增 `tests/test_handoff.py`：**21 passed**，覆盖：
  - multipart / 显式 upload 端点 / 常见别名字段 / JSON base64 / query 兜底；
  - WAV 锁定、下载字节一致；时长不符、坏 WAV、区间不符三类失败后旧实录+旧 WAV 保留；
  - R4 同时段无 WAV 重交 → 旧关联解除、下载 404、revision 递增；
  - 撞对白后旧 WAV 保留、重锁不带 WAV 时解除；
  - 缺料报告逐段、空片拒绝；
  - ZIP 内 WAV 字节、`manifest.json/csv/MANIFEST.txt` 的顺序与起止秒；
  - 两阶段选择/发布、重复发布幂等；
  - WAV 变化、撞对白、无 WAV 重交三种 `selection_changed` 及变化项；
  - 冲突后固定入口仍是上一个 ready 包；
  - **打包期间并发写入**（钩子内独立事务：无害对白→发布仍成功；撞对白/重交实录
    →写入生效但发布退回）；
  - 混音入口未发布时 404；`/demo/handoff-seed`；`/api/v1`；
  - EXTENSIBLE PCM 兼容；顶层集合/单数别名；v1 旧库 ALTER 迁移。

### 2. 真实进程 + HTTP 实测（非 TestClient）

用 `.venv/bin/uvicorn app.main:app --port 8123` 起真实服务，并跑了
`/tmp/e2e/run_checks.py`（httpx + 真实 socket），结果 **OVERALL: ALL PASS**，
关键观测：

- `/docs` 200；`/openapi.json` 的录音端点同时声明
  `application/json` 与 `multipart/form-data`；
- `POST /demo/handoff-seed` → 下载 ZIP，含
  `01_seg1_0-5.wav … 04_seg4_38-43.wav` 与三份清单；
- curl `-F start=0 -F end=3 -F file=@t3.wav` 主录音端点锁定且
  `wav_attached=true`，下载 WAV 与源文件 `cmp` 字节一致；
- 时长不符 422 / 垃圾 WAV 422 / 区间不符 409 后，旧 WAV 仍字节一致；
- 同时段 JSON 重交不带 WAV → `has_wav=false`、下载 404；
- 缺料 `missing` 精确到段与缺失项；
- 选定后换 WAV → 409 `selection_changed`，固定入口字节仍是旧 ZIP；
- **真实并发**：`AD_HANDOFF_BUILD_DELAY_SEC=3` 时，一步发布耗时 3.08s，
  期间补标对白请求 **0.01s 返回 200**；无害对白不改变指纹、发布 200；
  撞对白写入 200 但发布 409，且“上次成功包”仍可下载。

另用全新 venv（`/tmp/freshvenv`）实际 `pip install -r requirements.txt`
成功，并以 `uvicorn app.main:app` 启动、`/health` 200、demo seed 可发布、
空片下载正确返回 404，模拟了镜像内依赖安装与启动步骤。

### 3. Docker / Compose

- `docker-compose.yml` 已用 PyYAML 解析核对：服务名、`8000:8000`、
  环境变量（含 `AD_MEDIA_DIR=/data/media`）、命名卷 `ad-scheduler-data:/data`、
  healthcheck 均在。
- Dockerfile 已加 `AD_MEDIA_DIR` 环境变量并预建
  `/data/media/wavs|packages`（镜像内 `/data` 已 `chown appuser`，命名卷首次
  挂载会继承目录属主）。
- `requirements.txt` 已含 `python-multipart==0.0.34`（文件上传必需）。

---

## 四、余项 / 如实说明

1. **本沙箱没有 docker CLI / daemon**（`command -v docker` 为空，也无
   podman/buildah/nerdctl 与 `/var/run/docker.sock`），因此
   `docker compose up --build` 没能在本机真正执行。已做到：compose YAML 解析
   通过、全新 venv 按 requirements 实装成功、用等价 uvicorn 命令真实启动并跑通
   全部关键 HTTP 场景。首次在有 Docker 的机器上建议仍执行一次
   `docker compose up --build` 确认基础镜像拉取与构建。
2. 没有做用户认证/权限与多租户（延续“单一编辑部内部工具”假设）；任何能访问
   端口的人都能发布/下载。
3. WAV 采用内容哈希落盘且旧 take blob 不主动删除（便于审计与“旧包不可变”），
   长期运行需要配套清理策略；交接 ZIP 同样全部保留。
4. 上传大小没有在应用层设硬上限（依赖反向代理/平台限制更合适）；当前规模
   （≤20 段、片长 ≤600s、PCM）内存/磁盘压力可控，上传字节会读入内存做校验。
5. 没有引入 Alembic：schema 变更用幂等 `CREATE TABLE IF NOT EXISTS` +
   启动时 `ALTER TABLE ADD COLUMN` 覆盖 v1→v2；后续更复杂迁移建议上 Alembic。
6. `/docs` 的 Swagger UI 静态资源仍走 FastAPI 默认 CDN，完全离线浏览器环境
   可能需要自托管资源（OpenAPI/接口本身不依赖 CDN）。
7. 为兼容性加了较多路径别名；主路径以 README 第 5 节 API 表为准。
8. 按环境约定**未替用户创建 git commit**；所有改动都在工作区
   （`.venv/`、临时数据目录已在 `.gitignore` 覆盖 `data/`、`*.db*`、`.venv/`）。

---

## 五、本地复现命令

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt   # 已通过 -r requirements.txt 带上 python-multipart
pytest                                  # 123 passed

uvicorn app.main:app --port 8000
# 浏览器开 http://127.0.0.1:8000/docs
#   1) POST /demo/handoff-seed -> 用 GET /films/{id}/handoff/download 下载
#   2) 其余 walkthrough 见该接口返回的 docs_walkthrough

# 想肉眼验证“打包期间可并发写入”：
AD_HANDOFF_BUILD_DELAY_SEC=3 uvicorn app.main:app --port 8000
# 对 ready 片 POST /films/{id}/handoff-packages（约 3s），
# 另一个终端立刻 POST /films/{id}/dialogues，应秒回 200。
```
