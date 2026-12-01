# 卓工协会服务平台 API

培养服务平台的独立后端工程，采用 FastAPI、SQLAlchemy 与 PostgreSQL。当前实现「登录」与「学习进度」两条链路，其余业务待接入。

字段表见[字段表说明](docs/field-specs/README.md)。

## 目录结构

| 路径 | 作用 |
| --- | --- |
| `app/api/` | 路由：`auth.py` 登录会话，`learning.py` 学习进度，`health.py` 健康检查 |
| `app/core/` | 配置、数据库引擎与安全工具（Argon2 密码、JWT 会话） |
| `migrations/` | Alembic 迁移 |
| `scripts/` | 一次性初始化脚本（建账号、补表结构） |

## 本地开发

```bash
uv sync --locked
uv run --locked uvicorn app.main:app --host 127.0.0.1 --port 8002
```

- [健康检查](http://localhost:8002/health) 返回 `{"status":"ok"}`
- [Swagger UI](http://localhost:8002/docs) 可交互调试
- 把 [.env.example](.env.example) 复制为 `.env` 后按需修改

## 环境变量

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `DATABASE_URL` | 运行时数据库连接 | 无（未配置时仅 `/health` 可用） |
| `MIGRATION_DATABASE_URL` | 迁移与建账号脚本使用的连接 | 无 |
| `JWT_SECRET` | 会话签名密钥，至少 32 字节 | 无 |
| `AUTH_ORIGINS` | 允许登录的来源，逗号分隔 | `http://localhost:3000,http://127.0.0.1:3000` |
| `COOKIE_SECURE` | 是否仅 HTTPS 下发 Cookie | `false` |
| `COOKIE_PATH` | 会话 Cookie 路径 | `/api` |
| `AUTH_MODE` | `account` 读业务表 `zg.account`；`table` 读独立认证表 | `account` |
| `BUSINESS_SCHEMA` | 业务 schema 名 | `zg` |
| `ALEMBIC_VERSION_SCHEMA` | 迁移版本表所在 schema | `service_auth` |

## 数据库

服务支持两种账号来源，由 `AUTH_MODE` 决定：

| 模式 | 账号表 | 适用场景 |
| --- | --- | --- |
| `account`（默认） | `zg.account`（业务账号，`account_id` 为文本） | 与培养服务平台其他模块共用业务库 |
| `table` | `service_auth.account`（UUID，独立认证库） | 只有独立认证库的场景 |

### 业务库所需结构

| 对象 | 说明 |
| --- | --- |
| `zg.account.session_id` | 服务端会话；登录写入，登出清空 |
| `zg.course_material.access_code` | 网盘提取码（联调期为明文） |
| `zg.task_progress` | 学员 × 任务完成状态，主键 `(account_id, course_id, chapter_id, task_id)` |
| `zg.chapter_revision` | 学员 × 章节版本号，用于并发校验 |

### 迁移

```bash
# 独立认证库（service_auth）
uv run --locked alembic upgrade head

# 业务库（没有 service_auth schema 时必须指定版本表位置）
MIGRATION_DATABASE_URL=postgresql://…/zhuogong_dev \
ALEMBIC_VERSION_SCHEMA=zg BUSINESS_SCHEMA=zg \
uv run --locked alembic upgrade head
```

迁移全部使用 `IF NOT EXISTS`，可在已有联调库上重复执行。

### 建联调账号

```bash
DATABASE_URL=postgresql://…/zhuogong_dev uv run --locked python -m scripts.bootstrap_demo_accounts
```

创建三个账号，密码与用户名相同（**仅联调，不要用于生产**）：`xueyuan`（学员）、`zhujiao`（助教）、`guanliyuan`（管理员）。

## 接口

### 认证

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/auth/login` | 入参 `{username,password}`；成功返回 `{id,name,role}` 并下发会话 Cookie |
| `GET` | `/api/auth/me` | 校验会话，返回 `{id,name,role}`；未登录 401 |
| `POST` | `/api/auth/logout` | 撤销会话，204 |

`role` 取值：`student`、`ta`、`mgmt`（取 `roles` 数组第一项）。

`/login` 与 `/logout` 会校验 `Origin` 必须在 `AUTH_ORIGINS` 内，否则 403。

### 学习进度

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/v1/me/learning-progress` | 返回等级 → 课程 → 章节 → 任务 |
| `PUT` | `/api/v1/me/learning-progress/chapters/{chapterId}/completion` | 整章勾选，入参 `{completed,expectedVersion}` |
| `PUT` | `/api/v1/me/learning-progress/chapters/{chapterId}/tasks/{taskId}/completion` | 单任务勾选，入参同上 |

进度口径：所有任务计入；章 = 已完成 / 总数，课程 = 各章均值，等级 = 各课程均值，四舍五入。

写接口带版本校验：`expectedVersion` 与库内不一致返回 **409**，页面应重读；目标状态已满足时幂等、不递增版本。

响应结构（节选）：

```json
{
  "levels": [{
    "id": "basic", "name": "初阶", "progressPercent": 83,
    "courses": [{
      "id": "…", "name": "C 语言", "teacher": "", "ta": "",
      "resources": [{ "name": "课程资料网盘", "url": "https://…", "code": "CPRO" }],
      "progressPercent": 83,
      "chapters": [{
        "id": "…", "name": "第 1 章 C 语言入门", "version": 3,
        "completedTasks": 2, "totalTasks": 2, "completed": true, "progressPercent": 100,
        "sections": [{ "id": "…", "name": "第 1 章 C 语言入门", "topic": "",
                       "tasks": [{ "id": "…", "name": "编译并运行第一个 C 程序",
                                   "description": "编写 hello.c…", "done": true }] }]
      }]
    }]
  }]
}
```

## 与前端约定

- 会话 Cookie 名为 `service_session`，`HttpOnly`、`SameSite=Lax`、30 分钟；路径由 `COOKIE_PATH` 决定。
- 前端部署在子路径（如 `/servicesys`）时，`COOKIE_PATH` 必须同步改为 `/servicesys/api`，否则学习接口收不到 Cookie。
- 登录接口的 `Origin` 必须与 `AUTH_ORIGINS` 完全一致（含端口与协议）。

## 部署（预览环境）

| 项 | 值 |
| --- | --- |
| 目录 | `/opt/szumiee-service-api` |
| 进程 | systemd `szumiee-service-api`，`uvicorn app.main:app --host 127.0.0.1 --port 8011` |
| 环境变量 | `/opt/szumiee-service-api/.env`（600 权限） |
| 反向代理 | 由前端 Next 服务的 `/servicesys/api/*` 转发 |

更新流程：替换 `app/` 目录后 `systemctl restart szumiee-service-api`。

## 常见问题

| 现象 | 原因 |
| --- | --- |
| 启动报缺依赖 | 未执行 `uv sync --locked` |
| 登录 403 | `Origin` 不在 `AUTH_ORIGINS` |
| 登录 200 但刷新掉线 | `COOKIE_PATH` 与部署路径不一致 |
| 学习接口 401 | 浏览器没带 Cookie，检查 Cookie 路径 |
| 进度接口 500 | 未执行 `0002` 迁移，缺 `task_progress` / `chapter_revision` |
| 勾选 409 | 章节版本已变，页面应重读后再提交 |

## 注释规范

Python 采用 Google 风格中文 docstring：先用中文概括职责，按需使用 `Args:`、`Returns:`、`Raises:`。
