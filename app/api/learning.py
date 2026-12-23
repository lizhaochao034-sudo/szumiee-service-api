"""查询和更新当前学员的学习进度。

zg.account 的个人课程记录决定课程完成情况；账号记录由数据库根据必做任务和适用的现场汇报事实派生。
zg.enrollment_data 决定目录可见范围，zg.task_progress 记录任务完成状态，zg.chapter_revision 为写入时的版本校验提供依据。

进度只统计必做任务。整章补勾仅更新必做，清空包含选做，兼容字段 completed 表示全部勾选。
"""

from __future__ import annotations

import os
from fractions import Fraction
from math import floor
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from app.api import account_homework_drafts as service_drafts
from app.api.homework_status import display_homework_status, normalize_homework_status
from app.api.learning_models import InvalidProgress, Progress, ProgressError, UpdatedProgress
from app.api.report_time import local_report_period
from app.core import accounts
from app.core.security import COOKIE_NAME, read_token

SCHEMA = os.environ.get("BUSINESS_SCHEMA", "zg")

ACCOUNT_COMPLETIONS = f"""
    select entry.course_id, bool_or(entry.completed) as account_completed,
           max(entry.finished_at) filter (where entry.completed) as account_finished_at
    from {SCHEMA}.account member
    cross join lateral unnest((member.learning).courses) entry
    where member.account_id = :aid
    group by entry.course_id having count(*) = 1
"""

# 同时兼容目录中已有的中文等级名称和英文键。
LEVELS = (("basic", "初阶"), ("mid", "中阶"), ("high", "高阶"), ("top", "卓越"))
LEVEL_ALIASES = {
    "初阶": "basic", "basic": "basic",
    "中阶": "mid", "mid": "mid",
    "高阶": "high", "high": "high",
    "卓越": "top", "top": "top",
}

router = APIRouter(
    prefix='/api/v1/me/learning-progress',
    tags=['learning-progress'],
    responses={401: {'model': ProgressError}, 503: {'model': ProgressError}},
)
WRITE_ERRORS = {404: {'model': ProgressError}, 409: {'model': ProgressError}, 422: {'model': InvalidProgress}}
CourseQuery = Annotated[str | None, Query(alias='courseId', min_length=1)]


def round_half_up(value: Fraction) -> int:
    """对进度数值四舍五入，避免内置 round 在中点取最近偶数。

    Args:
        value: 尚未取整的进度百分比。

    Returns:
        取整后的百分比，恰好相差 0.5 时向上取整。
    """
    return floor(value + Fraction(1, 2))


def course_percentage(chapters) -> Fraction:
    """本人和助教按同一口径读取课程进度，保留精确值供上层汇总。"""
    counted = [Fraction(done, total) for done, total in chapters if total]
    return sum(counted, Fraction()) * 100 / len(counted) if counted else Fraction()


class CompletionBody(BaseModel):
    """勾选或取消：目标状态 + 上次读到的版本。"""

    completed: bool = Field(strict=True)
    expectedVersion: int = Field(strict=True, ge=0)


def unauthorised() -> HTTPException:
    """构造统一的未登录异常，由调用方抛出。"""
    return HTTPException(status_code=401, detail="请先登录")


def current_account(request: Request) -> str:
    """验证 Cookie 签名和库内会话，确认当前学员身份。

    Args:
        request: 携带会话 Cookie 和应用运行配置的请求。

    Returns:
        库内会话对应的账号 ID，表示为字符串。

    Raises:
        HTTPException: 令牌无效或库内会话不匹配时返回 401；
            数据库未配置、签名密钥缺失或过短，或查询会话失败时返回 503。
    """
    settings = request.app.state.settings
    secret = settings.jwt_secret.get_secret_value() if settings.jwt_secret else ""
    if settings.database_url is None or len(secret.encode("utf-8")) < 32:
        raise HTTPException(status_code=503, detail="服务暂不可用")

    claims = read_token(request.cookies.get(COOKIE_NAME, ""), secret)
    if claims is None:
        raise unauthorised()

    account_id, session_id = claims
    table = accounts.table()
    engine = accounts.engine_for(settings)
    try:
        with engine.connect() as connection:
            row = accounts.identity_by_session(connection, table, account_id, session_id)
    except sa.exc.SQLAlchemyError:
        raise HTTPException(status_code=503, detail="服务暂不可用") from None
    if row is None:
        raise unauthorised()
    return str(row["account_id"])


def _catalogue(connection, account_id: str, *, allow_resubmit: bool = False) -> list[dict]:
    """组装学员已选课程的目录和章节进度。

    Args:
        connection: 查询目录和学员进度的数据库连接。
        account_id: 用于限定选课范围和进度归属的学员账号 ID。
        allow_resubmit: 重提存储和文件存储均可用时允许返回退回申请的入口。

    Returns:
        按课程名称排序的记录列表，包含课程资料、大作业和带版本号的章节进度。
    """
    courses = connection.execute(sa.text(f"""
        select c.course_id, c.name, c.level, e.submission_id, recorded.account_completed, recorded.account_finished_at,
               coalesce(lecturers.names, (t.personal).name) as teacher_name, tutors.names as ta_name
        from {SCHEMA}.course c
        join {SCHEMA}.enrollment e on e.course_id = c.course_id
        left join ({ACCOUNT_COMPLETIONS}) recorded on recorded.course_id = c.course_id
        left join {SCHEMA}.account t on t.account_id = c.teacher_id
        left join lateral (
            select string_agg(l.name, '、' order by l.name, l.account_id) as names
            from {SCHEMA}.course_lecturers l where l.course_id = c.course_id
        ) lecturers on true
        left join lateral (
            select string_agg((a.personal).name, '、' order by (a.personal).name, a.account_id) as names
            from {SCHEMA}.account a where exists (
                select 1 from {SCHEMA}.current_tutors ct
                where ct.student_account_id = e.account_id and ct.course_id = c.course_id
                  and ct.tutor_account_id = a.account_id
            )
        ) tutors on true
        where e.account_id = :aid
        order by c.name, c.course_id
    """), {"aid": account_id}).mappings().all()

    result = []
    for course in courses:
        chapters = connection.execute(sa.text(f"""
            select chapter_id, name, pos, no
            from {SCHEMA}.chapter where course_id = :cid order by pos
        """), {"cid": course["course_id"]}).mappings().all()
        materials = connection.execute(sa.text(f"""
            select name, coalesce(url, '') as url, coalesce(access_code, '') as code
            from {SCHEMA}.course_material
            where course_id = :cid order by pos
        """), {"cid": course["course_id"]}).mappings().all()
        # 保留学习页的单作业摘要；未发布且没有本人指定提交的题目不展示。
        homework = connection.execute(sa.text(f"""
            select assignment_id, name, submission_id, publication,
            exists (select 1 from {SCHEMA}.submission item
                    where item.submission_id = :sid and item.submission_id = work.submission_id
                      and item.student_account_id = :aid and item.course_id = :cid
                      and item.assignment_id = work.assignment_id and item.submitted_at is not null
                      and item.status not in ('draft', '草稿')) as is_current, case
                when submission_id = :sid then status
                when :sid is null and status in ('draft', '草稿') then '草稿'
                when submission_id is null then '未提交'
                else '待核对'
            end as status,
            coalesce(report.result in ('pass', '通过'), false) as passed,
            report.result in ('reject', '不通过') as rejected, report.reason
            from {SCHEMA}.member_homework work
            left join lateral (
                select min(outcome.result) as result,
                       min(outcome.comment) filter (where outcome.result in ('reject', '不通过')) as reason
                from {SCHEMA}.presentation_result outcome
                join {SCHEMA}.submission item using (submission_id)
                where item.submission_id = :sid and item.submission_id = work.submission_id
                  and item.student_account_id = :aid and item.course_id = :cid
                  and item.assignment_id = work.assignment_id
                having count(*) = 1
            ) report on true
            where account_id = :aid and course_id = :cid
              and (submission_id = :sid or publication in ('published', '已发布'))
            order by coalesce(submission_id = :sid, false) desc, assignment_id, submission_id
            limit 1
        """), {"aid": account_id, "cid": course["course_id"],
                "sid": course["submission_id"]}).mappings().first()
        if homework is None and service_drafts.uses_service_drafts(connection):
            # 课程已配置大作业但尚未发布、也还没有本人提交时，学习页仍按原型展示未提交摘要。
            draft = connection.execute(sa.text(f"""
                select assignment_id, name, status as publication
                from {SCHEMA}.assignment
                where course_id = :cid and status in ('draft', '草稿')
                order by created_at desc, assignment_id
                limit 1
            """), {"cid": course["course_id"]}).mappings().first()
            if draft is not None:
                homework = {**draft, 'submission_id': None, 'is_current': False,
                            'status': '未提交', 'passed': False, 'rejected': False, 'reason': None}

        stage = normalize_homework_status(homework['status']) if homework else None
        report_rejection = None
        if homework and homework['rejected']:
            report_rejection = {'reason': (homework['reason'] or '').strip() or None}
        review_comment = None
        schedule = None
        if homework and (homework['passed'] or stage in ('approved', 'rejected', 'scheduled')):
            review_comment = connection.execute(sa.text(f"""
                select review.comment from {SCHEMA}.material_review review
                join {SCHEMA}.submission item using (submission_id)
                where item.submission_id = :sid and item.student_account_id = :aid
                  and item.course_id = :cid and item.assignment_id = :assignment
            """), {'sid': course['submission_id'], 'aid': account_id, 'cid': course['course_id'],
                   'assignment': homework['assignment_id']}).scalar_one_or_none()

        if homework and (homework['passed'] or stage == 'scheduled'):
            schedule = connection.execute(sa.text(f"""
                select plan.batch as "batchName", (plan.scheduled_at at time zone 'Asia/Shanghai')::date as date,
                       {local_report_period('plan.scheduled_at')} as period,
                       (assistant.personal).name as "assistantName"
                from {SCHEMA}.presentation_schedule plan join {SCHEMA}.submission item using (submission_id)
                left join {SCHEMA}.account assistant on assistant.account_id = plan.presentation_ta_account_id
                where plan.published and plan.submission_id = :sid and item.student_account_id = :aid
                  and item.course_id = :cid and item.assignment_id = :assignment
            """), {'sid': course['submission_id'], 'aid': account_id, 'cid': course['course_id'],
                   'assignment': homework['assignment_id']}).mappings().one_or_none()

        chapter_items = []
        for chapter in chapters:
            # 在一条查询中取任务状态和版本，避免并发写入使两者来自不同快照。
            tasks = connection.execute(sa.text(f"""
                select t.task_id, t.name, coalesce(t.description, '') as description,
                       t.requirement, coalesce(p.done, false) as done,
                       coalesce(r.version, 0) as version
                from {SCHEMA}.task t
                left join {SCHEMA}.task_progress p
                    on p.course_id = t.course_id and p.chapter_id = t.chapter_id
                    and p.task_id = t.task_id and p.account_id = :aid
                left join {SCHEMA}.chapter_revision r
                    on r.course_id = t.course_id and r.chapter_id = t.chapter_id and r.account_id = :aid
                where t.course_id = :cid and t.chapter_id = :hid order by t.pos
            """), {"aid": account_id, "cid": course["course_id"],
                    "hid": chapter["chapter_id"]}).mappings().all()

            # 展示进度只看必做，整章完成和原计数仍看所有任务。
            task_items = [
                {
                    "id": str(task["task_id"]),
                    "requirement": task['requirement'] if task['requirement'] in ('required', 'optional') else None,
                    "name": task["name"],
                    "description": task["description"],
                    "done": task["done"],
                }
                for task in tasks
            ]
            done_count = sum(1 for task in task_items if task["done"])
            total = len(task_items)
            required = [task for task in tasks if task["requirement"] == "required"]
            completed_required = sum(task["done"] for task in required)
            percent = round_half_up(Fraction(completed_required * 100, len(required))) if required else 0

            # 没有独立小节数据，仍保留前端约定的 sections 层级。
            chapter_items.append({
                "id": str(chapter["chapter_id"]),
                "name": chapter["name"],
                "version": tasks[0]["version"] if tasks else 0,
                "sections": [{
                    "id": str(chapter["chapter_id"]),
                    "name": chapter["name"],
                    "topic": "",
                    "tasks": task_items,
                }],
                "completedTasks": done_count,
                "totalTasks": total,
                "completedRequiredTasks": completed_required,
                "totalRequiredTasks": len(required),
                "completed": total > 0 and done_count == total,
                "progressPercent": percent,
            })

        result.append({
            "id": str(course["course_id"]),
            "name": course["name"],
            "level": course["level"],
            "teacher": course["teacher_name"] or "",
            "ta": course["ta_name"] or "",
            "resources": [
                {"name": m["name"], "url": m["url"], "code": m["code"]} for m in materials
            ],
            "courseCompleted": course['account_completed'],
            "courseFinishedAt": course['account_finished_at'],
            "homework": (
                {"accountId": account_id, "assignmentId": str(homework["assignment_id"]),
                 "submissionId": homework['submission_id'] if homework['is_current'] else None,
                 "name": homework["name"],
                 "reportPassed": homework['passed'], "reportRejection": report_rejection,
                  "resubmitFrom": (homework['submission_id'] if allow_resubmit and stage == 'rejected'
                                   and homework['publication'] in ('published', '已发布', 'draft', '草稿')
                                   and not homework['passed']
                                   else None),
                  "status": display_homework_status(homework["status"]) or "", "url": "", "reviewComment": review_comment,
                  "schedule": schedule}
                if homework else None
            ),
            "chapters": chapter_items,
        })
    return result


def _locked_courses(request: Request, connection, account_id: str) -> set[str] | None:
    """按本人提交依据锁定必做，未接入申请数据时不把未知当作可写。"""
    reader = getattr(request.app.state, 'application_reader', None)
    if reader is None:
        return None
    try:
        return reader.locked_courses(connection, account_id)
    except sa.exc.SQLAlchemyError:
        raise HTTPException(503, '等级申请范围暂不可用') from None


def _build(connection, account_id: str, *, allow_resubmit: bool = False, locked: set[str] | None = None) -> dict:
    """按固定等级分组并聚合各层进度。

    Args:
        connection: 读取目录和进度的数据库连接；写接口传入当前事务的连接。
        account_id: 学员账号 ID。
        allow_resubmit: 本次读取是否开放本人退回申请的重提入口。
        locked: 本人已成功申请的课程集合，未接入时为 None。

    Returns:
        含本人草稿分区和全部等级的进度字典；没有课程的等级也保留，进度为 0。
    """
    courses = _catalogue(connection, account_id, allow_resubmit=allow_resubmit)
    buckets: dict[str, list[dict]] = {key: [] for key, _ in LEVELS}
    totals = {key: Fraction() for key, _ in LEVELS}
    for course in courses:
        key = LEVEL_ALIASES.get(course["level"], "basic")
        chapters = course['chapters']
        course_percent = course_percentage(
            (chapter['completedRequiredTasks'], chapter['totalRequiredTasks']) for chapter in chapters
        )
        totals[key] += course_percent
        buckets[key].append({
            "id": course["id"],
            "name": course["name"],
            "teacher": course["teacher"],
            "ta": course["ta"],
            "resources": course["resources"],
            **({"homework": course["homework"]} if course["homework"] else {}),
            "progressPercent": round_half_up(course_percent),
            "requiredTasksLocked": course['id'] in locked if locked is not None else None,
            "courseCompleted": course.get('courseCompleted'),
            "courseFinishedAt": course.get('courseFinishedAt'),
            "chapters": chapters,
        })

    levels = []
    for key, name in LEVELS:
        items = buckets[key]
        percent = round_half_up(totals[key] / len(items)) if items else 0
        levels.append({
            "id": key,
            "name": name,
            "locked": False,
            "progressPercent": percent,
            "courses": items,
        })
    return {"draftScope": account_id, "levels": levels}


@router.get('', operation_id='readProgress', response_model=Progress, response_model_exclude_unset=True)
def read_progress(request: Request, response: Response) -> dict:
    """返回当前学员的完整学习进度快照。"""
    account_id = current_account(request)

    response.headers['Cache-Control'] = 'no-store'
    settings = request.app.state.settings
    engine = accounts.engine_for(settings)
    with engine.connect() as connection:
        enabled = all(getattr(request.app.state, key, None) is not None for key in ('round_store', 'material_store'))
        return _build(connection, account_id, allow_resubmit=enabled,
                      locked=_locked_courses(request, connection, account_id))


def _chapter_result(connection, account_id: str, course_id: str, chapter_id: str,
                    locked: set[str] | None = None) -> dict:
    """复用完整进度的统计口径，生成写接口的响应。

    Args:
        connection: 当前写入事务的数据库连接，用于读取本次更新后的进度。
        account_id: 学员账号 ID。
        course_id: 目标章节所属的课程 ID。
        chapter_id: 要返回最新进度的章节 ID。
        locked: 当前事务读到的本人等级申请课程范围。

    Returns:
        目标章节的完整状态及其所属课程、等级的进度摘要。

    Raises:
        HTTPException: 学员的可见目录中没有匹配的章节时返回 404。
    """
    payload = _build(connection, account_id, locked=locked)
    for level in payload["levels"]:
        for course in level["courses"]:
            if course["id"] != course_id:
                continue
            for chapter in course["chapters"]:
                if chapter["id"] != chapter_id:
                    continue
                return {
                    "chapter": chapter,
                    "course": {key: course[key] for key in (
                        'id', 'progressPercent', 'courseCompleted', 'courseFinishedAt', 'requiredTasksLocked')},
                    "level": {"id": level["id"], "progressPercent": level["progressPercent"]},
                }
    raise HTTPException(status_code=404, detail="章节不存在或不可见")


def _set_tasks(connection, account_id: str, course_id: str, chapter_id: str, task_ids: list[str], done: bool) -> None:
    """在调用方的事务中写入一组任务的完成状态。

    Args:
        connection: 当前写入事务的数据库连接。
        account_id: 学员账号 ID。
        course_id: 任务所属的课程 ID。
        chapter_id: 任务所属的章节 ID。
        task_ids: 同一章节内要更新的任务 ID 列表。
        done: 这些任务要设置成的完成状态。
    """
    for task_id in task_ids:
        connection.execute(sa.text(f"""
            insert into {SCHEMA}.task_progress (account_id, course_id, chapter_id, task_id, done, updated_at)
            values (:aid, :cid, :hid, :tid, :done, now())
            on conflict (account_id, course_id, chapter_id, task_id)
            do update set done = excluded.done, updated_at = now()
        """), {"aid": account_id, "cid": course_id, "hid": chapter_id, "tid": task_id, "done": done})


def _bump_version(connection, account_id: str, course_id: str, chapter_id: str) -> int:
    """随任务进度更新推进学员的章节版本。

    Args:
        connection: 与任务写入共用的事务连接。
        account_id: 学员账号 ID。
        course_id: 章节所属的课程 ID。
        chapter_id: 要更新版本的章节 ID。

    Returns:
        新版本号；初次写入为 1，后续在原版本号上加 1。
    """
    return connection.scalar(sa.text(f"""
        insert into {SCHEMA}.chapter_revision (account_id, course_id, chapter_id, version)
        values (:aid, :cid, :hid, 1)
        on conflict (account_id, course_id, chapter_id)
        do update set version = {SCHEMA}.chapter_revision.version + 1
        returning version
    """), {"aid": account_id, "cid": course_id, "hid": chapter_id})


def _version(connection, account_id: str, course_id: str, chapter_id: str) -> int:
    """读取该学员的章节版本，供写入前比对。

    Args:
        connection: 查询版本的数据库连接。
        account_id: 学员账号 ID。
        course_id: 章节所属的课程 ID。
        chapter_id: 要查询版本的章节 ID。

    Returns:
        当前版本号；未创建版本记录时为 0。
    """
    value = connection.scalar(sa.text(f"""
        select version from {SCHEMA}.chapter_revision
        where account_id = :aid and course_id = :cid and chapter_id = :hid
    """), {"aid": account_id, "cid": course_id, "hid": chapter_id})
    return int(value or 0)


def _tasks_of(connection, course_id: str, chapter_id: str) -> list[dict]:
    """列出本章的全部任务，与进度统计使用相同范围。"""
    return [dict(row) for row in connection.execute(sa.text(f"""
        select task_id, requirement from {SCHEMA}.task
        where course_id = :cid and chapter_id = :hid order by pos
    """), {"cid": course_id, "hid": chapter_id}).mappings().all()]


def _done_ids(connection, account_id: str, course_id: str, chapter_id: str) -> set[str]:
    """返回按学员、课程和章节限定的已完成任务 ID 集合。"""
    rows = connection.execute(sa.text(f"""
        select task_id from {SCHEMA}.task_progress
        where account_id = :aid and course_id = :cid and chapter_id = :hid and done
    """), {"aid": account_id, "cid": course_id, "hid": chapter_id}).mappings().all()
    return {str(row['task_id']) for row in rows}


def _course_of_chapter(connection, chapter_id: str, account_id: str, course_id: str | None = None) -> str:
    """通过学员的选课记录确认章节可见。

    Args:
        connection: 查询选课记录和章节的数据库连接。
        chapter_id: 要校验的章节 ID。
        account_id: 学员账号 ID。
        course_id: 新客户端传入所属课程。省略时要求章节在本人课程中唯一。

    Returns:
        章节所属课程的字符串 ID。

    Raises:
        HTTPException: 章节不存在、归属不唯一或未选该课程时返回 404。
    """
    course_filter = 'and h.course_id = :cid' if course_id is not None else ''
    course_ids = connection.execute(sa.text(f"""
        select h.course_id from {SCHEMA}.chapter h
        join {SCHEMA}.enrollment e on e.course_id = h.course_id and e.account_id = :aid
        where h.chapter_id = :hid {course_filter} limit 2
    """), {"hid": chapter_id, "aid": account_id, "cid": course_id}).scalars().all()
    # 旧接口仅传章节 ID；跨课程重名时不能任意选一门课更新。
    if len(course_ids) != 1:
        raise HTTPException(status_code=404, detail="章节不存在或不可见")
    return str(course_ids[0])


def _lock_progress(connection, account_id: str) -> None:
    """为本服务的同一学员进度写入取得事务锁。"""
    # 库内触发器会回写整个账号的派生集合，不能仅按章隔离并发写入。
    connection.execute(sa.text("select pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                       {"key": f"{SCHEMA}:learning-progress:{account_id}"})


def change_learning_tasks(connection, request: Request, account_id: str, course_id: str | None,
                          chapter_id: str, task_id: str | None, body: CompletionBody):
    """在已持有本人事务锁的连接上统一校验学习页与关联待办的任务变更。

    Returns:
        核实的课程编号与申请锁定范围，供调用方在提交前读取最新结果。
    """
    course_id = _course_of_chapter(connection, chapter_id, account_id, course_id)
    rows = _tasks_of(connection, course_id, chapter_id)
    tasks = [str(row['task_id']) for row in rows]
    if task_id is not None:
        if task_id not in tasks:
            raise HTTPException(status_code=404, detail="任务不存在")
        tasks = [task_id]
    elif not tasks:
        raise HTTPException(status_code=422, detail="本章没有任务")
    required = {str(row['task_id']) for row in rows if row['requirement'] == 'required'}
    locked = _locked_courses(request, connection, account_id)
    if required.intersection(tasks):
        if locked is None:
            raise HTTPException(503, '等级申请范围暂不可用')
        if course_id in locked:
            raise HTTPException(409, '等级申请已提交，必做任务已锁定')
    if task_id is None and body.completed:
        tasks = [task for task in tasks if task in required]

    # 比对每个目标任务；部分完成的整章取消仍需清掉已勾选项。
    done_ids = _done_ids(connection, account_id, course_id, chapter_id)
    changed = [item for item in tasks if (item in done_ids) != body.completed]
    if changed:
        if _version(connection, account_id, course_id, chapter_id) != body.expectedVersion:
            raise HTTPException(status_code=409, detail="章节进度已变化")
        _set_tasks(connection, account_id, course_id, chapter_id, changed, body.completed)
        _bump_version(connection, account_id, course_id, chapter_id)
    return course_id, locked


def _update_completion(chapter_id: str, body: CompletionBody, request: Request,
                       response: Response, course_id: str | None, task_id: str | None = None) -> dict:
    """为两个勾选入口统一执行归属、版本校验与事务写入。"""
    account_id = current_account(request)
    engine = accounts.engine_for(request.app.state.settings)
    with engine.begin() as connection:
        _lock_progress(connection, account_id)
        course_id, locked = change_learning_tasks(connection, request, account_id, course_id,
                                                  chapter_id, task_id, body)

        response.headers["Cache-Control"] = "no-store"
        return _chapter_result(connection, account_id, course_id, chapter_id, locked)


@router.put('/chapters/{chapter_id}/completion', operation_id='setChapter',
            response_model=UpdatedProgress, responses=WRITE_ERRORS)
def set_chapter(chapter_id: str, body: CompletionBody, request: Request, response: Response,
                course_id: CourseQuery = None) -> dict:
    """勾选整章只补必做，取消整章清空该章全部任务。"""
    return _update_completion(chapter_id, body, request, response, course_id)


@router.put('/chapters/{chapter_id}/tasks/{task_id}/completion', operation_id='setTask',
            response_model=UpdatedProgress, responses=WRITE_ERRORS)
def set_task(chapter_id: str, task_id: str, body: CompletionBody, request: Request, response: Response,
             course_id: CourseQuery = None) -> dict:
    """勾选或取消单个任务。"""
    return _update_completion(chapter_id, body, request, response, course_id, task_id)
