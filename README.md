# 卓工协会服务平台 API

FastAPI + SQLAlchemy + PostgreSQL。实现登录与学习进度两条链路。

## 现状

| 项 | 值 |
| --- | --- |
| 本地运行 | Python 3.14，`uv run uvicorn app.main:app --port 8002` |
| 线上运行 | Python 3.10，`/opt/szumiee-service-api`，127.0.0.1:8011，systemd `szumiee-service-api` |
| 数据库 | PostgreSQL 16，库 `zhuogong_dev`，schema `zg` |
| 账号来源 | 业务表 `zg.account`（`AUTH_MODE=account`） |
| 已实现 | 登录、当前用户、登出；学习进度读取、整章勾选、单任务勾选 |
| 未实现 | 大作业、助教端、管理端、消息、待办 |

## 本地复现

```bash
uv sync --locked
export DATABASE_URL=postgresql://<用户>:<密码>@<主机>:<端口>/zhuogong_dev
export JWT_SECRET=<至少32字节>
export AUTH_MODE=account BUSINESS_SCHEMA=zg
uv run uvicorn app.main:app --host 127.0.0.1 --port 8002
```

健康检查 `GET /health` 返回 `{"status":"ok"}`。

数据库已有 `0002` 结构时可直接启动；没有时先执行：

```bash
export MIGRATION_DATABASE_URL=$DATABASE_URL ALEMBIC_VERSION_SCHEMA=zg
uv run alembic upgrade head
```

创建联调账号（密码与用户名相同，仅联调）：

```bash
uv run python -m scripts.bootstrap_demo_accounts
```

| 用户名 | 密码 | 角色 |
| --- | --- | --- |
| `xueyuan` | `xueyuan` | student |
| `zhujiao` | `zhujiao` | ta |
| `buzhang` | `buzhang` | mgmt |

## 环境变量

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `DATABASE_URL` | 是 | 无 | 运行时连接 |
| `MIGRATION_DATABASE_URL` | 迁移时 | 无 | 迁移与建号脚本连接 |
| `JWT_SECRET` | 是 | 无 | 至少 32 字节 |
| `AUTH_ORIGINS` | 否 | `http://localhost:3000,http://127.0.0.1:3000` | 允许登录的来源，逗号分隔 |
| `COOKIE_SECURE` | 否 | `false` | 线上为 `true` |
| `COOKIE_PATH` | 否 | `/api` | 线上为 `/servicesys/api` |
| `AUTH_MODE` | 否 | `account` | `account` 读 `zg.account`；`table` 读 `service_auth.account` |
| `BUSINESS_SCHEMA` | 否 | `zg` | 业务 schema |
| `ALEMBIC_VERSION_SCHEMA` | 迁移时 | `service_auth` | 业务库填 `zg` |

## 接口

### 认证

| 方法 | 路径 | 入参 | 成功 |
| --- | --- | --- | --- |
| POST | `/api/auth/login` | `{"username","password"}` | 200 `{"id","name","role"}` + `service_session` Cookie |
| GET | `/api/auth/me` | — | 200 `{"id","name","role"}`；未登录 401 |
| POST | `/api/auth/logout` | — | 204 |

`role` 取 `roles` 数组第一项：`student`、`ta`、`mgmt`。`login`/`logout` 校验 `Origin ∈ AUTH_ORIGINS`，否则 403。

### 学习进度

| 方法 | 路径 | 入参 |
| --- | --- | --- |
| GET | `/api/v1/me/learning-progress` | — |
| PUT | `/api/v1/me/learning-progress/chapters/{chapterId}/completion` | `{"completed","expectedVersion"}` |
| PUT | `/api/v1/me/learning-progress/chapters/{chapterId}/tasks/{taskId}/completion` | 同上 |

- 所有任务计入进度。
- 章 = 已完成/总数，课程 = 章均值，等级 = 课程均值，四舍五入。
- `expectedVersion` 与库内不一致返回 409；目标状态已满足时不写库、不升版本。
- 章节不属于本人选课时返回 404。

响应结构：

```json
{
  "levels": [{
    "id": "basic", "name": "初阶", "progressPercent": 100,
    "courses": [{
      "id": "…", "name": "C 语言", "teacher": "", "ta": "",
      "resources": [{"name": "课程资料网盘", "url": "https://…", "code": "CPRO"}],
      "progressPercent": 100,
      "chapters": [{
        "id": "…", "name": "第 1 章 C 语言入门", "version": 3,
        "completedTasks": 2, "totalTasks": 2, "completed": true, "progressPercent": 100,
        "sections": [{"id": "…", "name": "第 1 章 C 语言入门", "topic": "",
          "tasks": [{"id": "…", "name": "编译并运行第一个 C 程序", "description": "…", "done": true}]}]
      }]
    }]
  }]
}
```

## 目录

| 路径 | 作用 |
| --- | --- |
| `app/api/auth.py` | 登录、当前用户、登出 |
| `app/api/learning.py` | 学习进度读取与写入 |
| `app/core/accounts.py` | 账号表适配（业务表 / 独立表） |
| `app/core/security.py` | Argon2 校验、JWT 签发与验证 |
| `migrations/` | Alembic 迁移（`0002` 为学习进度结构） |
| `scripts/` | 建联调账号、补表结构 |

## Python 注释约定

- 自维护的 Python 文件以中文模块文档字符串说明用途；有必要时补充职责边界。改动历史由 Git 记录。
- 对公开接口和不直观的函数，按需用 Google 风格的 `Args:`、`Returns:`、`Raises:` 说明调用约束；类可用 `Attributes:`。不重复类型注解已说明的信息。
- 用空行和少量标题组织功能块；行注释解释原因、边界或有意保留的行为，不逐行复述代码。
- 路由和请求／响应模型的文档字符串可能进入 OpenAPI；用于命令行帮助的文档字符串也是公开文案。仅整理内部注释时，保留这些对外说明。

## 部署

见 [DEPLOY.md](DEPLOY.md)。设计取舍见 [DESIGN.md](DESIGN.md)。

## 常见错误

| 现象 | 原因 |
| --- | --- |
| 启动报缺依赖 | 未执行 `uv sync --locked` |
| 登录 403 | `Origin` 不在 `AUTH_ORIGINS` |
| 登录成功但刷新 401 | `COOKIE_PATH` 与访问路径不一致 |
| 进度接口 500 | 未执行 `0002` 迁移 |
| 勾选 409 | 章节版本已变，重读后重试 |
