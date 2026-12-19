"""从业务账号的已发布学习路线快照读取当前等级要求。"""

from datetime import datetime

import sqlalchemy as sa

from app.api.certification import (
    LevelGuide,
    PublishedLevel,
    RouteAssignment,
    RouteSnapshot,
)
from app.api.learning import LEVEL_ALIASES
from app.core.accounts import BUSINESS_SCHEMA


class AccountRouteSnapshot:
    """按登录账号的当前路线读取已发布快照，不推测未发布的版本。"""

    def __call__(self, connection, account_id: str) -> RouteSnapshot:
        """读取本人路线、发布标识及各阶段的有序课程清单。

        Args:
            connection: 已开启只读快照的数据库连接。
            account_id: 来自登录会话的本人账号标识。

        Returns:
            与发布快照同版本的 RouteSnapshot；缺路线、缺发布或格式不完整时
            返回空快照，让上层保留待核对而不是猜要求。
        """
        row = connection.execute(sa.text(f"""
            select a.route_id, r.published_updated_at, r.snapshot
            from {BUSINESS_SCHEMA}.account a
            join {BUSINESS_SCHEMA}.learning_route_release r using (route_id)
            where a.account_id = :account_id
        """), {'account_id': account_id}).mappings().one_or_none()
        if row is None or not row['route_id']:
            return RouteSnapshot((), (), {})
        snapshot = row['snapshot']
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get('stages'), list):
            return RouteSnapshot((), (), {})
        published_at = row['published_updated_at']
        release = published_at.isoformat() if isinstance(published_at, datetime) else str(published_at or '')
        if not release:
            return RouteSnapshot((), (), {})
        route_id = str(row['route_id'])
        assignments = (RouteAssignment(account_id, route_id, release),)
        published = []
        names: dict[str, str] = {}
        for stage in snapshot['stages']:
            if not isinstance(stage, dict):
                continue
            level = LEVEL_ALIASES.get(str(stage.get('name', '')).strip())
            courses = stage.get('courses')
            if level is None or not isinstance(courses, list):
                continue
            course_ids: list[str] = []
            for course in courses:
                if not isinstance(course, dict):
                    continue
                course_id = course.get('course_id')
                if not isinstance(course_id, str) or not course_id.strip():
                    continue
                name = course.get('name')
                course_ids.append(course_id)
                if isinstance(name, str) and name.strip():
                    names[course_id] = name
            guide = LevelGuide.from_snapshot(stage.get('guide')) if 'guide' in stage else None
            if course_ids:
                published.append(PublishedLevel(route_id, release, level, tuple(course_ids), guide))
        return RouteSnapshot(assignments, tuple(published), names)
