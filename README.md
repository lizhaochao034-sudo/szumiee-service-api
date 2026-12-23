# 卓工协会服务平台 API

培养服务平台（学员 / 助教 / 部长）的 FastAPI + SQLAlchemy + PostgreSQL 后端。
**交接基线：2026-12-21 20:14（上海时间）**。本文件描述仓库当前实现；运行数据、密钥和数据库转储不在仓库内。

配套前端：[winwin52/szumiee-service-web](https://github.com/winwin52/szumiee-service-web)。设计说明见 [DESIGN.md](DESIGN.md)，部署记录见 [DEPLOY.md](DEPLOY.md)。

## 现在做到哪了

| 范围 | 当前状态 |
| --- | --- |
| 账号与权限 | `AUTH_MODE=account` 从 `zg.account` 登录，Argon2id 校验；JWT + 数据库会话绑定；按 `角色/职务` 返回 `menu_scopes`；退出使会话失效。 |
| 学习进度 | 学员读取课程/章节/必做与选做任务、勾选和取消（带章节版本冲突校验）；助教/部长读取负责范围的学生、学习情况、待审核与待宣讲/汇报待办。 |
| 课程完成 | 数据库统一派生 `account.learning.courses[].completed`。**至少一项必做且全部必做完成，并且：课程没有大作业配置，或已有本人该课程现场汇报通过。** 选做不参与；显式完成/免修保持。任务或汇报改变会同步重算。迁移头 `0012_course_completion`。 |
| 等级认定 | 初阶、中阶开放申请；按已发布路线课程完成结论核对资格；学员提交 → 部长初审（`minister_approved`，待后台终审）。其余等级本期只读查看。最终后台终审与发证不在本服务内完成。 |
| 大作业 | 本人草稿、文件/仓库地址、首次提交、材料审核、历史查看；首次提交复用原提交记录，不新建轮次。永久附件默认 PostgreSQL 存储（`MATERIAL_STORAGE_ENABLED=true`）；未接 OSS。 |
| 汇报安排 | 已发布安排读取、部长发布、改期/更换评审、批次目录新建与删除、助教队列、现场汇报评价。同日汇报时间对外统一为 **日期 + 上午/下午**；旧零点记录返回 `period=null`，界面只显示日期。 |
| 通知/辅助 | 消息、本人待办/规划、站内提醒、成绩与结果通知、成就只读等已接本地真实副本或对应适配；部分辅助能力依赖数据库实际数据，不能把空数据当作已完成。 |

**状态口径**：以上“完成”指源码及本地开发副本（本机 PostgreSQL）的联调验证。最新代码尚未部署到共享/生产环境，未提交共享库迁移；仓库不包含真实业务数据。

### 已知缺口 / 交接注意

- **不要直接对共享/生产库跑迁移**：先由数据库负责人审阅 `migrations/versions/0012_course_completion.py` 及之前的 0003–0011，确认权限、备份/回滚方案。当前本地副本 head 是 `0012_course_completion`。
- **等级最终审批/证书**：培养端只完成学员提交和部长初审；后台终审、证书签发、发证失败补办仍由综合管理后台/后续对接负责。
- **真实资料缺口**：本机真实样本里的 C 语言大作业可读到名称、一句概要、PDF 文件名/存储键和通过汇报；本机未找到对应可读 PDF 对象，真实课程也没有已配置的评分细则/步长。不要用摘要或测试数据代替正式作业要求。
- **演示/测试数据**：仓库不含 dump；本机副本里仍有 fixture 数据，页面对不完整申请/缺失证据按待核对或不展示处理，详见 API 的 Pydantic 模型与路由校验。
- **Agent**：前端“跟 Agent 说点什么…”是本地预览，不调用模型、不保存，也没有模型密钥配置。
- **部署文档**：[DEPLOY.md](DEPLOY.md) 保留历史服务器拓扑与运维命令，其中旧版本/待审批迁移说明不能当作当前状态；部署前必须按本 README 的迁移头和实际服务器分支核对。

## 本地运行

### 依赖

- Python **3.14**（见 `pyproject.toml`）；推荐 [uv](https://docs.astral.sh/uv/)。
- PostgreSQL，包含 `zg` schema 的业务表和类型；真实副本数据需单独向项目负责人获取，本仓库不携带。
- 前端可另起，见配套仓库 README。

```bash
uv sync --locked
# 如不用 uv：python -m venv .venv 后安装项目依赖
```

### 运行配置

复制 `.env.example` 为 `.env` 并填写**自己的本地值**（`.env` 已被忽略，禁止提交）：

| 变量 | 用途 | 本地预览参考 |
| --- | --- | --- |
| `DATABASE_URL` | 运行连接（SQLAlchemy URL） | `postgresql+psycopg://<用户>:<密码>@127.0.0.1:55432/zhuogong_dev` |
| `JWT_SECRET` | 会话令牌签名，至少 32 字节 | 随机长字符串，不入库/不进 Git |
| `AUTH_MODE` | 账号来源 | `account` |
| `BUSINESS_SCHEMA` | 业务 schema | `zg` |
| `AUTH_ORIGINS` | 允许登录/退出的 Origin（逗号分隔） | 包含前端实际访问来源，如 `http://127.0.0.1:3301` |
| `COOKIE_PATH` | 会话 Cookie 路径，要覆盖 API 前缀 | 本机子路径预览为 `/servicesys/api` |
| `COOKIE_SECURE` | HTTPS 下为 true | 本地 HTTP 用 `false` |
| `MATERIAL_STORAGE_ENABLED` | 开启 PostgreSQL 附件存储 | `true`（仅在做完相关迁移后） |
| `MIGRATION_DATABASE_URL` | Alembic 管理连接（仅迁移/初始化） | 指向自己的本地副本 |
| `ALEMBIC_VERSION_SCHEMA` | 版本表所在 schema | `zg` |
| `SERVICE_STORAGE_ROLE` | 可选；迁移授予应用角色最小权限 | 本地通常无需设置 |

### 启动与检查

```bash
# 1) 仅对已确认的本地/获批数据库执行迁移
MIGRATION_DATABASE_URL="$DATABASE_URL" ALEMBIC_VERSION_SCHEMA=zg \
  python -m alembic upgrade head

# 2) 启动 API（端口可自选；本地预览常用 8010）
python -B -m uvicorn app.main:app --host 127.0.0.1 --port 8010

# 3) 存活检查
curl http://127.0.0.1:8010/health     # {"status":"ok"}
```

PowerShell 可把环境变量写入当前会话（`$env:DATABASE_URL='...'`）。前端与 API 的 `AUTH_ORIGINS` / Cookie 路径必须匹配，否则表现为登录 403 或登录后刷新 401。

**仅本地预览使用的演示账号**（密码由本地数据负责人设置，绝不用于共享/生产）：

| 账号 | 本地密码 | 角色 |
| --- | --- | --- |
| `xueyuan` | `xueyuan` | 学员 |
| `zhujiao` | `zhujiao` | 助教 |
| `buzhang` | `buzhang` | 部长 |

改密/重置账号应先确认业务授权；不要把密码哈希、真实密码、dump 或私人截图放进仓库。

## 验证

```bash
python -B -m unittest discover -s tests -q       # 交接基线：309 项通过
python -B -m scripts.export_openapi                # 更新 docs/learning.openapi.json
```

- 测试是可移植的单元/契约测试（模型、SQL 适配、事务调用参数、权限与校验）；不会自动替代真实数据库集成验证。
- 对数据库函数/触发器（尤其课程完成）应使用**可回滚事务**验证并检查回滚后的原数据，不在共享库演练。
- 本轮本地真实库验证过：C 语言必做完成且汇报通过 → `completed=true`；选做变化不影响；取消必做/删除通过记录 → `false`；有/无大作业分支；显式完成保留；回滚后无临时行。

## 接口与契约

- 机器可读契约快照：[docs/learning.openapi.json](docs/learning.openapi.json)。API 模型/路由变化后用 `python -B -m scripts.export_openapi` 重新导出。
- 配套前端把快照放 `api/learning.openapi.json`，生成 SDK 并运行一致性检查；**不要手改** `src/api/generated/`。
- 认证入口：`POST /api/auth/login`、`GET /api/auth/me`、`POST /api/auth/logout`（`service_session` Cookie）。
- 学习：`/api/v1/me/learning-progress` 及章节/任务完成接口。
- 等级：`/api/v1/me/certification/*`（资格、我的申请、证书等）与部长 `/api/v1/minister/*`。
- 大作业/汇报：`/api/v1/me/homework-*`、`/api/v1/ta/homework-submissions/*`、`/api/v1/mgmt/report-*`、`/api/v1/mgmt/report-batches/*`。
- 其余路径以 OpenAPI 和路由模块为准；路由写了严格 Pydantic/HTTP 校验，缺失可靠数据返回 503/409/422，不用其他来源补造。

## 代码地图

| 路径 | 职责 |
| --- | --- |
| `app/main.py`、`app/core/` | FastAPI 装配；数据库、账号/会话、安全、角色。 |
| `app/api/learning.py`、`learning_models.py` | 学习任务读写、进度快照；账号课程完成结论的唯一读取口径。 |
| `migrations/versions/0001…0012` | 业务配套结构。`0012_course_completion.py` 是课程完成派生函数与刷新触发器。 |
| `app/api/publish.py`、`report_actions.py`、`report_time.py` | 发布候选、安排、改期/评审、批次目录；汇报日期/时段统一格式。 |
| `app/api/review.py`、`onsite.py`、`materials.py`、`database_material_store.py` | 材料审核、评分/现场评价、附件。现场结论写入同事务触发课程完成刷新。 |
| `app/api/certification.py`、`minister.py`、`account_application_store.py`、`account_route_snapshot.py` | 等级资格、提交、部长初审、路线依据。 |
| `app/api/students.py`、`account_student_stores.py` | 助教六列名册、关注摘要、未来汇报；无在学课程时保留已完成课程的学习情况。 |
| `app/api/account_*.py`、`plans.py`、`todos.py`、`messages.py`、`achievements.py`、`profile.py`、`homework.py`、`history.py`、`resubmission.py` | 其余账号模式适配、个人数据与作业流程。 |
| `tests/` | 单元与契约回归。 |
| `docs/learning.openapi.json` | 当前接口快照。 |

## 协作约定

1. 从 `main` 拉分支开发，小步提交；提交前跑相应测试/静态检查。改动接口同时更新 OpenAPI 快照并在前端重新生成 SDK。
2. 业务口径若变化，先确认并记录到需求/契约文档，再改实现与测试。尤其是**课程完成、等级条件、汇报时间、审批权限**。
3. 不在提交中出现密钥、口令、数据库转储、业务个人材料、服务器临时日志。部署环境变量只放本机 `.env` 或部署密钥管理。
4. 本仓库有真实本地副本联调之外的历史，请不要强制推送/改写已分享提交。涉及数据库迁移先去确认部门负责人授权；不把“本地验证通过”写成“已上线”。
5. 提交信息使用 `feat|fix|docs(scope): ...`，保持一次提交只包含一个主题。
