"""持久化部长新建的汇报批次名称，不代替真实已发布安排。"""

from uuid import uuid4

import sqlalchemy as sa


class AccountReportBatchStore:
    """在调用方事务内维护应用批次目录。"""

    columns = 'batch_id as id, name, created_at as "createdAt"'

    def all(self, connection) -> list[dict]:
        """按最新创建顺序读取全部已保存批次。"""
        rows = connection.execute(sa.text(f"""
            select {self.columns}
            from service_storage.report_batch_catalog
            order by created_at desc, batch_id
        """)).mappings().all()
        return [dict(row) for row in rows]

    def find_by_name(self, connection, name: str) -> dict | None:
        """按全局唯一名称读取已保存批次。"""
        row = connection.execute(sa.text(f"""
            select {self.columns}
            from service_storage.report_batch_catalog
            where name = :name
        """), {'name': name}).mappings().first()
        return None if row is None else dict(row)

    def find_by_id(self, connection, batch_id: str) -> dict | None:
        """按批次编号读取已保存名称。"""
        row = connection.execute(sa.text(f"""
            select {self.columns}
            from service_storage.report_batch_catalog
            where batch_id = :id
        """), {'id': batch_id}).mappings().first()
        return None if row is None else dict(row)

    def create(self, connection, name: str, manager_id: str) -> dict:
        """保存新批次并返回真实数据库记录。"""
        row = connection.execute(sa.text(f"""
            insert into service_storage.report_batch_catalog (batch_id, name, created_by)
            values (:id, :name, :manager)
            returning {self.columns}
        """), {'id': str(uuid4()), 'name': name, 'manager': manager_id}).mappings().one()
        return dict(row)

    def delete(self, connection, batch_id: str) -> int:
        """删除尚未用于发布的目录记录，返回受影响行数。"""
        result = connection.execute(sa.text("""
            delete from service_storage.report_batch_catalog where batch_id = :id
        """), {'id': batch_id})
        return result.rowcount
