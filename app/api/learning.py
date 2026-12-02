"""查询和更新当前学员的学习进度。

zg.enrollment 决定培养目录的可见范围；zg.task_progress 记录任务完成状态，
zg.chapter_revision 为写入时的版本校验提供依据。

章节进度按全部任务的完成比例计算，课程取各章节进度的均值，等级取各课程进度的均值。
"""

from __future__ import annotations

import os
from math import floor

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.core import accounts
from app.core.security import read_token

SCHEMA = os.environ.get("BUSINESS_SCHEMA", "zg")

# 同时兼容目录中已有的中文等级名称和英文键。
LEVELS = (("basic", "初阶"), ("mid", "中阶"), ("high", "高阶"), ("top", "卓越"))
LEVEL_ALIASES = {
    "初阶": "basic", "basic": "basic",
    "中阶": "mid", "mid": "mid",
    "高阶": "high", "high": "high",
    "卓越": "top", "top": "top",
}

router = APIRouter(prefix="/api/v1/me/learning-progress", tags=["learning-progress"])


def round_half_up(value: float) -> int:
    """对进度数值四舍五入，避免内置 round 在中点取最近偶数。

    Args:
        value: 尚未取整的进度百分比。

    Returns:
        取整后的百分比，恰好相差 0.5 时向上取整。
    """
    return int(floor(value + 0.5))


class CompletionBody(BaseModel):
    """勾选或取消：目标状态 + 上次读到的版本。"""

    completed: bool
    expectedVersion: int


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

    claims = read_token(request.cookies.get("service_session", ""), secret)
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


def _catalogue(connection, account_id: str) -> list[dict]:
    """组装学员已选课程的目录和章节进度。

    Args:
        connection: 查询目录和学员进度的数据库连接。
        account_id: 用于限定选课范围和进度归属的学员账号 ID。

    Returns:
        按课程名称排序的记录列表，包含课程资料、大作业和带版本号的章节进度。
    """
    courses = connection.execute(sa.text(f"""
        select c.course_id, c.name, c.level,
               t.name as teacher_name, a.name as ta_name,
               e.assistant_account_id
        from {SCHEMA}.course c
        join {SCHEMA}.enrollment e on e.course_id = c.course_id
        left join {SCHEMA}.account t on t.account_id = c.teacher_id
        left join {SCHEMA}.account a on a.account_id = e.assistant_account_id
        where e.account_id = :aid
        order by c.name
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
        homework = connection.execute(sa.text(f"""
            select name, status from {SCHEMA}.assignment where course_id = :cid limit 1
        """), {"cid": course["course_id"]}).mappings().first()

        chapter_items = []
        for chapter in chapters:
            tasks = connection.execute(sa.text(f"""
                select task_id, name, coalesce(description, '') as description,
                       coalesce(counts_toward_progress, true) as counts
                from {SCHEMA}.task
                where course_id = :cid and chapter_id = :hid order by pos
            """), {"cid": course["course_id"], "hid": chapter["chapter_id"]}).mappings().all()
            done_rows = connection.execute(sa.text(f"""
                select task_id from {SCHEMA}.task_progress
                where account_id = :aid and course_id = :cid and chapter_id = :hid and done
            """), {"aid": account_id, "cid": course["course_id"], "hid": chapter["chapter_id"]}).mappings().all()
            done_ids = {row["task_id"] for row in done_rows}
            version = connection.scalar(sa.text(f"""
                select version from {SCHEMA}.chapter_revision
                where account_id = :aid and course_id = :cid and chapter_id = :hid
            """), {"aid": account_id, "cid": course["course_id"], "hid": chapter["chapter_id"]})

            # 当前口径按整章任务计算，不按 counts_toward_progress 过滤。
            task_items = [
                {
                    "id": task["task_id"],
                    "name": task["name"],
                    "description": task["description"],
                    "done": task["task_id"] in done_ids,
                }
                for task in tasks
            ]
            done_count = sum(1 for task in task_items if task["done"])
            total = len(task_items)
            percent = round_half_up(done_count / total * 100) if total else 0

            # 没有独立小节数据，仍保留前端约定的 sections 层级。
            chapter_items.append({
                "id": chapter["chapter_id"],
                "name": chapter["name"],
                "version": int(version or 0),
                "sections": [{
                    "id": chapter["chapter_id"],
                    "name": chapter["name"],
                    "topic": "",
                    "tasks": task_items,
                }],
                "completedTasks": done_count,
                "totalTasks": total,
                "completed": total > 0 and done_count == total,
                "progressPercent": percent,
                "_course_id": course["course_id"],
            })

        result.append({
            "id": course["course_id"],
            "name": course["name"],
            "level": course["level"],
            "teacher": course["teacher_name"] or "",
            "ta": course["ta_name"] or "",
            "resources": [
                {"name": m["name"], "url": m["url"], "code": m["code"]} for m in materials
            ],
            "homework": (
                {"name": homework["name"], "status": homework["status"] or "", "url": ""}
                if homework else None
            ),
            "chapters": chapter_items,
        })
    return result


def _build(connection, account_id: str) -> dict:
    """按固定等级分组并聚合各层进度。

    Args:
        connection: 读取目录和进度的数据库连接；写接口传入当前事务的连接。
        account_id: 学员账号 ID。

    Returns:
        含全部等级的进度字典；没有课程的等级也保留，进度为 0。
    """
    courses = _catalogue(connection, account_id)
    buckets: dict[str, list[dict]] = {key: [] for key, _ in LEVELS}
    for course in courses:
        key = LEVEL_ALIASES.get(course["level"], "basic")
        chapters = course.pop("chapters")
        percent = round_half_up(sum(c["progressPercent"] for c in chapters) / len(chapters)) if chapters else 0

        # 章节已嵌套在所属课程下，不对外返回内部课程键。
        for chapter in chapters:
            chapter.pop("_course_id", None)
        buckets[key].append({
            "id": course["id"],
            "name": course["name"],
            "teacher": course["teacher"],
            "ta": course["ta"],
            "resources": course["resources"],
            **({"homework": course["homework"]} if course["homework"] else {}),
            "progressPercent": percent,
            "chapters": chapters,
        })

    levels = []
    for key, name in LEVELS:
        items = buckets[key]
        percent = round_half_up(sum(c["progressPercent"] for c in items) / len(items)) if items else 0
        levels.append({
            "id": key,
            "name": name,
            "locked": False,
            "progressPercent": percent,
            "courses": items,
        })
    return {"levels": levels}


@router.get("")
def read_progress(request: Request) -> dict:
    """返回当前学员的完整学习进度快照。"""
    account_id = current_account(request)

    settings = request.app.state.settings
    engine = accounts.engine_for(settings)
    with engine.connect() as connection:
        return _build(connection, account_id)


def _level_of(connection, course_id: str) -> str:
    """查询课程并将等级归一为接口使用的键。

    Args:
        connection: 查询课程的数据库连接。
        course_id: 课程 ID。

    Returns:
        归一后的等级键；课程不存在或等级无法识别时使用 basic。
    """
    level = connection.scalar(sa.text(
        f"select level from {SCHEMA}.course where course_id = :cid"
    ), {"cid": course_id})
    return LEVEL_ALIASES.get(level, "basic")


def _chapter_result(connection, account_id: str, course_id: str, chapter_id: str) -> dict:
    """复用完整进度的统计口径，生成写接口的响应。

    Args:
        connection: 当前写入事务的数据库连接，用于读取本次更新后的进度。
        account_id: 学员账号 ID。
        course_id: 目标章节所属的课程 ID。
        chapter_id: 要返回最新进度的章节 ID。

    Returns:
        目标章节的完整状态及其所属课程、等级的进度摘要。

    Raises:
        HTTPException: 学员的可见目录中没有匹配的章节时返回 404。
    """
    payload = _build(connection, account_id)
    for level in payload["levels"]:
        for course in level["courses"]:
            if course["id"] != course_id:
                continue
            for chapter in course["chapters"]:
                if chapter["id"] != chapter_id:
                    continue
                return {
                    "chapter": chapter,
                    "course": {"id": course["id"], "progressPercent": course["progressPercent"]},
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
        select task_id, name from {SCHEMA}.task
        where course_id = :cid and chapter_id = :hid order by pos
    """), {"cid": course_id, "hid": chapter_id}).mappings().all()]


def _done_ids(connection, account_id: str, course_id: str, chapter_id: str) -> set[str]:
    """返回按学员、课程和章节限定的已完成任务 ID 集合。"""
    rows = connection.execute(sa.text(f"""
        select task_id from {SCHEMA}.task_progress
        where account_id = :aid and course_id = :cid and chapter_id = :hid and done
    """), {"aid": account_id, "cid": course_id, "hid": chapter_id}).mappings().all()
    return {row["task_id"] for row in rows}


def _course_of_chapter(connection, chapter_id: str, account_id: str) -> str:
    """通过学员的选课记录确认章节可见。

    Args:
        connection: 查询选课记录和章节的数据库连接。
        chapter_id: 要校验的章节 ID。
        account_id: 学员账号 ID。

    Returns:
        章节所属课程的字符串 ID。

    Raises:
        HTTPException: 章节不存在或学员未选该课程时统一返回 404。
    """
    course_id = connection.scalar(sa.text(f"""
        select h.course_id from {SCHEMA}.chapter h
        join {SCHEMA}.enrollment e on e.course_id = h.course_id and e.account_id = :aid
        where h.chapter_id = :hid
    """), {"hid": chapter_id, "aid": account_id})
    if course_id is None:
        raise HTTPException(status_code=404, detail="章节不存在或不可见")
    return str(course_id)


@router.put("/chapters/{chapter_id}/completion")
def set_chapter(chapter_id: str, body: CompletionBody, request: Request, response: Response) -> dict:
    """勾选或取消整章：全部任务一起改。"""
    account_id = current_account(request)
    engine = accounts.engine_for(request.app.state.settings)
    with engine.begin() as connection:
        course_id = _course_of_chapter(connection, chapter_id, account_id)
        tasks = _tasks_of(connection, course_id, chapter_id)
        if not tasks:
            raise HTTPException(status_code=422, detail="本章没有任务")

        ids = [task["task_id"] for task in tasks]
        done_ids = _done_ids(connection, account_id, course_id, chapter_id)
        current = len(done_ids) == len(ids)

        # 按整章是否全部完成来判断；未全完成且请求取消时不清除部分勾选。
        if current != body.completed:
            if _version(connection, account_id, course_id, chapter_id) != body.expectedVersion:
                raise HTTPException(status_code=409, detail="章节进度已变化")
            _set_tasks(connection, account_id, course_id, chapter_id, ids, body.completed)
            _bump_version(connection, account_id, course_id, chapter_id)

        response.headers["Cache-Control"] = "no-store"
        return _chapter_result(connection, account_id, course_id, chapter_id)


@router.put("/chapters/{chapter_id}/tasks/{task_id}/completion")
def set_task(chapter_id: str, task_id: str, body: CompletionBody, request: Request, response: Response) -> dict:
    """勾选或取消单个任务。"""
    account_id = current_account(request)
    engine = accounts.engine_for(request.app.state.settings)
    with engine.begin() as connection:
        course_id = _course_of_chapter(connection, chapter_id, account_id)
        tasks = {task["task_id"] for task in _tasks_of(connection, course_id, chapter_id)}
        if task_id not in tasks:
            raise HTTPException(status_code=404, detail="任务不存在")

        # 目标状态已达成时直接返回进度，不让旧版本号拒绝重复操作。
        done_ids = _done_ids(connection, account_id, course_id, chapter_id)
        if (task_id in done_ids) != body.completed:
            if _version(connection, account_id, course_id, chapter_id) != body.expectedVersion:
                raise HTTPException(status_code=409, detail="章节进度已变化")
            _set_tasks(connection, account_id, course_id, chapter_id, [task_id], body.completed)
            _bump_version(connection, account_id, course_id, chapter_id)

        response.headers["Cache-Control"] = "no-store"
        return _chapter_result(connection, account_id, course_id, chapter_id)
