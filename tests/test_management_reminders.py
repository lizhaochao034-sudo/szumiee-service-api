"""验证部长单人站内提醒的名单范围、身份、幂等与失败回滚。"""

import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers, QueryParams

from app.api.management_reminders import (
    ManagementReminderReceipt,
    ManagementReminderRequest,
    send_management_reminder,
)


class ManagementReminderTests(unittest.TestCase):
    def setUp(self):
        self.user = SimpleNamespace(id='manager', menu_scopes=['department_head'])
        self.student_store = MagicMock()
        self.student_store.attention.return_value = [
            {'studentId': 'stalled', 'studentName': '甲', 'status': '停滞',
             'updatedAt': '2026-12-16T10:00:00+08:00', 'studyStatus': '待核对', 'studyingCourses': []},
            {'studentId': 'slow', 'studentName': '乙', 'status': '偏慢', 'updatedAt': None,
             'studyStatus': '待核对', 'studyingCourses': []},
            {'studentId': 'normal', 'studentName': '丙', 'status': '正常', 'updatedAt': None,
             'studyStatus': '无在学课程', 'studyingCourses': []},
        ]
        self.store = MagicMock()
        self.store.reserve.return_value = True
        state = SimpleNamespace(
            settings=SimpleNamespace(auth_origins='https://example.test'),
            management_student_store=self.student_store,
            management_reminder_store=self.store,
        )
        self.request = SimpleNamespace(
            app=SimpleNamespace(state=state),
            query_params=QueryParams(),
            headers=Headers({'origin': 'https://example.test'}),
        )
        self.body = ManagementReminderRequest(
            managerId='manager', requestKey=uuid4(), content='  合成提醒  '
        )
        self.engine = MagicMock()
        self.transaction = self.engine.begin.return_value
        self.connection = self.transaction.__enter__.return_value
        settings = patch('app.api.management_reminders.auth_settings',
                         return_value=(None, self.engine, None, None))
        settings.start()
        self.addCleanup(settings.stop)

    def send(self, student='stalled'):
        return send_management_reminder(student, self.request, self.body, self.user)

    def rejected(self, status, student='stalled'):
        with self.assertRaises(HTTPException) as error:
            self.send(student)
        self.assertEqual(error.exception.status_code, status)

    def test_body_accepts_only_clean_nonblank_text(self):
        for change in ({'content': '　 '}, {'content': '合成\x00提醒'}, {'requestKey': 'bad'},
                       {'studentId': 'another'}, {'managerId': ''}):
            with self.assertRaises(ValidationError):
                ManagementReminderRequest.model_validate({**self.body.model_dump(), **change})
        self.assertEqual(self.body.content, '合成提醒')

    def test_visible_single_recipient_is_rechecked_and_delivered_in_one_transaction(self):
        receipt = self.send()

        self.connection.exec_driver_sql.assert_called_once_with(
            'set transaction isolation level repeatable read'
        )
        self.student_store.attention.assert_called_once_with(self.connection, 'manager')
        self.store.lock_recipient.assert_called_once_with(self.connection, 'manager', 'stalled')
        self.store.reserve.assert_called_once_with(self.connection, receipt)
        self.store.deliver.assert_called_once_with(self.connection, receipt, '合成提醒')
        self.assertEqual((receipt.managerId, receipt.studentId, receipt.requestKey),
                         ('manager', 'stalled', self.body.requestKey))
        self.transaction.__exit__.assert_called_once_with(None, None, None)

    def test_only_first_six_current_risk_rows_can_be_targeted(self):
        self.student_store.attention.return_value = [
            {'studentId': f'student-{index}', 'studentName': f'学员{index}', 'status': '偏慢',
             'updatedAt': None, 'studyStatus': '无在学课程', 'studyingCourses': []}
            for index in range(7)
        ]
        self.rejected(404, 'student-6')
        self.store.lock_recipient.assert_not_called()

        self.student_store.attention.return_value[0]['status'] = '正常'
        self.rejected(404, 'student-0')
        self.store.lock_recipient.assert_not_called()

    def test_rejects_role_identity_origin_query_and_missing_adapters(self):
        self.user.menu_scopes = ['ta']
        self.rejected(403)
        self.user.menu_scopes = ['department_head']
        self.body = self.body.model_copy(update={'managerId': 'another-manager'})
        self.rejected(409)
        self.body = self.body.model_copy(update={'managerId': 'manager'})
        self.request.headers = Headers()
        self.rejected(403)
        self.request.headers = Headers({'origin': 'https://example.test'})
        self.request.query_params = QueryParams('page=1')
        self.rejected(422)
        self.request.query_params = QueryParams()
        self.request.app.state.management_reminder_store = None
        self.rejected(503)
        self.engine.begin.assert_not_called()

    def test_rejects_duplicate_source_and_revoked_recipient(self):
        self.student_store.attention.return_value.append(self.student_store.attention.return_value[0])
        self.rejected(503)
        self.store.lock_recipient.assert_not_called()

        self.student_store.attention.return_value.pop()
        self.store.lock_recipient.return_value = False
        self.rejected(404)
        self.store.reserve.assert_not_called()

    def test_replay_requires_same_sender_key_student_and_text(self):
        saved = self.send()
        self.store.reserve.return_value = False
        self.store.previous.return_value = (saved, '合成提醒')
        self.assertEqual(self.send(), saved)

        self.body = self.body.model_copy(update={'content': '另一条提醒'})
        self.rejected(409)
        self.store.previous.return_value = None
        self.body = self.body.model_copy(update={'requestKey': uuid4(), 'content': '合成提醒'})
        self.rejected(409)
        self.assertEqual(self.store.deliver.call_count, 1)

    def test_same_day_boundary_uses_shanghai_calendar(self):
        receipt = ManagementReminderReceipt(managerId='manager', studentId='student', requestKey=uuid4(),
                                            messageId='sample', sentAtMs=57_599_999)
        self.assertEqual(receipt.sent_day, date(1970, 1, 1))
        receipt.sentAtMs += 1
        self.assertEqual(receipt.sent_day, date(1970, 1, 2))

    def test_database_failure_rolls_back_before_unavailable_response(self):
        self.store.deliver.side_effect = SQLAlchemyError('synthetic failure')
        self.rejected(503)
        self.assertIs(self.transaction.__exit__.call_args.args[0], SQLAlchemyError)


if __name__ == '__main__':
    unittest.main()
