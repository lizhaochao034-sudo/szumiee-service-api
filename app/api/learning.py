"""学习进度接口（学生本人视角）。

数据来源：
  zg.course / zg.chapter / zg.task   培养目录
  zg.enrollment                      学员选课（决定能看到哪些课）
  zg.task_progress                   学员 × 任务的完成状态（本接口写入）
  zg.chapter_revision                学员 × 章节的版本号（并发控制）

进度算法与前端一致：章 = 已完成任务/任务总数；课程 = 各章均值；等级 = 各课程均值。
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
LEVELS = (("basic", "初阶"), ("mid", "中阶"), ("high", "高阶"), ("top", "卓越"))
LEVEL_ALIASES = {
    "初阶": "basic", "basic": "basic",
    "中阶": "mid", "mid": "mid",
    "高阶": "high", "high": "high",
    "卓越": "top", "top": "top",
}

router = APIRouter(prefix="/api/v1/me/learning-progress", tags=["learning-progress"])


def round_half_up(value: float) -> int:
    """四舍五入（Python 内建 round 是银行家舍入）。"""
    return int(floor(value + 0.5))


class CompletionBody(BaseModel):
    """勾选或取消：目标状态 + 上次读到的版本。"""

    completed: bool
    expectedVersion: int


def unauthorised() -> HTTPException:
    """未登录统一 401。"""
    return HTTPException(status_code=401, detail="请先登录")


def current_account(request: Request) -> str:
    """从会话 Cookie 取当前学员 ID，并校验库内会话仍有效。"""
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
    """读出该学员已选课程及其章节、任务、完成状态与版本。"""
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
    """按等级聚合课程，返回接口契约要求的层级结构。"""
    courses = _catalogue(connection, account_id)
    buckets: dict[str, list[dict]] = {key: [] for key, _ in LEVELS}
    for course in courses:
        key = LEVEL_ALIASES.get(course["level"], "basic")
        chapters = course.pop("chapters")
        percent = round_half_up(sum(c["progressPercent"] for c in chapters) / len(chapters)) if chapters else 0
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
    """课程所属等级键。"""
    level = connection.scalar(sa.text(
        f"select level from {SCHEMA}.course where course_id = :cid"
    ), {"cid": course_id})
    return LEVEL_ALIASES.get(level, "basic")


def _chapter_result(connection, account_id: str, course_id: str, chapter_id: str) -> dict:
    """单章的最新状态 + 课程/等级摘要，供写接口回包。"""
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
    """批量写入任务完成状态。"""
    for task_id in task_ids:
        connection.execute(sa.text(f"""
            insert into {SCHEMA}.task_progress (account_id, course_id, chapter_id, task_id, done, updated_at)
            values (:aid, :cid, :hid, :tid, :done, now())
            on conflict (account_id, course_id, chapter_id, task_id)
            do update set done = excluded.done, updated_at = now()
        """), {"aid": account_id, "cid": course_id, "hid": chapter_id, "tid": task_id, "done": done})


def _bump_version(connection, account_id: str, course_id: str, chapter_id: str) -> int:
    """章节版本 +1 并返回新值。"""
    return connection.scalar(sa.text(f"""
        insert into {SCHEMA}.chapter_revision (account_id, course_id, chapter_id, version)
        values (:aid, :cid, :hid, 1)
        on conflict (account_id, course_id, chapter_id)
        do update set version = {SCHEMA}.chapter_revision.version + 1
        returning version
    """), {"aid": account_id, "cid": course_id, "hid": chapter_id})


def _version(connection, account_id: str, course_id: str, chapter_id: str) -> int:
    """当前章节版本，不存在视为 0。"""
    value = connection.scalar(sa.text(f"""
        select version from {SCHEMA}.chapter_revision
        where account_id = :aid and course_id = :cid and chapter_id = :hid
    """), {"aid": account_id, "cid": course_id, "hid": chapter_id})
    return int(value or 0)


def _tasks_of(connection, course_id: str, chapter_id: str) -> list[dict]:
    """章节下的全部任务（本轮所有任务均计入进度）。"""
    return [dict(row) for row in connection.execute(sa.text(f"""
        select task_id, name from {SCHEMA}.task
        where course_id = :cid and chapter_id = :hid order by pos
    """), {"cid": course_id, "hid": chapter_id}).mappings().all()]


def _done_ids(connection, account_id: str, course_id: str, chapter_id: str) -> set[str]:
    """该学员在此章已完成的任务集合。"""
    rows = connection.execute(sa.text(f"""
        select task_id from {SCHEMA}.task_progress
        where account_id = :aid and course_id = :cid and chapter_id = :hid and done
    """), {"aid": account_id, "cid": course_id, "hid": chapter_id}).mappings().all()
    return {row["task_id"] for row in rows}


def _course_of_chapter(connection, chapter_id: str, account_id: str) -> str:
    """校验章节属于该学员已选课程，返回课程 ID。"""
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
        done_ids = _done_ids(connection, account_id, course_id, chapter_id)
        if (task_id in done_ids) != body.completed:
            if _version(connection, account_id, course_id, chapter_id) != body.expectedVersion:
                raise HTTPException(status_code=409, detail="章节进度已变化")
            _set_tasks(connection, account_id, course_id, chapter_id, [task_id], body.completed)
            _bump_version(connection, account_id, course_id, chapter_id)
        response.headers["Cache-Control"] = "no-store"
        return _chapter_result(connection, account_id, course_id, chapter_id)
