"""验证正式账号模式的业务站内通知写入和路由装配。"""

import unittest
from decimal import Decimal
from unittest.mock import MagicMock

from app.api.account_notice import AccountNoticeWriter
from app.api.account_reminder_store import AccountReminderStore
from app.main import app


class AccountNoticeWriterTests(unittest.TestCase):
    """以数据库调用参数核对消息、收件和秒级时间的映射。"""

    def test_writes_original_message_and_single_unread_copy_in_caller_connection(self):
        connection = MagicMock()
        writer = AccountNoticeWriter()

        message_id = writer(
            connection, 'reviewer-1', 'student-1', '材料已通过，待排期', '课程说明',
        )

        self.assertTrue(message_id)
        self.assertTrue(message_id.startswith('msg_'))
        self.assertEqual(len(message_id), 36)
        self.assertEqual(connection.execute.call_count, 2)
        message_sql, message_params = connection.execute.call_args_list[0].args
        receipt_sql, receipt_params = connection.execute.call_args_list[1].args
        self.assertIn('insert into zg.message', str(message_sql))
        self.assertEqual(message_params['message_id'], message_id)
        self.assertEqual(message_params['sender_id'], 'reviewer-1')
        self.assertEqual(message_params['title'], '材料已通过，待排期')
        self.assertEqual(message_params['content'], '课程说明')
        self.assertIsInstance(message_params['sent_at'], Decimal)
        self.assertIn('insert into zg.received_message', str(receipt_sql))
        self.assertEqual(receipt_params, {'recipient_id': 'student-1', 'message_id': message_id})
        connection.commit.assert_not_called()

    def test_account_mode_wires_the_three_business_notifications(self):
        writer = app.state.review_notice

        self.assertIsInstance(writer, AccountNoticeWriter)
        self.assertIs(app.state.score_notice, writer)
        self.assertIs(app.state.report_notice, writer)
        self.assertIsInstance(app.state.reminder_store, AccountReminderStore)


if __name__ == '__main__':
    unittest.main()
