"""导出学习进度和大作业的 OpenAPI，生成过程不连接数据库或启动服务。"""

import json
from pathlib import Path

from fastapi import FastAPI

from app.api.certification import router as certification_router
from app.api.homework import router as homework_router
from app.api.history import router as history_router
from app.api.learning import router as learning_router
from app.api.messages import router as messages_router
from app.api.profile import router as profile_router
from app.api.achievements import router as achievements_router
from app.api.chat_history import router as chat_history_router
from app.api.staff import router as staff_router
from app.api.students import router as students_router
from app.api.reminders import router as reminders_router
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
from app.api.todos import router as todos_router


def export_schema() -> str:
    """隔离其他未定型接口，使前端 SDK 只发布本批契约。"""
    application = FastAPI(
        title='培养服务平台 · 学习进度、职责名单、大作业、部长学生情况、等级认定、规划、待办、消息、档案、成就与历史会话',
        version='0.7.0',
    )
    application.include_router(learning_router)
    application.include_router(staff_router)
    application.include_router(students_router)
    application.include_router(reminders_router)
    application.include_router(plans_router)
    application.include_router(todos_router)
    application.include_router(messages_router)
    application.include_router(profile_router)
    application.include_router(achievements_router)
    application.include_router(chat_history_router)
    application.include_router(certification_router)
    application.include_router(minister_router)
    application.include_router(mgmt_homework_router)
    application.include_router(mgmt_students_router)
    application.include_router(mgmt_attention_router)
    application.include_router(management_reminders_router)
    application.include_router(homework_router)
    application.include_router(history_router)
    application.include_router(resubmission_router)
    application.include_router(review_router)
    application.include_router(onsite_router)
    application.include_router(publish_router)
    application.include_router(report_actions_router)
    application.include_router(report_batch_catalog_router)
    return json.dumps(application.openapi(), ensure_ascii=False, indent=2, sort_keys=True) + '\n'


if __name__ == '__main__':
    target = Path(__file__).resolve().parents[1] / 'docs' / 'learning.openapi.json'
    target.write_text(export_schema(), encoding='utf-8', newline='\n')
