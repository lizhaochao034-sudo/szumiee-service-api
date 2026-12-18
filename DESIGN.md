# 设计说明

当前实现的模型与规则。只描述现状。

## 身份

账号在业务表 `zg.account`：

| 列 | 说明 |
| --- | --- |
| `account_id` text | 主键，进度表的归属键 |
| `personal` composite | 展示姓名从 `(personal).name` 读取 |
| `login` composite | 登录名与 Argon2id 密码哈希 |
| `roles` text[] | 按明确标签授予可兼任的培养职责；不按数组顺序推断权限 |
| `session_id` uuid | 当前会话；登录写入，登出置空 |

`AUTH_MODE=table` 时改读 `service_auth.account`（UUID 主键），用于只有独立认证库的部署。

## 会话

- 登录成功签发 JWT（HS256，30 分钟），`sub=account_id`，`jti=session_id`。
- 每个请求验签后回查 `zg.account.session_id` 是否等于 `jti`，不等即 401。
- Cookie 名 `service_session`，`HttpOnly`、`SameSite=Lax`；`Path` 由 `COOKIE_PATH` 决定。
- `login`/`logout` 校验 `Origin` 必须在 `AUTH_ORIGINS` 内。

重新登录会替换 `session_id`，旧会话立即失效。

## 数据模型

```
zg.account ─┬─< zg.enrollment        (account_id, course_id)
            ├─< zg.task_progress     (account_id, course_id, chapter_id, task_id) → done
            └─< zg.chapter_revision  (account_id, course_id, chapter_id) → version
```

| 表 | 作用 |
| --- | --- |
| `zg.enrollment` | 学员选了哪些课；决定可见范围 |
| `zg.task_progress` | 每个任务的完成状态与更新时间 |
| `zg.chapter_revision` | 章节版本号，用于并发校验 |

`task_progress` 与 `chapter_revision` 的外键均为 `ON DELETE CASCADE`，分别指向 `zg.account` 和 `zg.task` / `zg.chapter`。

## 进度计算

```
章   = 已完成任务数 / 任务总数
课程 = 各章均值
等级 = 各课程均值
```

四舍五入取整。所有任务计入，不按 `counts_toward_progress` 过滤。百分比不落库，读时聚合。

## 写入规则

| 情况 | 行为 |
| --- | --- |
| `expectedVersion` 等于库内版本 | 写入并 `version + 1` |
| `expectedVersion` 不一致 | 409 |
| 目标状态与当前一致 | 直接返回，不写库、不升版本 |
| 章节不属于本人选课 | 404 |
| 章节没有任务 | 422 |

## 权限

线上后端使用数据库角色 `service_web`：

| 对象 | 权限 |
| --- | --- |
| `zg.account` | SELECT；UPDATE(session_id) |
| `zg.course`、`zg.chapter`、`zg.task`、`zg.enrollment`、`zg.course_material`、`zg.assignment` | SELECT |
| `zg.task_progress`、`zg.chapter_revision` | SELECT、INSERT、UPDATE |

该角色不能建表、不能改表结构、不能访问其他 schema。迁移在部署时用管理员账号执行。

## 接口分层

```
浏览器 → Next（18767）→ 同源代理 /servicesys/api/* → FastAPI（8011）→ PostgreSQL
```

前端只访问同源地址，Cookie 自动携带，无需 CORS。

## 当前边界

| 项 | 状态 |
| --- | --- |
| 提取码存储 | 明文（`course_material.access_code`）；`access_ciphertext` 保留未用 |
| 联调账号 | 密码等于用户名 |
| 大作业、助教端、管理端、消息、待办 | 未实现 |
