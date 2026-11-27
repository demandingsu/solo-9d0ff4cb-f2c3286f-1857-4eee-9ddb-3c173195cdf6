# 口述影像补录排期 + 解说原音交接服务（FastAPI + SQLite + Docker Compose）

短片补标对白后，口述影像编辑需要知道**哪些已录解说撞了新对白、必须重录**，
并为**未录段 + 待补录段**重新排出尽可能多的合法时段。录音师提交实录时可附
**PCM WAV 原音**；全部段落锁定且 WAV 齐全后，编辑可发布**交接 ZIP**
（各段 WAV + 按剧情顺序的清单），混音师通过固定入口下载“上一次成功发布的包”。
本服务把「对白表、录音锁定状态、WAV 关联、排期、交接包」放在同一个
SQLite 事务口径下维护，并提供 `/docs` Swagger 页面直接演示完整流程。

---

## 1. 快速开始

### 方式 A：Docker Compose（推荐）

```bash
docker compose up --build
```

启动后：

- Swagger 文档（可直接 Try it out 演示对白补标、上传 WAV、发布交接包）：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/health>
- SQLite 数据与媒体文件保存在命名卷 `ad-scheduler-data`：
  - 数据库 `/data/ad_scheduler.db`
  - WAV `/data/media/wavs/`、交接 ZIP `/data/media/packages/`，重启不丢。

### 方式 B：本地 Python 运行

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
# 打开 http://127.0.0.1:8000/docs
```

运行自测：

```bash
pip install -r requirements-dev.txt   # 或直接 pip install pytest==9.2.0 httpx==0.29.0
pytest
```

---

## 1b. 在 /docs 里 30 秒演示“解说原音交接”

最快路径：

1. 调 `POST /demo/handoff-seed`（默认 `publish=true`）。服务会建好一部
   60 秒、4 段解说的短片：全部按排期锁定、每段附一个时长严格匹配的演示
   PCM WAV，并**已成功发布 1 个交接 ZIP**。
2. 在返回里找到 `mixer_entry.stable_download`，或直接调
   `GET /films/{film_id}/handoff/download`（等价 `.zip` 地址
   `GET /films/{film_id}/handoff.zip`）下载。
3. 解压可见：
   - `01_seg1_0-5.wav`、`02_seg2_8-14.wav` …（文件名自带顺序与片中区间）；
   - `manifest.csv` / `manifest.json` / `MANIFEST.txt`：同一份按剧情顺序的
     清单，列出每个文件名与片中开始/结束秒（半开 `[start_sec,end_sec)`）。
4. 录音师上传自己的 WAV：用
   `POST /segments/{segment_id}/recording/upload`（Swagger 有文件选择器），
   填 `recorded_start/end` 并选择 PCM `.wav`。
5. 看“缺哪段报哪段”：对一部未完成的片子调
   `POST /films/{film_id}/handoff-packages`，返回 `409 handoff_incomplete`，
   `missing[]` 逐段给出 `locked_recording` / `recording_wav`。
6. 看乐观退回：先 `POST /films/{id}/handoff/selections` 选定材料，再去改
   实录 / WAV / 对白，最后 `POST /handoff-packages/{package_id}/publish`
   → `409 selection_changed`，`changes[]` 指出是哪段的 `recording/wav/...`
   变化；此时再调混音师固定下载地址，拿到的仍是**上一次成功发布的 ZIP**。

也可以用 curl 手工走：

```bash
# 一键造“可下载的交接包”
curl -X POST http://localhost:8000/demo/handoff-seed
curl -OJ http://localhost:8000/films/1/handoff/download

# multipart 提交实录 + WAV（字段 start/end + wav 文件；file/audio 等字段名也行）
curl -X POST http://localhost:8000/segments/1/recording \
  -F 'start=0' -F 'end=5' -F 'wav=@take1.wav;type=audio/wav'

# 单段当前实录 WAV 下载（混音师/录音师核对用）
curl -OJ http://localhost:8000/segments/1/recording/wav
```

---

## 2. 在 /docs 里 30 秒演示“对白补标”

1. 打开 `POST /demo/seed`，点 **Try it out → Execute**。
   服务会建好一部 120 秒短片，返回：
   - 初始排期与锁定结果；
   - 补标对白 `[22,27)` 后的完整状态；
   - `film_id` 与后续可直接调用的接口。
2. 调 `GET /films/{film_id}` 查看每一段的时段与状态：
   - 段 1：`locked`，`[0,6)` 不撞新对白，原位保留；
   - 段 2：`rerecord`，新排期 `[27,35)`，`original_start/end = 20/28` 保留原时段；
   - 段 3、4：`scheduled`，原定起点 `40 / 70` 被保住；
   - 段 5：`unscheduled`（窗口长度不足）。
3. 调 `GET /films/{film_id}/rerecord-queue`：这就是编辑要的**补录名单**。
4. 调 `POST /segments/{segment_id}/recording`：
   - 提交 `{"start": 20, "end": 28}`（旧时段）→ **409 `interval_mismatch`**，不能锁定；
   - 提交 `{"start": 27, "end": 35}`（与当前排期完全一致）→ **200 锁定**，补录队列清空。

也可以不用一键 demo，按下面顺序手工走：

```bash
# 1) 建片（≤600 秒）
curl -X POST localhost:8000/films -H 'Content-Type: application/json' \
  -d '{"title":"示例","duration":120}'

# 2) 提交对白 + 最多 20 段解说（立即排期）
curl -X POST localhost:8000/films/1/intake -H 'Content-Type: application/json' \
  -d @docs/intake.example.json

# 3) 实录与现排期完全一致才锁定
curl -X POST localhost:8000/segments/1/recording -H 'Content-Type: application/json' \
  -d '{"recorded_start":0,"recorded_end":6}'

# 4) 补标 / 整表更新对白（碰撞判定 + 状态 + 重排同一事务生效）
curl -X PUT localhost:8000/films/1/dialogues -H 'Content-Type: application/json' \
  -d @docs/dialogues.example.json

# 5) 查询排期与补录队列
curl localhost:8000/films/1/schedule
curl localhost:8000/films/1/rerecord-queue
```

---

## 3. 领域规则（实现口径）

### 时间与区间

- 全部为**整秒**；小数秒（如 `12.5`）、布尔值会被 422 拒绝；整数值浮点 / 整数字符串会归一化。
- 区间采用半开区间 `[start, end)`。
- **严格重叠才算“撞”**：`max(start1,start2) < min(end1,end2)`；
  `[a,b)` 与 `[b,c)` 首尾相接是允许的（“首尾可相接”）。

### 输入限制

- 短片时长 `1..600` 秒（10 分钟）。
- 每部片最多 `20` 段解说（整表替换与追加都校验总数）。
- 对白要求 `0 <= start < end <= duration`；窗口要求
  `0 <= window_start < window_end <= duration`，时长 `>= 1`。
- 窗口长度装不下时长的段不会被拒绝，而是正常参与最大化排期并得到
  `unscheduled` + `unschedule_reason = window_too_short`（查询可见未排状态）。

### 录音锁定

- 只有提交的实录区间与该段**当前排期逐秒相等**，才置为 `locked`。
- 不一致返回 `409 interval_mismatch`（响应里带 `expected` / `actual`），状态不变。
- 当前没有有效排期时返回 `409 segment_not_scheduled`。

### 实录 WAV（解说原音）

- `POST /segments/{id}/recording` 同时支持：
  - `application/json`（v1 形态，仅区间；也支持 `wav_base64` 字段）；
  - `multipart/form-data`：区间字段 + 可选 WAV 文件
    （文件字段名兼容 `wav/file/audio/wav_file/...`，也接受任意唯一文件 part）；
  - 区间字段还可放在 query string。
  - 纯表单 / Swagger 文件选择器入口：`POST /segments/{id}/recording/upload`。
  - 也支持 raw body 直传 WAV：`PUT/POST /segments/{id}/recording/wav`
    （无区间参数时取当前排期）或 `POST /segments/{id}/wav?start=&end=`。
- WAV 必须是**未压缩 PCM WAV**（标准 PCM 与 `WAVE_FORMAT_EXTENSIBLE` PCM
  都能识别）；无法解析 → `422 invalid_wav`，压缩格式 →
  `422 unsupported_wav_format`。
- WAV 时长 `nframes/framerate` 必须等于实录秒数 `end-start`
  （容差 0.1s），否则 `422 wav_duration_mismatch`，响应带
  `expected_duration_seconds / actual_duration_seconds`。
- **任何校验失败都发生在写库 / 替换文件指针之前**：原实录区间、锁定状态、
  原 WAV 关联与文件全部保留（有端到端测试）。
- **每次成功提交都是一次新的 take**（`recording_revision + 1`）。本次没附
  新 WAV 时，当前 take 的 `wav_*` 指针显式清空 —— 即使新旧区间逐秒相同，
  也**不会沿用上一 take 的文件**。旧内容哈希文件仍在存储里（不可变、可审计），
  但不再是该段“当前实录的 WAV”，`GET /segments/{id}/recording/wav` 返回
  `404 wav_not_attached`。
- 撞对白进入 `pending_rerecord` 时不清 WAV：旧实录与旧文件继续保留可下载，
  直到下一次成功提交产生新 take。

### 交接包（编辑发布 / 混音师下载）

- 发布前完整性：**每一段**都必须同时满足
  ① `record_status=locked` 且有实录区间；② 当前 take 挂着可读取的 WAV。
  不满足时 `409 handoff_incomplete`，`missing[]` 按剧情顺序逐段列出
  `segment_id / order_index / missing`（`locked_recording`、
  `recording_wav`、`wav_file_missing`）与中文原因，`message` 直接点名段号。
- 两阶段 + 乐观并发：
  1. `POST /films/{id}/handoff/selections`（或直接一步
     `POST /films/{id}/handoff-packages`）做完整性校验、计算材料指纹并固化
     选定快照（每段区间、WAV SHA-256、CAS 路径、ZIP 内文件名）；
  2. ZIP 打包**不持有数据库事务**，期间补标对白、提交实录都能立即提交生效；
  3. `POST /handoff-packages/{pid}/publish` 重算指纹：若选定后
     **解说清单（段集合/顺序/窗口/时长）、所用实录（锁定状态/实录区间/排期）
     或 WAV（哈希/时长/大小）**有任何变化，本次发布置为 `rejected` 并返回
     `409 selection_changed`，`changes[]` 逐段说明变化类别。
- 成功包状态为 `ready`，ZIP 以不可变文件名
  `handoff_f<film>_n<no>_<sha12>.zip` 保存；失败 / 退回都不会改动上一个
  `ready` 包，因此混音师的固定入口
  **`GET /films/{id}/handoff/download`**（别名 `/handoff.zip`、
  `/handoff/latest/download`、`/handoff-package/download`、
  `/mixer/films/{id}/handoff.zip`）始终能下载“最近一次成功发布的包”；
  从未成功发布时为 `404 no_published_handoff`。
- ZIP 内容：各段当前 WAV（命名 `NN_seg<id>_<start>-<end>.wav`，剧情顺序
  前缀）+ `manifest.csv`（带 BOM，Excel 友好）+ `manifest.json` +
  `MANIFEST.txt`（中文表）。清单按剧情顺序给出 `filename` 与片中
  `start_sec/end_sec`（并附同义 `start/end`、时长、SHA-256）。
- 可观测：`GET /films/{id}/handoff` 总览、
  `GET /films/{id}/handoff-packages` 历史、
  `GET /handoff-packages/{pid}` 详情（含 `manifest / error / changes`）、
  `GET /handoff-packages/{pid}/download` 按 ID 下载不可变包。
- 可选环境变量 `AD_HANDOFF_BUILD_DELAY_SEC`（默认 0）用于在打包中注入延迟，
  方便人工观察“打包期间并发写入不被阻塞”。

### 对白更新时的碰撞处理

`PUT /films/{id}/dialogues`（整表替换）或 `POST /films/{id}/dialogues`
（追加补标，单个对象或批量均可）在**同一事务**内完成：

1. 写入新对白表；
2. 对每个 `locked` 已录段，用其实录区间检查是否撞新对白：
   - 不撞 → 保持 `locked`，时间不动，重排时作为**固定段**（同时是顺序边界与时间阻挡）；
   - 相撞 → `record_status = pending_rerecord`，并把原时段写入
     `original_start/original_end` 永久保留到补录重新锁定；
3. 对所有 `unrecorded` 与 `pending_rerecord` 段重新排期；
4. 写一条 `schedule_runs` 审计记录，然后一起 COMMIT；任一步抛错则整体 ROLLBACK。

### 排期目标与算法

约束：按剧情顺序；完整落在各自窗口；段间不重叠（可首尾相接）；
避开对白；同时不能越过原位保留的固定已录段的先后顺序。

目标按优先级：

1. **排进尽量多的段**（未录 + 待补录；固定段不计入优化数量，它们恒在）；
2. 数量相同的方案中，**保住最多原定起点**：
   - 待补录段取保留的 `original_start`；
   - 普通未录段取当前（上一版）排期起点；
   - 从未排过的段没有原定起点，不贡献保住数；
3. 仍相同则取“起点之和最小”的方案（整体尽量靠前、结果确定；规范未规定第三优先级）。

实现见 `app/scheduler.py`：先枚举每段避开对白的全部整数可行起点，
再用 `(段 i, 末段结束时刻 e)` 前向 DP + 前缀最优转移精确求解，复杂度 `O(n·T)`
（`n ≤ 20, T ≤ 600`，实测最坏碎片场景约 0.1 秒）。测试中有 80 组随机小实例
与穷举 oracle 对照最优目标值。

---

## 4. 状态字段怎么读

`GET /films/{id}` 的每个 segment 同时给出正交状态与组合状态，避免歧义：

| 字段 | 含义 |
| --- | --- |
| `scheduled_start/end` / `start` / `end` | 当前有效排期；未排时为 `null` |
| `original_start/end` | 撞对白后保留的原时段（仅待补录段） |
| `recorded_start/end` | 已锁定那版实录时段 |
| `record_status` | `unrecorded` / `locked` / `pending_rerecord` |
| `schedule_status` | `scheduled` / `unscheduled` |
| `status` | 组合状态：`scheduled` / `unscheduled` / `locked` / `rerecord` / `rerecord_unscheduled` |
| `status_zh` | 中文状态（如“待补录·未排期”） |
| `is_scheduled` / `needs_rerecord` / `locked` | 便捷布尔位 |
| `unschedule_reason` | `window_too_short` / `no_free_slot_before_dialogue` / `skipped_to_fit_more_segments` |

`GET /films/{id}/schedule` 额外给出 `scheduled`、`unscheduled`、
`rerecord_queue`、统计 `stats` 与 `last_run`。

---

## 5. API 一览

| 方法 & 路径 | 说明 |
| --- | --- |
| `POST /films` | 建短片（`duration ≤ 600`） |
| `GET /films` / `GET /films/{id}` | 列表 / 全量详情 |
| `PATCH /films/{id}` | 改标题 |
| `POST /films/{id}/intake` | 一次提交对白 + 解说并排期 |
| `GET/PUT /films/{id}/dialogues` | 查 / 整表替换对白（触发原子碰撞判定 + 重排） |
| `POST /films/{id}/dialogues` | 追加补标对白（单对象 / `{dialogues:[]}` / 裸数组均可） |
| `GET/PUT/POST /films/{id}/segments` | 查 / 整表替换 / 追加解说 |
| `GET /segments/{sid}` | 单段详情 |
| `POST /segments/{sid}/recording` | 提交实录（JSON 或 multipart 附 PCM WAV），与现排期逐秒一致才锁定 |
| `POST /segments/{sid}/recording/upload` | 同上的纯 multipart 表单版（/docs 文件选择器） |
| `GET /segments/{sid}/recording/wav` | **下载该段当前实录 WAV**（混音师单段入口；别名 `/segments/{sid}/wav`） |
| `POST /segments/{sid}/lock` | recording 的别名（同样支持 multipart） |
| `POST /films/{id}/handoff/selections` | 选定材料：逐段校验 locked+WAV，生成指纹快照（发布第一步） |
| `POST /handoff-packages/{pid}/publish` | 打包 ZIP+清单并复核指纹；材料生变则 409 退回 |
| `POST /films/{id}/handoff-packages` | **一步发布交接包**（别名 `POST /films/{id}/handoff`、`/handoff-package`；顶层 `POST /handoff-packages` 带 `film_id` 亦可） |
| `GET /films/{id}/handoff` | 交接总览：可否发布 / 缺料名单 / 最近成功包 |
| `GET /films/{id}/handoff-packages` | 发布尝试历史（selected/ready/rejected） |
| `GET /films/{id}/handoff/latest` | 最近一次成功发布的包元数据 |
| `GET /films/{id}/handoff/download` | **★ 混音师固定入口：下载上次成功发布的 ZIP**（别名 `/handoff.zip` 等） |
| `GET /handoff-packages/{pid}` / `download` | 包详情（清单/退回原因/变化项）/ 按 ID 下载不可变 ZIP |
| `POST /demo/handoff-seed` | **一键生成 4 段全锁定+WAV 齐全+已发布包的交接演示** |
| `GET /films/{id}/schedule` | 排期视图（已排 / 未排 / 补录队列 + 最近一次运行） |
| `POST /films/{id}/schedule/run` | 手动重排（幂等）；别名 `/reschedule` |
| `GET /films/{id}/rerecord-queue` | **补录名单** |
| `POST /demo/seed` | 一键生成对白补标演示场景 |
| `GET /health` | 健康检查（含 SQLite 连通性） |

同一套路由也挂在 `/api` 与 `/api/v1` 前缀下（不在 `/docs` 重复展示）。
输入字段兼容常见别名：`duration/length/duration_seconds`、
`order/order_index/index`、`window:[start,end]`、`start/end` 等。

---

## 6. 配置

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AD_DB_PATH` | `data/ad_scheduler.db` | SQLite 文件路径；Compose 中为 `/data/ad_scheduler.db` |
| `AD_MEDIA_DIR` | 与 DB 同级的 `media/` | WAV 与交接 ZIP 存储根目录；Compose 中为 `/data/media` |
| `AD_HANDOFF_BUILD_DELAY_SEC` | `0` | 仅演示/测试：ZIP 打包中插入指定秒数延迟，用于观察并发写入 |
| `PORT` | `8000` | 容器启动端口 |

---

## 7. 目录结构

```
app/
  main.py        # FastAPI 路由 / JSON+multipart 双模式录音入口 / OpenAPI 示例 / 异常处理 / CORS
  schemas.py     # Pydantic 模型、整秒校验、字段别名兼容、交接包请求模型
  services.py    # 事务脚本：录入、碰撞、锁定+WAV、重排、查询视图
  handoff.py     # 交接完整性、材料指纹、选定快照、ZIP+三格式清单、乐观退回
  wavutil.py     # 标准库 PCM WAV 校验（含 EXTENSIBLE PCM 兜底）与演示提示音生成
  media.py       # 内容哈希 WAV 存储 + 不可变交接 ZIP 归档
  scheduler.py   # 纯函数排期 DP（无框架依赖，可独立单测）
  db.py          # SQLite 建表/旧库 ALTER 迁移、连接、行映射、事务上下文
  demo.py        # /demo/seed 与 /demo/handoff-seed 演示场景
tests/
  test_scheduler.py  # 规则单测 + 80 组穷举 oracle
  test_api_flow.py   # v1 HTTP + SQLite 端到端与原子性测试
  test_handoff.py    # WAV 校验/保留、R4、缺料报告、ZIP 清单、乐观退回、打包并发、迁移
Dockerfile
docker-compose.yml
requirements.txt / requirements-dev.txt
```
