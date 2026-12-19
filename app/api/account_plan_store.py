"""将本人规划及创建幂等键保存在应用专属 PostgreSQL 表中。"""

from uuid import uuid4

import sqlalchemy as sa
from fastapi import HTTPException

from app.api.plans import CreatePlan, EditPlan, PlanItem, PlanScope


class AccountPlanStore:
    """按当前会话账号读写规划，不访问早期的业务库 plan 表。"""

    def read(self, connection, account: str, scope: PlanScope | None) -> list[PlanItem]:
        """按本人和创建顺序读取未筛选或指定层级的规划。"""
        rows = connection.execute(sa.text("""
            select id, scope, content, target_date as date, version
            from service_storage.personal_plan
            where account_id = :account_id
              and (cast(:scope as text) is null or scope = :scope)
            order by position
        """), {'account_id': account, 'scope': scope}).mappings().all()
        return [PlanItem.model_validate(row) for row in rows]

    def create(self, connection, account: str, body: CreatePlan) -> PlanItem:
        """用本人请求键保证重试只返回首次创建且未变更的规划。"""
        identifier = str(uuid4())
        inserted = connection.execute(sa.text("""
            insert into service_storage.personal_plan_request
                (account_id, request_key, plan_id)
            values (:account_id, :request_key, :plan_id)
            on conflict (account_id, request_key) do nothing
            returning plan_id
        """), {
            'account_id': account,
            'request_key': body.requestKey,
            'plan_id': identifier,
        }).scalar_one_or_none()
        if inserted is None:
            previous_id = connection.execute(sa.text("""
                select plan_id from service_storage.personal_plan_request
                where account_id = :account_id and request_key = :request_key
            """), {'account_id': account, 'request_key': body.requestKey}).scalar_one()
            previous = connection.execute(sa.text("""
                select id, scope, content, target_date as date, version
                from service_storage.personal_plan
                where account_id = :account_id and id = :id
            """), {'account_id': account, 'id': previous_id}).mappings().one_or_none()
            if (previous is None or previous['version'] != 1
                    or previous['scope'] != body.scope
                    or previous['content'] != body.content
                    or previous['date'] != body.date):
                raise HTTPException(409, '规划请求已使用或条目已变化，请重新读取')
            return PlanItem.model_validate(previous)

        connection.execute(sa.text("""
            insert into service_storage.personal_plan
                (id, account_id, scope, content, target_date)
            values (:id, :account_id, :scope, :content, :target_date)
        """), {
            'id': identifier,
            'account_id': account,
            'scope': body.scope,
            'content': body.content,
            'target_date': body.date,
        })
        return PlanItem(
            id=identifier, scope=body.scope, content=body.content, date=body.date, version=1,
        )

    def change(self, connection, account: str, identifier: str, version: int,
               body: EditPlan | None) -> PlanItem | None:
        """用行锁和版本比较修改本人规划，删除时物理移除正文。"""
        current = connection.execute(sa.text("""
            select version
            from service_storage.personal_plan
            where account_id = :account_id and id = :id
            for update
        """), {'account_id': account, 'id': identifier}).mappings().one_or_none()
        if current is None:
            raise HTTPException(404, '规划不存在')
        if current['version'] != version:
            raise HTTPException(409, '规划已变化，请重新读取')

        if body is None:
            deleted = connection.execute(sa.text("""
                delete from service_storage.personal_plan
                where account_id = :account_id and id = :id and version = :version
                returning id
            """), {'account_id': account, 'id': identifier, 'version': version}).scalar_one_or_none()
            if deleted is None:
                raise HTTPException(409, '规划已变化，请重新读取')
            return None

        updated = connection.execute(sa.text("""
            update service_storage.personal_plan
            set content = :content,
                target_date = :target_date,
                version = version + 1,
                updated_at = clock_timestamp()
            where account_id = :account_id and id = :id and version = :version
            returning id, scope, content, target_date as date, version
        """), {
            'account_id': account,
            'id': identifier,
            'version': version,
            'content': body.content,
            'target_date': body.date,
        }).mappings().one_or_none()
        if updated is None:
            raise HTTPException(409, '规划已变化，请重新读取')
        return PlanItem.model_validate(updated)
