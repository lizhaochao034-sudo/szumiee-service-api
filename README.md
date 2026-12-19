# 卓工协会服务平台 API

FastAPI + SQLAlchemy + PostgreSQL。实现登录、学习进度、本人作业草稿、首次正式提交和助教材料审核。

## 现状

| 项 | 值 |
| --- | --- |
| 本地运行 | Python 3.14，`uv run uvicorn app.main:app --port 8002` |
| 线上运行 | Python 3.10，`/opt/szumiee-service-api`，127.0.0.1:8011，systemd `szumiee-service-api` |
| 数据库 | PostgreSQL 16，库 `zhuogong_dev`，schema `zg` |
| 账号来源 | 业务表 `zg.account`（`AUTH_MODE=account`） |
| 已实现 | 登录、当前用户、登出；学习进度读取与勾选；部长学生概览、课程矩阵、当前汇报申请与学员只读学习树 |
| 本机隔离验证 | PostgreSQL 材料存储、上传与下载、草稿重开、首次提交、助教队列与经办、站内提醒、工作台统计与待办、本人待办读写 |
| 未接入／未发布 | OSS（本期不使用）、文件内容核验、重提、评分步长等剩余装配；业务站内通知写入器和发布回执存储已挂到账号模式，仍需各自业务前置适配与 `0007` 获批部署；TA-04 正式提醒待 `0006` 获批部署；共享库尚未执行 `0003`～`0007` |

## 本地复现

```bash
uv sync --locked
export DATABASE_URL=postgresql://<用户>:<密码>@<主机>:<端口>/zhuogong_dev
export JWT_SECRET=<至少32字节>
export AUTH_MODE=account BUSINESS_SCHEMA=zg
uv run uvicorn app.main:app --host 127.0.0.1 --port 8002
```

健康检查 `GET /health` 返回 `{"status":"ok"}`。

数据库已有 `0002` 结构时可启动基础学习接口。`0003`～`0007` 是新增应用表迁移；共享数据库未部署，须经数据库负责人审查和授权后再执行 `upgrade head`。仅对获批的目标数据库执行：

```bash
export MIGRATION_DATABASE_URL=$DATABASE_URL ALEMBIC_VERSION_SCHEMA=zg
uv run alembic upgrade head
```

下列账号仅供本机 `AUTH_MODE=table` 独立认证表的隔离演示，不代表 `AUTH_MODE=account` 下 `zg.account` 同名账号的当前任命。业务账号岗位必须读取 `zg.account."职务".active[].kind`；账号登录名或下表中的角色不能替代有效任命。

创建隔离演示账号（密码与用户名相同，仅联调）：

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
| `MATERIAL_STORAGE_ENABLED` | 否 | `false` | 仅在 `0003_homework_materials` 已部署后启用 PostgreSQL 材料存储 |
| `ALEMBIC_VERSION_SCHEMA` | 迁移时 | `service_auth` | 业务库填 `zg` |
| `SERVICE_STORAGE_ROLE` | 迁移时 | 无 | 可选；由授权迁移者授予应用存储表的最小运行权限 |

`0004_personal_plans`、`0005_personal_todos`、`0006_reminder_deliveries`、`0007_report_batch_receipts` 未部署时，对应本人规划、待办、TA-04 正式提醒和部长发布首次回执保持不可用；不回退到旧表或演示数据。`0006` 另需由迁移授权应用角色对既有 `zg.message`、`zg.received_message` 获得最小读写权限。`0007` 只新建回执表，应用角色需要 `SELECT/INSERT`。当前共享数据库尚未执行 `0003`～`0007`，未部署 `0003` 前不要启用材料存储。MG-05 正式提醒未装配，待风险状态来源明确。

## 接口

### 认证

| 方法 | 路径 | 入参 | 成功 |
| --- | --- | --- | --- |
| POST | `/api/auth/login` | `{"username","password"}` | 200 `{"id","name","role"}` + `service_session` Cookie |
| GET | `/api/auth/me` | — | 200 `{"id","name","role"}`；未登录 401 |
| POST | `/api/auth/logout` | — | 204 |

登录和当前身份查询返回 `menu_scopes`，包含 `student` 和实际兼任的 `ta`、`department_head`。本机旧 `mgmt` 映射到部长。`role` 保留原首项兼容旧调用。`login`/`logout` 校验 `Origin ∈ AUTH_ORIGINS`，否则 403。

`GET /api/v1/me/learning-progress/staff/{scope}/roster` 按当前职责读取 `items`，每项只含 `id`、`name`。本机样本中 `ta` 限当前负责且选课匹配的学员，`department_head` 读取有选课的学员，按账号去重。未分配返回空数组，职责不符返回 403，未登录返回 401。正式名单字段及在训范围仍待核对。

`readStaffRoster` 是基础名单，不接受额外查询（422）。空标识、空姓名或来源异常整份返回 503。单场指定评审不增加日常负责关系。

`app/api/students.py` 中的 TA-02、03、06 提供按负责课程筛选的六列名单、逐课进度和 CSV。只在隔离服务注入 `student_store`，缺少来源返回 503。状态在隔离样本中明确标注，未设定正式预警阈值。

`app/api/mgmt_students.py` 提供 MG-01 阶段概览、MG-02 阶段课程矩阵、MG-04 部长只读关注列表和 MG-06 部长只读学员学习树。MG-01/02/04 的业务账号名单由 `AccountManagementStudentStore` 按当前部长范围与选课读取；MG-04 正式来源只返回未知风险状态，不推算状态或发送提醒。MG-06 仍须正式核对部长范围与学员当前版本，缺少适配或来源冲突时返回 503。

`app/api/mgmt_homework.py` 提供 MG-03 部长当前汇报申请列表，只读当前选课指向的已提交轮次。业务账号模式按部长级成员范围关联本人选课；四步状态与等级认证前置检查互不阻塞，异常关联返回 503。查询映射尚未在服务器 PostgreSQL 验证。

`app/api/reminders.py` 的 TA-04 在业务账号模式由 `AccountReminderStore` 复核当前任命、同课程负责关系与本人选课，并在同一事务写入站内消息、未读收件和应用回执。只有 `0006_reminder_deliveries` 及其最小权限经数据库负责人批准部署后才可用。MG-05 因正式关注风险状态未知而继续关闭。

### 学习进度

| 方法 | 路径 | 入参 |
| --- | --- | --- |
| GET | `/api/v1/me/learning-progress` | — |
| PUT | `/api/v1/me/learning-progress/chapters/{chapterId}/completion` | `{"completed","expectedVersion"}` |
| PUT | `/api/v1/me/learning-progress/chapters/{chapterId}/tasks/{taskId}/completion` | 同上 |

- 章进度取已完成必做数除以必做总数。无必做章显示 0，排除出课程平均。课程与等级按原始比例逐层等权，最终展示取整。
- `completedTasks/totalTasks` 和 `completed` 保持全部任务语义。整章补勾只改必做，清空含选做。单项只改自身。
- 写请求带 `?courseId=课程标识`。省略时仅接受本人唯一匹配章节，未选课、归属不明或不匹配返回 404。
- 需要变化且 `expectedVersion` 不一致返回 409。目标已满足时不写库、不升版本。写入后读取同一事务的最新章节及汇总。

响应结构：

```json
{
  "levels": [{
    "id": "basic", "name": "初阶", "locked": false, "progressPercent": 100,
    "courses": [{
      "id": "…", "name": "C 语言", "teacher": "", "ta": "",
      "resources": [{"name": "课程资料网盘", "url": "https://…", "code": "CPRO"}],
      "progressPercent": 100,
      "chapters": [{
        "id": "…", "name": "第 1 章 C 语言入门", "version": 3,
        "completedTasks": 1, "totalTasks": 1, "completed": true, "progressPercent": 100,
        "completedRequiredTasks": 1, "totalRequiredTasks": 1,
        "sections": [{"id": "…", "name": "第 1 章 C 语言入门", "topic": "",
          "tasks": [{"id": "…", "name": "编译并运行第一个 C 程序", "description": "…", "requirement": "required", "done": true}]}]
      }]
    }]
  }]
}
```

## 目录

| 路径 | 作用 |
| --- | --- |
| `app/api/auth.py` | 登录、当前用户、登出 |
| `app/api/learning.py` | 学习进度读写；等级申请后对应必做锁定，未接入申请来源时必做只读 |
| `app/api/plans.py` | 本人四层规划 API；业务账号模式接入应用专属 PostgreSQL 表，部署前须执行获批的 `0004` 迁移 |
| `app/api/account_plan_store.py` | 业务账号模式下本人规划的 PostgreSQL 读写适配 |
| `app/api/todos.py` | 本人待办筛选、增改、勾选、删除与撤销；关联任务共用学习进度 |
| `app/api/account_todo_store.py` | 业务账号模式下待办的 PostgreSQL 持久化及正式学习数据读取 |
| `app/api/messages.py` | 按 `zg.received_message` 读取本人收件；已读和移除只更新本人的收件副本 |
| `app/api/account_reminder_store.py` | TA-04 业务账号提醒范围、回执幂等、同日去重及正式消息写入 |
| `app/api/account_notice.py` | 调用方事务内的站内业务通知写入器；`app.main` 把它装配为审核、评分、汇报三个通知回调 |
| `app/api/account_report_receipts.py` | 部长发布汇报批次的请求内容与首次成功回执；依赖待审批的 `0007_report_batch_receipts` |
| `app/api/account_route_snapshot.py` | 从 `zg.account.route_id` 与 `zg.learning_route_release.snapshot` 读取本人当前已发布路线要求，供等级资格逐课核对；缺发布或格式不完整时保留待核对 |
| `app/api/profile.py` | 本人九项只读档案接入 `zg.account`；认定等级复用只读认定适配，来源异常返回 503 |
| `app/api/achievements.py` | 本人奖章总数、明细与项目；仅注入隔离适配，不从证书推算，未接入返回 503 |
| `app/api/chat_history.py` | 本人会话标题搜索与只读详情；仅隔离适配提供截止时刻，超期不读正文，未接入返回 503 |
| `app/api/homework.py` | HW-01 创建上传凭证并接收同源分块原件，HW-02 保存与重开，HW-03 按已存版本提交；本人材料下载仍需登录 |
| `app/api/history.py` | HW-04、HW-05 本人历史分页与逐轮只读；未核实的重提关系不推断轮号，详情统一校验登录账号及文件归属 |
| `app/api/review.py` | HW-06 按当前助教负责关系获取队列及原件，下载时重新核对评审范围。HW-07 同事务办理并写站内通知，未配置 `app.state.review_notice` 时拒绝办理并返回 503 |
| `app/api/publish.py` | HW-08 部长只读作业和待排期学员，HW-09 查看已发布的安排和评审 |
| `app/api/report_actions.py` | HW-10 发布、保存首次回执并通知，HW-11 指派或更换一人。隔离进程注入 `report_notice` 和 `report_receipts`，缺少必要适配器时返回 503 |
| `app/api/review.py` 的 `status=scheduled` | HW-12 按当场指派读取当前申请、材料、精确满分、步长、`rubricVersion` 和 `canConfirmScore`。仅在细则、步长来源、通知适配完整时允许确认 |
| `app/api/onsite.py` | HW-13 `POST /api/v1/ta/homework-submissions/{id}/score` 复核当场身份、申请、细则与原值，成绩、结论、收件同事务保存。默认未配置 `app.state.score_steps` 和 `app.state.score_notice`，只允许试填，写入返回 503。隔离替身不用于正式环境 |
| `app/api/materials.py` | 文件请求、存储协议与分块附件响应；用户文件访问不返回过期链接 |
| `app/api/database_material_store.py` | 把原件分块永久存入 `service_storage`，上传键、课程、作业与账号绑定 |
| `app/api/resubmission.py` | HW-14 材料退回或现场未过时，按本人当前申请预填、单独保存并重新送审。仅隔离进程注入 `round_store` 和 `material_store`，缺适配时隐藏重提入口并返回 503。存储操作使用同一连接，需共同保存历史、切换引用和写入原始回执 |
| `tests/test_resubmission.py` | 验证当次材料与版本、账号分区、适配状态和重提接口契约 |
| `app/api/learning_models.py` | LP-01～03 的成功响应和错误模型 |
| `scripts/export_openapi.py` | 在仓库根运行 `python -m scripts.export_openapi`，导出 `docs/learning.openapi.json` |
| `tests/test_learning_progress.py` | `python -m unittest discover -s tests -v` 验证模型、统计与写入 |
| `tests/test_materials.py` | 直传字段、提交版本、归属核对、缺少存储接入和附件不可读时的行为 |
| `tests/test_review.py` | 审核意见、身份分区、缺少通知适配器的保护、现场评分维度集合和十进制合计 |
| `tests/test_onsite.py` | 当场确认请求字段、十进制文本、未通过必填原因及回执精度 |
| `app/core/accounts.py` | 账号表适配（业务表 / 独立表） |
| `app/core/security.py` | Argon2 校验、JWT 签发与验证 |
| `migrations/` | Alembic 迁移（`0002` 学习进度，`0003` 永久附件结构，`0004` 本人规划，`0005` 本人待办，`0006` 站内提醒回执，`0007` 部长发布首次回执；永久用户数据迁移不允许自动降级删除） |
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
