"""按当前助教任命与负责课程发送正式站内提醒。"""

from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException

from app.api.reminders import ReminderReceipt
from app.core.accounts import BUSINESS_SCHEMA
from app.core.roles import role_match_sql


class AccountReminderStore:
    """在调用方事务内复核助教范围并写入消息、收件副本和首回执。"""

    def lock_recipient(self, connection, tutor: str, student: str, course: str | None) -> bool:
        """只接受当前助教任命、日常同课负责关系及本人选课。"""
        schema = connection.dialect.identifier_preparer.quote_schema(BUSINESS_SCHEMA)
        tutor_role = role_match_sql('account.roles', 'ta')
        return bool(connection.scalar(sa.text(f"""
            select exists (
                select 1
                from {schema}.account account
                join {schema}.current_tutors assignment
                  on assignment.tutor_account_id = account.account_id
                join {schema}.enrollment enrolled
                  on enrolled.account_id = assignment.student_account_id
                 and enrolled.course_id = assignment.course_id
                where account.account_id = :tutor_id
                  and {tutor_role}
                  and assignment.student_account_id = :student_id
                  and (cast(:course_id as text) is null or assignment.course_id = :course_id)
            )
        """), {'tutor_id': tutor, 'student_id': student, 'course_id': course}))

    def reserve(self, connection, receipt: ReminderReceipt) -> bool:
        """以唯一约束原子占用发送者请求键和学员上海自然日额度。"""
        result = connection.execute(sa.text("""
            insert into service_storage.reminder_delivery (
                sender_id, sender_role, request_key, student_id, course_id,
                message_id, sent_at_ms, sent_day
            ) values (
                :sender_id, 'ta', :request_key, :student_id, :course_id,
                :message_id, :sent_at_ms, :sent_day
            )
            on conflict do nothing
            returning message_id
        """), {
            'sender_id': receipt.tutorId,
            'request_key': receipt.requestKey,
            'student_id': receipt.studentId,
            'course_id': receipt.courseId,
            'message_id': receipt.messageId,
            'sent_at_ms': receipt.sentAtMs,
            'sent_day': receipt.sent_day,
        })
        return result.scalar_one_or_none() is not None

    def previous(self, connection, tutor: str, key: UUID) -> tuple[ReminderReceipt, str] | None:
        """回读同键首回执和原消息正文，不依赖可删除的收件副本。"""
        schema = connection.dialect.identifier_preparer.quote_schema(BUSINESS_SCHEMA)
        row = connection.execute(sa.text(f"""
            select delivery.sender_id, delivery.sender_role, delivery.request_key,
                   delivery.student_id, delivery.course_id, delivery.message_id,
                   delivery.sent_at_ms, message.content
            from service_storage.reminder_delivery delivery
            join {schema}.message message on message.id = delivery.message_id
            where delivery.sender_id = :sender_id
              and delivery.request_key = :request_key
        """), {'sender_id': tutor, 'request_key': key}).mappings().one_or_none()
        if row is None:
            return None
        if row['sender_role'] != 'ta':
            raise HTTPException(409, '请求键已用于其他职责，请重新核对')
        receipt = ReminderReceipt(
            tutorId=row['sender_id'], studentId=row['student_id'], courseId=row['course_id'],
            requestKey=row['request_key'], messageId=row['message_id'], sentAtMs=row['sent_at_ms'],
        )
        return receipt, row['content']

    def deliver(self, connection, receipt: ReminderReceipt, content: str) -> None:
        """写正式消息和一条本人未读收件；失败由调用方事务整体回滚。"""
        connection.execute(sa.text(f"""
            insert into {BUSINESS_SCHEMA}.message (id, title, content, sender_id, sent_at)
            values (:message_id, :title, :content, :sender_id, :sent_at)
        """), {
            'message_id': receipt.messageId,
            'title': '学习进度提醒',
            'content': content,
            'sender_id': receipt.tutorId,
            'sent_at': Decimal(receipt.sentAtMs) / Decimal(1000),
        })
        connection.execute(sa.text(f"""
            insert into {BUSINESS_SCHEMA}.received_message (
                account_id, message_id, is_read, is_deleted
            ) values (:student_id, :message_id, false, false)
        """), {'student_id': receipt.studentId, 'message_id': receipt.messageId})
