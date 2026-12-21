"""在调用方事务内把业务结果写成站内消息和本人未读收件。"""

from decimal import Decimal
from time import time_ns
from uuid import uuid4

import sqlalchemy as sa

from app.core.accounts import BUSINESS_SCHEMA


class AccountNoticeWriter:
    """供材料审核、现场评分和汇报安排共用的事务内站内通知写入器。"""

    def __call__(self, connection, sender_id: str, recipient_id: str, title: str, content: str) -> str:
        """写入一条原始消息与一条未读收件副本，回滚由调用方事务控制。

        Args:
            connection: 已由业务路由核验并开启的事务连接。
            sender_id: 本次业务办理人的账号标识。
            recipient_id: 经业务范围或申请关系确认的收件账号。
            title: 面向收件人的消息标题。
            content: 不依赖外部通道即可读取的正文。

        Returns:
            新消息标识，供调用方关联回读或测试核对。
        """
        # 真实业务库的 message_id_check 要求站内消息主键以 msg_ 开头。
        message_id = f'msg_{uuid4().hex}'
        sent_at = Decimal(time_ns() // 1_000_000) / Decimal(1000)
        connection.execute(sa.text(f"""
            insert into {BUSINESS_SCHEMA}.message (id, title, content, sender_id, sent_at)
            values (:message_id, :title, :content, :sender_id, :sent_at)
        """), {
            'message_id': message_id,
            'title': title,
            'content': content,
            'sender_id': sender_id,
            'sent_at': sent_at,
        })
        connection.execute(sa.text(f"""
            insert into {BUSINESS_SCHEMA}.received_message (
                account_id, message_id, is_read, is_deleted
            ) values (:recipient_id, :message_id, false, false)
        """), {'recipient_id': recipient_id, 'message_id': message_id})
        return message_id
