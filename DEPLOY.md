# 部署说明

> **协作交接提示（2026-12-21）**：本文件保留服务器拓扑与历史发布步骤，**不是最新版已上线证明**。当前 GitHub `main` 的最新联调成果只在本地副本验证，未部署到共享/生产环境。最新迁移头为 `0012_course_completion`（包含数据库函数和触发器）；下文“待审批迁移”“共享库尚未执行 0003～0007”等是旧发布基线，执行前必须以 `python -m alembic current`、数据库负责人审批和实际分支为准。运行环境、当前状态与验证命令以 [README.md](README.md) 为准。部署会修改线上服务和数据，须单独获得发布授权并先备份。

线上拓扑与发布步骤。所有命令在服务器 `47.96.10.53` 上执行，除注明「本机」的步骤。

## 拓扑

```
浏览器 → nginx 18765（/servicesys/）→ 127.0.0.1:18767（Next）
        → /servicesys/api/* → 127.0.0.1:8011（FastAPI）
        → PostgreSQL 127.0.0.1:55434，库 zhuogong_dev，schema zg
```

| 组件 | 路径 | 端口 | systemd |
| --- | --- | --- | --- |
| 前端 | `/opt/szumiee-service-web` | 18767 | `szumiee-service-web` |
| 后端 | `/opt/szumiee-service-api` | 8011 | `szumiee-service-api` |
| nginx | `/www/server/panel/vhost/nginx/szumiee-zg-18765.conf` | 18765 | 宝塔 nginx |

18765 同时承载综合管理后台 `/adminsys/`，由他人维护。

## 后端

目录 `/opt/szumiee-service-api`：`app/`、`.venv/`、`.env`（600）。

`.env`：

```env
DATABASE_URL=postgresql://service_web:<密码>@127.0.0.1:55434/zhuogong_dev
JWT_SECRET=<48位随机>
AUTH_ORIGINS=https://47.96.10.53:18765
COOKIE_SECURE=true
COOKIE_PATH=/servicesys/api
AUTH_MODE=account
BUSINESS_SCHEMA=zg
```

首次安装：

```bash
cd /opt/szumiee-service-api
python3 -m venv .venv
.venv/bin/pip install "fastapi>=0.115" "uvicorn>=0.34" "sqlalchemy>=2.0.45" \
  "psycopg[binary]>=3.3" "PyJWT>=2.12" "argon2-cffi>=25.1" "pydantic-settings>=2" "alembic>=1.16"
```

数据库角色 `service_web` 的授权：

```sql
GRANT CONNECT ON DATABASE zhuogong_dev TO service_web;
GRANT USAGE ON SCHEMA zg TO service_web;
GRANT SELECT ON zg.account, zg.course, zg.chapter, zg.task,
                zg.enrollment, zg.course_material, zg.assignment TO service_web;
GRANT UPDATE (session_id) ON zg.account TO service_web;
GRANT SELECT, INSERT, UPDATE ON zg.task_progress, zg.chapter_revision TO service_web;
```

迁移前置条件：

`upgrade head` 会按顺序应用所有未部署迁移。当前待数据库负责人审查的版本如下：

| 版本 | 内容 | 数据影响 |
| --- | --- | --- |
| `0003_homework_materials` | PostgreSQL 永久附件结构 | 新建应用存储表，不迁移旧附件 |
| `0004_personal_plans` | 本人规划及请求键 | 新建应用表，不读取或搬迁 `zg.plan` |
| `0005_personal_todos` | 本人待办、请求键及最近删除回执 | 新建应用表，不读取或搬迁 `zg.todo` |
| `0006_reminder_deliveries` | TA-04 发送者职责、请求键、站内消息回执及上海自然日额度 | 新建 `service_storage` 表；按 `SERVICE_STORAGE_ROLE` 授予回执表读写，并为既有 `zg.message` 授予 `SELECT/INSERT`、为 `zg.received_message` 授予 `SELECT/INSERT/UPDATE`；不新增或修改共享业务表列 |
| `0007_report_batch_receipts` | 部长发布汇报批次的请求内容与首次成功回执 | 新建 `service_storage.report_batch_receipt`，按 `SERVICE_STORAGE_ROLE` 只授予 `SELECT/INSERT`；不修改共享业务表 |

上述迁移尚未获批或在共享库执行。共享环境运行迁移前，数据库负责人须核对 `zg.account.account_id` 与 `zg.message.id` 外键、目标数据库和 schema、运行角色最小权限及新增表内容，并明确批准；没有批准不得执行下方命令。可在明确的一次性隔离数据库中验证迁移。迁移参数 `SERVICE_STORAGE_ROLE` 可指定获准的运行角色，由迁移授予应用表、发布回执表及 TA-04 所需的既有消息表权限。MG-05 正式发送仍未开放。

结构变更命令（仅限已获批的目标数据库）：

```bash
MIGRATION_DATABASE_URL=<DATABASE_URL> ALEMBIC_VERSION_SCHEMA=zg \
  .venv/bin/alembic upgrade head
```

更新代码后重启：

```bash
systemctl restart szumiee-service-api
curl -s http://127.0.0.1:8011/health   # {"status":"ok"}
```

systemd 单元：`deploy/szumiee-service-api.service`。

## 前端

构建在**本机**执行，`basePath` 是编译期常量：

```bash
NEXT_BASE_PATH=/servicesys npm ci
NEXT_BASE_PATH=/servicesys npm run build
cp -r .next/static .next/standalone/.next/static
cp -r public      .next/standalone/public
tar czf web.tar.gz -C .next/standalone .
scp web.tar.gz root@47.96.10.53:/tmp/
```

服务器替换并重启：

```bash
cd /opt/szumiee-service-web
rm -rf .next node_modules public server.js package.json
tar xzf /tmp/web.tar.gz
systemctl restart szumiee-service-web
```

systemd 单元：`deploy/szumiee-service-web.service`（`SERVICE_API_URL=http://127.0.0.1:8011`）。

## nginx

在 18765 的 server 块中追加，不改动其他 location：

```nginx
location /servicesys/ {
    proxy_cache off;
    proxy_pass http://127.0.0.1:18767;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 120s;
}
```

```bash
cp szumiee-zg-18765.conf szumiee-zg-18765.conf.bak-$(date +%Y%m%d%H%M%S)
/www/server/nginx/sbin/nginx -t && /www/server/nginx/sbin/nginx -s reload
```

规则：只追加缺失的 location；改前备份；`nginx -t` 通过才 reload。该文件由管理后台的部署脚本整体生成，整份改写会删除本段。

## 验证

```bash
curl -s  http://127.0.0.1:8011/health                                    # {"status":"ok"}
curl -sk -o /dev/null -w '%{http_code}\n' https://127.0.0.1:18765/servicesys/login   # 200
curl -sk -X POST https://127.0.0.1:18765/servicesys/api/auth/login \
  -H 'Content-Type: application/json' -H 'Origin: https://47.96.10.53:18765' \
  -d '{"username":"xueyuan","password":"xueyuan"}' -o /dev/null -w '%{http_code}\n' # 200
```

## 故障对照

| 现象 | 原因 |
| --- | --- |
| 打开 `/servicesys/...` 显示管理后台页面 | nginx 的 location 被覆盖 |
| 登录返回 405 | 同上，请求落到静态站 |
| 登录返回 403 | `AUTH_ORIGINS` 与访问地址不一致 |
| 登录 200 但刷新 401 | `COOKIE_PATH` 不是 `/servicesys/api` |
| 进度接口 500 | 未执行 `0002` 迁移 |
| 页面 404 或样式丢失 | 前端产物缺 `public` 或 `.next/static` |

## 回滚

```bash
systemctl stop szumiee-service-web szumiee-service-api
systemctl disable szumiee-service-web szumiee-service-api
# 删除 nginx 中的 location /servicesys/，然后 nginx -t && nginx -s reload
```

## 凭据边界

数据库密码与 `JWT_SECRET` 仅存在于服务器 `.env`，不进仓库。SSH 访问需向负责人申请。联调账号密码与用户名相同，仅用于预览环境。
