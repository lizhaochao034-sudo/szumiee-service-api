"""使用合成回执核对提醒的可见范围、事务、防重和跨日边界。"""

import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers

from app.api.reminders import ReminderReceipt, ReminderRequest, send_reminder


class ReminderTests(unittest.TestCase):
    def setUp(self):
        self.store = MagicMock()
        self.user = SimpleNamespace(id='tutor', menu_scopes=['ta', 'department_head'])
        state = SimpleNamespace(settings=SimpleNamespace(auth_origins='https://example.test'), reminder_store=self.store)
        self.request = SimpleNamespace(app=SimpleNamespace(state=state), query_params={},
                                       headers=Headers({'origin': 'https://example.test'}))
        self.body = ReminderRequest(tutorId='tutor', requestKey=uuid4(), courseId='course', content='  合成提醒  ')
        self.engine = MagicMock()
        self.transaction = self.engine.begin.return_value
        self.connection = self.transaction.__enter__.return_value
        settings = patch('app.api.reminders.auth_settings', return_value=(None, self.engine, None, None))
        settings.start()
        self.addCleanup(settings.stop)

    def send(self):
        return send_reminder('student', self.request, self.body, self.user)

    def rejected(self, status):
        with self.assertRaises(HTTPException) as error:
            self.send()
        self.assertEqual(error.exception.status_code, status)

    def test_validate_only_declared_fields_and_nonblank_text(self):
        for change in ({'content': '　 '}, {'content': '示例\x00'}, {'courseId': ' '}, {'requestKey': 'bad'},
                       {'studentId': 'another'}, {'tutorId': ''}):
            with self.assertRaises(ValidationError):
                ReminderRequest.model_validate({**self.body.model_dump(), **change})

    def test_transaction_checks_and_delivery(self):
        receipt = self.send()
        self.store.lock_recipient.assert_called_once_with(self.connection, 'tutor', 'student', 'course')
        self.store.reserve.assert_called_once_with(self.connection, receipt)
        self.store.deliver.assert_called_once_with(self.connection, receipt, '合成提醒')
        self.assertEqual((receipt.requestKey, receipt.studentId), (self.body.requestKey, 'student'))
        self.transaction.__exit__.assert_called_once_with(None, None, None)

    def test_no_origin_duty_account_query_or_store_no_transaction(self):
        self.request.headers = Headers()
        self.rejected(403)
        self.request.headers = Headers({'origin': 'https://example.test'})
        self.user.menu_scopes = ['department_head']
        self.rejected(403)
        self.user.menu_scopes = ['ta']
        self.user.id = 'other'
        self.rejected(409)
        self.user.id = 'tutor'
        self.request.query_params = {'courseId': 'other'}
        self.rejected(422)
        self.request.query_params = {}
        self.request.app.state.reminder_store = None
        self.rejected(503)
        self.engine.begin.assert_not_called()

    def test_no_replay_after_unassignment(self):
        self.store.lock_recipient.return_value = False
        self.rejected(404)
        self.store.reserve.assert_not_called()
        self.store.previous.assert_not_called()

    def test_replay_checks_full_scope_and_original_text(self):
        saved = self.send()
        self.store.reserve.return_value = False
        self.store.previous.return_value = (saved, '合成提醒')
        self.assertEqual(self.send(), saved)
        for key in ('tutorId', 'studentId', 'courseId', 'requestKey'):
            self.store.previous.return_value = (saved.model_copy(update={key: 'different'}), '合成提醒')
            self.rejected(409)
        self.store.previous.return_value = (saved, '另一文案')
        self.rejected(409)
        self.store.previous.return_value = None
        self.rejected(409)
        self.store.deliver.assert_called_once()

    def test_shanghai_day_changes_at_local_midnight(self):
        receipt = ReminderReceipt(tutorId='tutor', studentId='student', courseId=None, requestKey=uuid4(),
                                  messageId='sample', sentAtMs=57_599_999)
        self.assertEqual(receipt.sent_day, date(1970, 1, 1))
        receipt.sentAtMs += 1
        self.assertEqual(receipt.sent_day, date(1970, 1, 2))

    def test_failed_delivery_exits_transaction_before_reporting_unavailable(self):
        self.store.deliver.side_effect = SQLAlchemyError('sample')
        self.rejected(503)
        self.assertIs(self.transaction.__exit__.call_args.args[0], SQLAlchemyError)
