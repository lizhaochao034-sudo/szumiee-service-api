"""保存部长发布汇报批次的首次成功回执，供相同请求重试回放。"""

import json
from types import SimpleNamespace

import sqlalchemy as sa


class AccountReportReceiptStore:
    """在调用方事务内读取和保存请求内容及首次成功回执。"""

    def find(self, connection, manager: str, key: str):
        """按部长和请求键读取已保存的回执，不存在时返回空值。"""
        row = connection.execute(sa.text("""
            select payload, receipt
            from service_storage.report_batch_receipt
            where manager_id = :manager and request_key = :key
        """), {'manager': manager, 'key': key}).mappings().first()
        return None if row is None else SimpleNamespace(payload=row['payload'], receipt=row['receipt'])

    def save(self, connection, manager: str, key: str, payload: dict, receipt: dict) -> None:
        """保存首次成功请求；同一业务事务回滚时一起撤销。"""
        connection.execute(sa.text("""
            insert into service_storage.report_batch_receipt (
                manager_id, request_key, payload, receipt
            ) values (
                :manager, :key, cast(:payload as jsonb), cast(:receipt as jsonb)
            )
        """), {
            'manager': manager,
            'key': key,
            'payload': json.dumps(payload, ensure_ascii=False),
            'receipt': json.dumps(receipt, ensure_ascii=False),
        })
