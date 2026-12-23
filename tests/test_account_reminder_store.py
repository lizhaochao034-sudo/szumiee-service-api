"""验证正式助教提醒适配器的范围、防重、回读与消息写入映射。"""

import unittest
from decimal import Decimal
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import HTTPException

from app.api.account_reminder_store import AccountReminderStore
from app.api.reminders import ReminderReceipt


class AccountReminderStoreTests(unittest.TestCase):
    """以数据库调用参数核对业务账号提醒存储契约。"""

    def setUp(self):
        self.connection = MagicMock()
        self.connection.dialect.identifier_preparer.quote_schema.return_value = '"zg"'
        self.store = AccountReminderStore()
        self.receipt = ReminderReceipt(
            tutorId='tutor-1', studentId='student-1', courseId='course-1',
            requestKey=uuid4(), messageId='message-1', sentAtMs=1_797_652_800_123,
        )

    def test_lock_recipient_rechecks_active_tutor_assignment_and_enrollment(self):
        self.connection.scalar.return_value = True

        result = self.store.lock_recipient(
            self.connection, 'tutor-1', 'student-1', 'course-1',
        )

        self.assertTrue(result)
        query, params = self.connection.scalar.call_args.args
        self.assertIn('current_tutors', str(query))
        self.assertIn('enrollment', str(query))
        self.assertIn("active_duty.kind::text)) = 'ta'", str(query))
        self.assertEqual(params, {
            'tutor_id': 'tutor-1', 'student_id': 'student-1', 'course_id': 'course-1',
        })

    def test_reserve_uses_sender_key_and_shared_student_day_constraints(self):
        self.connection.execute.return_value.scalar_one_or_none.return_value = 'message-1'

        result = self.store.reserve(self.connection, self.receipt)

        self.assertTrue(result)
        query, params = self.connection.execute.call_args.args
        self.assertIn("'ta'", str(query))
        self.assertIn('on conflict do nothing', str(query))
        self.assertEqual(params['sender_id'], 'tutor-1')
        self.assertEqual(params['request_key'], self.receipt.requestKey)
        self.assertEqual(params['student_id'], 'student-1')
        self.assertEqual(params['sent_day'], self.receipt.sent_day)

    def test_previous_replays_original_receipt_and_body(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'sender_id': 'tutor-1', 'sender_role': 'ta', 'request_key': self.receipt.requestKey,
            'student_id': 'student-1', 'course_id': 'course-1', 'message_id': 'message-1',
            'sent_at_ms': self.receipt.sentAtMs, 'content': '已安排本周学习提醒',
        }

        receipt, content = self.store.previous(self.connection, 'tutor-1', self.receipt.requestKey)

        self.assertEqual(receipt, self.receipt)
        self.assertEqual(content, '已安排本周学习提醒')

    def test_previous_rejects_key_reserved_by_another_role(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'sender_id': 'tutor-1', 'sender_role': 'department_head',
            'request_key': self.receipt.requestKey, 'student_id': 'student-1',
            'course_id': None, 'message_id': 'message-1', 'sent_at_ms': self.receipt.sentAtMs,
            'content': '另一职责的提醒',
        }

        with self.assertRaises(HTTPException) as error:
            self.store.previous(self.connection, 'tutor-1', self.receipt.requestKey)

        self.assertEqual(error.exception.status_code, 409)

    def test_deliver_writes_numeric_seconds_and_single_unread_copy(self):
        self.store.deliver(self.connection, self.receipt, '请查看本周学习进度。')

        message_sql, message_params = self.connection.execute.call_args_list[0].args
        receipt_sql, receipt_params = self.connection.execute.call_args_list[1].args
        self.assertIn('sender_id, sent_at', str(message_sql))
        self.assertEqual(message_params['sender_id'], 'tutor-1')
        self.assertEqual(message_params['title'], '学习进度提醒')
        self.assertEqual(message_params['content'], '请查看本周学习进度。')
        self.assertIsInstance(message_params['sent_at'], Decimal)
        self.assertEqual(message_params['sent_at'], Decimal('1797652800.123'))
        self.assertIn('is_read, is_deleted', str(receipt_sql))
        self.assertEqual(receipt_params, {'student_id': 'student-1', 'message_id': 'message-1'})

    def test_account_mode_wires_formal_reminder_store(self):
        from app.main import app

        self.assertIsInstance(app.state.reminder_store, AccountReminderStore)


if __name__ == '__main__':
    unittest.main()
