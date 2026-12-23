"""在真实 certification 表中提交初始等级申请并办理部长初审。"""

from datetime import datetime, timezone
import json
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
import sqlalchemy as sa

from app.api.account_route_snapshot import AccountRouteSnapshot
from app.api.certification import (
    AccountApplicationReader,
    ApplicationStore,
    CourseCondition,
    CurrentApplication,
    LevelKey,
    LevelReceipt,
    PendingApplication,
    RouteAssignment,
    RouteSnapshot,
)
from app.api.learning import LEVEL_ALIASES, LEVELS, SCHEMA


def _from_epoch_ms(value) -> datetime | None:
    """把真实库的毫秒时间戳读成带时区时间，缺失或非法值返回空。"""
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc) if value is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _evidence_snapshot(evidence: tuple[CourseCondition, ...]) -> str:
    """将申请时的逐课依据保存为可回放的 JSON，不包含姓名等个人资料。"""
    return json.dumps([
        {'courseId': item.course_id, 'completed': item.completed,
         'finishedAt': item.finished_at.isoformat() if item.finished_at is not None else None}
        for item in evidence
    ], ensure_ascii=False)


def _stored_evidence(value: Any) -> tuple[CourseCondition, ...] | None:
    """只恢复结构完整的本人申请依据，不明格式不参与初审。"""
    if not isinstance(value, list) or not value:
        return None
    result = []
    for entry in value:
        if not isinstance(entry, dict) or entry.get('completed') is not True:
            return None
        course = entry.get('courseId')
        finished = entry.get('finishedAt')
        if not isinstance(course, str) or not course.strip():
            return None
        if finished is not None:
            if not isinstance(finished, str):
                return None
            try:
                finished_at = datetime.fromisoformat(finished)
            except ValueError:
                return None
            if finished_at.tzinfo is None:
                return None
        else:
            finished_at = None
        result.append(CourseCondition(course, True, finished_at))
    if len({item.course_id for item in result}) != len(result):
        return None
    return tuple(result)


class AccountApplicationStore(AccountApplicationReader):
    """在真实 schema 中保存本人申请、逐课证据和初审结果。"""

    def __init__(self):
        self._snapshot = AccountRouteSnapshot()

    def locked_courses(self, connection, account_id: str) -> set[str] | None:
        """所有已提交申请对应的课程证据继续锁定；缺证据时返回未知。"""
        rows = connection.execute(sa.text(f"""
            select item.certification_id, material.course_id
            from {SCHEMA}.certification item
            left join {SCHEMA}.certification_application_material material
              on material.certification_id = item.certification_id and material.student_id = item.student_id
            where item.student_id = :aid
            order by item.certification_id, material.course_id
        """), {'aid': account_id}).mappings().all()
        if not rows:
            return set()
        courses: set[str] = set()
        by_certification: dict[str, set[str]] = {}
        for row in rows:
            if row['course_id'] is None:
                return None
            courses.add(row['course_id'])
            by_certification.setdefault(row['certification_id'], set()).add(row['course_id'])
        return courses if all(by_certification.values()) else None

    def find(self, connection, account_id: str, request_key: str) -> LevelReceipt | None:
        """按本人操作键读取首次成功申请，不把其他账号的同键当作重试。"""
        row = connection.execute(sa.text(f"""
            select receipt.certification_id, receipt.level, item.submitted_at
            from service_storage.certification_application_receipt receipt
            join {SCHEMA}.certification item using (certification_id)
            where receipt.account_id = :aid and receipt.request_key = :key
              and item.student_id = :aid
        """), {'aid': account_id, 'key': request_key}).mappings().one_or_none()
        if row is None:
            return None
        submitted = _from_epoch_ms(row['submitted_at'])
        if submitted is None:
            return None
        return LevelReceipt(id=str(row['certification_id']), level=row['level'], submittedAt=submitted)

    def has_record(self, connection, account_id: str, level: LevelKey) -> bool:
        """仅在已有未驳回的同等级记录时禁止再次初次申请。"""
        level_name = dict(LEVELS)[level]
        return bool(connection.execute(sa.text(f"""
            select exists (
                select 1 from {SCHEMA}.certification
                where student_id = :aid and level = :level and status <> 'rejected'
            )
        """), {'aid': account_id, 'level': level_name}).scalar())

    def current(self, connection, account_id: str) -> list[CurrentApplication]:
        """按等级只返回最新一次申请，驳回后的新申请不把旧记录拼进当前状态。"""
        latest: dict[str, CurrentApplication] = {}
        other: dict[str, CurrentApplication] = {}
        for item in super().current(connection, account_id):
            key = item.level or f'__unknown__:{item.id}'
            target = latest if item.level is not None else other
            target.pop(key, None)
            target[key] = item
        return list(latest.values()) + list(other.values())

    def lock_snapshot(self, connection, account_id: str) -> RouteSnapshot:
        """锁定账号后读取路线发布快照，保持提交依据与账号一致。"""
        connection.execute(sa.text(f"""
            select account_id from {SCHEMA}.account where account_id = :aid for update
        """), {'aid': account_id}).one()
        return self._snapshot(connection, account_id)

    def pending(self, connection, identifier: str | None = None) -> list[PendingApplication]:
        """读取待初审真实记录；缺元数据或证据不齐的旧记录保留为待核对。"""
        clause = 'for update of item' if identifier is not None else ''
        params: dict[str, Any] = {}
        condition = ''
        if identifier is not None:
            condition = ' and item.certification_id = :identifier'
            params['identifier'] = identifier
        rows = connection.execute(sa.text(f"""
            select item.certification_id, item.student_id, item.level, item.submitted_at,
                   meta.certification_id is not null as has_meta,
                   meta.route_id, meta.release, meta.evidence as stored_evidence
            from {SCHEMA}.certification item
            left join service_storage.certification_application_receipt meta
              on meta.certification_id = item.certification_id and meta.account_id = item.student_id
            where item.status = 'submitted' and item.minister_at is null {condition}
            order by item.submitted_at, item.certification_id {clause}
        """), params).mappings().all()
        if not rows:
            return []
        ids = [row['certification_id'] for row in rows]
        materials = connection.execute(sa.text(f"""
            select certification_id, course_id from {SCHEMA}.certification_application_material
            where certification_id = any(:ids) order by certification_id, course_id
        """), {'ids': ids}).mappings().all()
        actual: dict[str, list[str]] = {}
        for material in materials:
            actual.setdefault(material['certification_id'], []).append(material['course_id'])
        result = []
        for row in rows:
            level = LEVEL_ALIASES.get(str(row['level']))
            submitted = _from_epoch_ms(row['submitted_at'])
            if level is None or submitted is None:
                continue
            evidence: tuple[CourseCondition, ...] = ()
            assignment = RouteAssignment(row['student_id'], row['route_id'] or '', row['release'] or '')
            if row['has_meta'] and level in ('basic', 'mid'):
                stored = _stored_evidence(row['stored_evidence'])
                recorded = actual.get(row['certification_id'], [])
                if (stored is not None and len(recorded) == len(stored)
                        and set(recorded) == {item.course_id for item in stored}):
                    evidence = stored
            if not row['route_id']:
                snapshot = self._snapshot(connection, row['student_id'])
                if snapshot.assignments:
                    assignment = snapshot.assignments[0]
            result.append(PendingApplication(str(row['certification_id']), assignment, level, submitted, evidence))
        return result

    def forward(self, connection, identifier: str, manager_id: str) -> datetime | None:
        """只把真实 submitted 申请转为 minister_approved，不替代后台终审。"""
        reviewed = connection.execute(sa.text(f"""
            update {SCHEMA}.certification item
            set status = 'minister_approved', minister_id = :manager,
                minister_name = (select (account.personal).name from {SCHEMA}.account account
                                 where account.account_id = :manager),
                minister_at = (extract(epoch from clock_timestamp()) * 1000)::bigint
            where item.certification_id = :identifier and item.status = 'submitted'
              and item.minister_at is null
            returning item.minister_at
        """), {'identifier': identifier, 'manager': manager_id}).scalar_one_or_none()
        return _from_epoch_ms(reviewed)

    def create(self, connection, body, assignment: RouteAssignment,
               evidence: tuple[CourseCondition, ...]) -> LevelReceipt:
        """写一份真实待初审申请、逐课证据及本服务幂等回执。"""
        if body.accountId != assignment.account_id or not evidence:
            raise HTTPException(409, '申请依据不完整，请重新读取等级条件')
        level_name = dict(LEVELS)[body.level]
        course_ids = [item.course_id for item in evidence]
        submissions = connection.execute(sa.text(f"""
            select course_id, submission_id from {SCHEMA}.enrollment_data
            where account_id = :aid and course_id = any(:courses)
        """), {'aid': body.accountId, 'courses': course_ids}).mappings().all()
        by_course = {row['course_id']: row['submission_id'] for row in submissions}
        if any(not by_course.get(course_id) for course_id in course_ids):
            raise HTTPException(409, '申请材料依据不完整，请联系工作人员核对')
        previous = connection.execute(sa.text(f"""
            select certification_id from {SCHEMA}.certification
            where student_id = :aid and level = :level and status = 'rejected'
            order by rejected_at desc nulls last, submitted_at desc, certification_id desc
            limit 1 for update
        """), {'aid': body.accountId, 'level': level_name}).scalar_one_or_none()
        identifier = str(uuid4())
        submitted_ms = connection.execute(sa.text("""
            select (extract(epoch from clock_timestamp()) * 1000)::bigint
        """)).scalar_one()
        connection.execute(sa.text(f"""
            insert into {SCHEMA}.certification
                (certification_id, student_id, level, submitted_at, status)
            values (:id, :aid, :level, :submitted, 'submitted')
        """), {'id': identifier, 'aid': body.accountId, 'level': level_name, 'submitted': submitted_ms})
        connection.execute(sa.text(f"""
            insert into {SCHEMA}.certification_application_material
                (certification_id, student_id, course_id, submission_id)
            values (:id, :aid, :course, :submission)
        """), [{'id': identifier, 'aid': body.accountId, 'course': course,
                'submission': by_course[course]} for course in course_ids])
        if previous is not None:
            connection.execute(sa.text(f"""
                insert into {SCHEMA}.certification_resubmission
                    (certification_id, previous_certification_id, student_id, level)
                values (:id, :previous, :aid, :level)
            """), {'id': identifier, 'previous': previous, 'aid': body.accountId, 'level': level_name})
        connection.execute(sa.text("""
            insert into service_storage.certification_application_receipt
                (account_id, request_key, certification_id, level, route_id, release, evidence)
            values (:aid, :key, :id, :level, :route, :release, cast(:evidence as jsonb))
        """), {'aid': body.accountId, 'key': body.requestKey, 'id': identifier, 'level': body.level,
                'route': assignment.route_id, 'release': assignment.release,
                'evidence': _evidence_snapshot(evidence)})
        submitted = _from_epoch_ms(submitted_ms)
        if submitted is None:
            raise HTTPException(503, '暂时无法确认认定申请，请重新读取申请状态')
        return LevelReceipt(id=identifier, level=body.level, submittedAt=submitted)
