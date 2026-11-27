# 交付说明（DELIVERY）

任务：短片补标对白后，让口述影像编辑知道哪些解说要重录；FastAPI + SQLite
实现补录排期，Docker Compose 启动，`/docs` 可演示对白补标。

## 一、做成了什么（对照需求）

| 需求 | 实现位置 / 说明 |
| --- | --- |
| 录入 ≤10 分钟短片 | `POST /films`，`duration` 限制 `1..600` 整秒，超出 422 |
| 提交对白时段 | `POST /films/{id}/intake`、`PUT/POST /films/{id}/dialogues`；要求 `0≤start<end≤duration` |
| 按剧情排列、最多 20 段解说 | `order_index` 或数组顺序；替换/追加/intake 三个入口都校验总数 ≤20，超出 422 |
| 每段可播窗口 + 时长，整秒 | `SegmentIn`；自定义整秒校验拒绝 `12.5`、布尔；兼容整数值浮点/数字字符串 |
| 实录时段与现排期一致才可锁定 | `POST /segments/{id}/recording`：逐秒相等才 `locked`；不一致 409 且状态不变；未排期 409 |
| 更新对白表：未撞已录段原位保留 | 碰撞扫描只针对 `locked` 段；不撞则保持 locked，重排时作为固定段（时间与顺序边界） |
| 撞到的标待补录并保留原时段 | `record_status=pending_rerecord`，原时段写入 `original_start/end`，在重新锁定前一直保留 |
| 为未录 + 待补录段重排 | 每次对白更新/段表变更/手动 `POST .../schedule/run` 都重算全部可排段 |
| 按剧情顺序、落在窗口、彼此错开、避开对白、首尾可接 | `app/scheduler.py` 精确 DP；区间半开 `[s,e)`，严格重叠才算撞，`e==s` 允许 |
| 先排尽量多；同数保最多原定起点 | DP 目标 `(数量, 保住原定起点数, -起点和)` 字典序最大化；待补录取 `original_start`，未录取当前 `scheduled_start` |
| 对白、录音状态、排期一起生效 | 同一 SQLite 连接/事务：对白写入→碰撞改状态→重排落库→写 `schedule_runs` 审计，成功统一 COMMIT，`DomainError` 整体 ROLLBACK（有回滚测试） |
| 查询可见各段时段、未排/待补录状态 | `GET /films/{id}`、`/segments`、`/schedule`、`/rerecord-queue`；同时给组合 `status`、正交 `record_status/schedule_status`、布尔位与中文 `status_zh` |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim + 非 root + healthcheck + volume）、`docker-compose.yml`（命名卷 `/data`、端口 8000、healthcheck、restart 策略） |
| /docs 演示对白补标 | 全接口中文 summary；关键接口内置可 Try-it-out 示例；`POST /demo/seed` 一键造完整场景并回传分步 walkthrough |

额外做的：

- `GET /films/{id}/rerecord-queue` 直接回答“哪些解说得重录”，含当前新排期、原时段、旧实录时段。
- `schedule_runs` 表保存每次排期的数量/保住起点数/完整 JSON 结果，SQLite 同时持久化“排期”和排期历史。
- 输入别名兼容（`duration/length`、`order/index`、`window:[a,b]`、裸数组 body、`/api`、`/api/v1` 前缀等）。
- CORS 全开，方便外部页面/脚本对接。
- README 含规则口径、接口表、状态字段表、可直接复制的 curl 流程与 `docs/*.example.json`。

### 一个确定的演示结果（120 秒样例）

初始排期：段1 `[0,6)`、段2 `[20,28)`、段3 `[40,50)`、段4 `[70,78)`，段5 窗口太短未排。
锁定段1/段2 后补标对白 `[22,27)`：

- 段1 仍 `locked [0,6)`；
- 段2 → `rerecord`，保留 `original [20,28)`，新排 `[27,35)`（与新对白首尾相接）；
- 段3 `[40,50)`、段4 `[70,78)` 原定起点保住；
- 用旧时段补录返回 409，用 `[27,35)` 补录才重新锁定。

## 二、测了什么

在本仓库 `.venv`（Python 3.11.2）下执行 `pytest`：

```
102 passed
```

- `tests/test_scheduler.py`：
  - 窗口/顺序、首尾相接允许、严格重叠判定；
  - 最大化段数的取舍用例（跳过堵死后续的段1，保段2+段3）；
  - 原定起点 tie-break 用例（`(6,10)` 保住两个偏好，胜过最早的 `(0,4)`）；
  - 固定已录段构成顺序边界；
  - 对白完全封死窗口、窗口短于时长的未排原因；
  - **80 组随机小实例与穷举 oracle 对照**最优数量、保住数、第三目标值，并校验重建方案真实可行。
- `tests/test_api_flow.py`（FastAPI TestClient + 临时 SQLite 文件）：
  - 完整业务闭环（录入→不一致 409→一致锁定→补标→碰撞/保留/重排→旧时段 409→新排期重锁→队列清空）；
  - POST 追加单条补标同样触发原子流程；
  - tie-break 的端到端用例（对白迫使初排 `(6,10)`，清空对白后仍保住 `(6,10)`，`preserved=2`）；
  - 最大段数与未排查询；
  - 待补录段重排不进时的 `rerecord_unscheduled` 复合状态（同时可见待补录 + 未排，原时段保留）；
  - 非法对白更新的事务回滚（前后对白与排期完全一致）；
  - 600 秒上限、20 段上限（PUT 与追加）、小数/布尔秒拒绝、404、未排期锁定 409；
  - 灵活 body 形态与 `/api/v1` 前缀；`/demo/seed`。
- 真实进程验证：
  - 用 `uvicorn` 实际起服务，`/health`、`/docs`、`/openapi.json` 均 200；
  - 用 curl 按 README 示例文件跑通完整补标/补录流程；
  - 另建全新 venv 按 `requirements.txt` 实际联网安装成功并启动、`/demo/seed` 200，模拟了镜像内 pip 步骤；
  - 最坏规模性能：20 段 × 600 秒宽窗口约 44ms，对白碎片场景约 140ms（早期 O(nT²) 版本要 ~12s，已重写为 O(nT) DP）。
- `docker-compose.yml` 已用 PyYAML 解析校验结构（端口、卷、healthcheck）。

## 三、还有什么没完成 / 限制（如实说明）

1. **本沙箱没有 docker CLI / daemon**（`command -v docker` 为空、无 `/var/run/docker.sock`），
   所以 `docker compose up --build` 没能在本机实际执行；已做到：
   Dockerfile 按标准 `python:3.11-slim` 编写、compose YAML 解析通过、
   等价的依赖全新安装 + uvicorn 启动 + HTTP 自测通过。首次在有 Docker 的机器上
   建议仍跑一次 `docker compose build` 确认拉取基础镜像。
2. 没有做用户认证/权限、多租户；这是单一编辑部内部工具的假设。
3. 没有做分页（短片列表）与数据库迁移框架（表结构用 `CREATE TABLE IF NOT EXISTS`，
   目前 v1 够用；后续改 schema 建议引入 Alembic）。
4. `/docs` 的 Swagger UI 静态资源走 FastAPI 默认 CDN，完全离线的浏览器环境可能需要自托管资源。
5. 规范只规定了两级优化目标；第三级确定性 tie-break（起点和最小）是我加的实现选择，
   任何满足前两级的方案都算正确。
6. 未做“删除短片/删除某段”的专用接口（整表 PUT 可达到替换效果）；也未保存录音尝试历史，
   只保存当前有效实录区间与排期运行审计。
7. 按环境约定**未替用户创建 git commit**；全部改动目前在工作区（`.venv/`、`data/`、
   `__pycache__` 已在 `.gitignore`）。

## 四、本地复现实验命令

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
uvicorn app.main:app --port 8000
# 浏览器开 http://127.0.0.1:8000/docs → POST /demo/seed
```
