"""创建培养服务平台的 FastAPI 应用并注册路由。

供 Uvicorn 通过 app.main:app 加载；业务处理由各路由模块负责。
"""

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from app.api.auth import router as auth_router
from app.api.session_continuity import restore_session_after_write, should_restore_after_write
from app.api.account_achievements import AccountAchievementStore
from app.api.account_application_store import AccountApplicationStore
from app.api.account_notice import AccountNoticeWriter
from app.api.account_reminder_store import AccountReminderStore
from app.api.account_plan_store import AccountPlanStore
from app.api.account_report_receipts import AccountReportReceiptStore
from app.api.account_report_batches import AccountReportBatchStore
from app.api.account_round_store import AccountRoundStore
from app.api.account_route_snapshot import AccountRouteSnapshot
from app.api.account_todo_store import AccountTodoStore
from app.api.account_student_stores import AccountManagementStudentStore, AccountStudentStore
from app.api.certification import router as certification_router
from app.api.health import router as health_router
from app.api.history import router as history_router
from app.api.homework import router as homework_router
from app.api.learning import router as learning_router
from app.api.messages import AccountInboxStore, router as messages_router
from app.api.profile import router as profile_router
from app.api.achievements import router as achievements_router
from app.api.chat_history import router as chat_history_router
from app.api.minister import router as minister_router
from app.api.mgmt_homework import router as mgmt_homework_router
from app.api.mgmt_students import attention_router as mgmt_attention_router
from app.api.mgmt_students import router as mgmt_students_router
from app.api.management_reminders import router as management_reminders_router
from app.api.onsite import router as onsite_router
from app.api.plans import router as plans_router
from app.api.publish import router as publish_router
from app.api.report_actions import router as report_actions_router
from app.api.report_batch_catalog import router as report_batch_catalog_router
from app.api.resubmission import router as resubmission_router
from app.api.review import router as review_router
from app.api.staff import router as staff_router
from app.api.students import router as students_router
from app.api.reminders import router as reminders_router
from app.api.todos import router as todos_router
from app.core.config import Settings
from app.core.accounts import AUTH_MODE, engine_for
from app.api.profile import AccountProfileStore
from app.api.database_material_store import DatabaseMaterialStore

# 加载一次运行配置，并通过应用状态交给请求处理函数。
settings = Settings()
app = FastAPI(title=settings.app_title, version="0.1.0")
app.include_router(health_router)
app.state.settings = settings
if AUTH_MODE == 'account':
    app.state.plan_store = AccountPlanStore()
    app.state.todo_store = AccountTodoStore()
    app.state.student_store = AccountStudentStore()
    app.state.management_student_store = AccountManagementStudentStore()
    app.state.profile_store = AccountProfileStore()
    application_store = AccountApplicationStore()
    app.state.application_reader = application_store
    app.state.application_store = application_store
    app.state.inbox_store = AccountInboxStore()
    notice_writer = AccountNoticeWriter()
    app.state.review_notice = notice_writer
    app.state.score_notice = notice_writer
    app.state.report_notice = notice_writer
    app.state.report_receipts = AccountReportReceiptStore()
    app.state.report_batch_store = AccountReportBatchStore()
    app.state.route_snapshot = AccountRouteSnapshot()
    app.state.achievement_store = AccountAchievementStore()
    app.state.round_store = AccountRoundStore()
    app.state.reminder_store = AccountReminderStore()
    if settings.material_storage_enabled:
        app.state.material_store = DatabaseMaterialStore(lambda: engine_for(settings))
app.include_router(auth_router)
app.include_router(learning_router)
app.include_router(plans_router)
app.include_router(todos_router)
app.include_router(messages_router)
app.include_router(profile_router)
app.include_router(achievements_router)
app.include_router(chat_history_router)
app.include_router(certification_router)
app.include_router(minister_router)
app.include_router(mgmt_homework_router)
app.include_router(mgmt_students_router)
app.include_router(mgmt_attention_router)
app.include_router(management_reminders_router)
app.include_router(homework_router)
app.include_router(history_router)
app.include_router(resubmission_router)
app.include_router(review_router)
app.include_router(onsite_router)
app.include_router(publish_router)
app.include_router(report_actions_router)
app.include_router(report_batch_catalog_router)
app.include_router(staff_router)
app.include_router(students_router)
app.include_router(reminders_router)


@app.middleware('http')
async def keep_session_after_account_refresh(request, call_next):
    """业务写入成功后恢复被账号集合触发器清空的本人会话。"""
    response = await call_next(request)
    if should_restore_after_write(request.method, request.url.path, response.status_code):
        await run_in_threadpool(restore_session_after_write, request)
    return response
