"""验证真实账号集合触发器清空会话后，成功写入仍保持本人登录。"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4
import unittest

import sqlalchemy as sa

from app.api.session_continuity import (
    restore_session_after_write,
    should_restore_after_write,
)
from app.core import accounts
from app.core.security import COOKIE_NAME, create_token


class SessionContinuityTests(unittest.TestCase):
    """只验证真实账号模式下的会话恢复边界与未变化请求的放行。"""

    def setUp(self):
        self.engine = MagicMock()
        self.connection = self.engine.begin.return_value.__enter__.return_value
        self.table = accounts._business_table()
        self.secret = 'test-secret-for-session-continuity-0123456789'
        self.account_id = 'student-without-duty'
        self.session_id = uuid4()
        self.token = create_token(self.account_id, self.session_id, self.secret)

    def request(self, token):
        return SimpleNamespace(cookies={COOKIE_NAME: token} if token is not None else {})

    def test_only_successful_business_writes_are_checked(self):
        for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            self.assertTrue(should_restore_after_write(method, '/api/v1/me/todos/x/completion', 200))
        for method in ('GET', 'HEAD', 'OPTIONS'):
            self.assertFalse(should_restore_after_write(method, '/api/v1/me/todos', 200))
        for status in (204, 302):
            self.assertTrue(should_restore_after_write('POST', '/api/v1/me/todos', status))
        for status in (400, 401, 409, 422, 500, 503):
            self.assertFalse(should_restore_after_write('POST', '/api/v1/me/todos', status))
        self.assertFalse(should_restore_after_write('POST', '/api/auth/login', 200))
        self.assertFalse(should_restore_after_write('POST', '/api/auth/logout', 204))

    def test_successful_write_restores_the_same_verified_session(self):
        request = self.request(self.token)
        auth = patch('app.api.session_continuity.auth_settings',
                     return_value=(None, self.engine, self.table, self.secret))
        restore = patch.object(accounts, 'restore_cleared_session', return_value=True)
        with auth, restore as restore_call:
            restored = restore_session_after_write(request)

        self.assertTrue(restored)
        restore_call.assert_called_once_with(
            self.connection, self.table, self.account_id, self.session_id,
        )

    def test_missing_or_invalid_token_never_queries_database(self):
        with patch('app.api.session_continuity.auth_settings') as auth:
            self.assertFalse(restore_session_after_write(self.request(None)))
            auth.assert_not_called()
        with patch('app.api.session_continuity.auth_settings',
                   return_value=(None, self.engine, self.table, self.secret)):
            self.assertFalse(restore_session_after_write(self.request('invalid-token')))
        self.engine.begin.assert_not_called()

    def test_non_business_auth_mode_does_not_touch_sessions(self):
        with patch('app.api.session_continuity.AUTH_MODE', 'table'):
            with patch('app.api.session_continuity.auth_settings') as auth:
                self.assertFalse(restore_session_after_write(self.request(self.token)))
                auth.assert_not_called()

    def test_database_failure_does_not_turn_a_successful_write_into_500(self):
        with patch('app.api.session_continuity.auth_settings',
                   return_value=(None, self.engine, self.table, self.secret)), \
                patch.object(accounts, 'restore_cleared_session', side_effect=sa.exc.SQLAlchemyError('sample')):
            self.assertFalse(restore_session_after_write(self.request(self.token)))

    def test_only_cleared_zero_duty_business_account_session_can_be_restored(self):
        self.connection.dialect.identifier_preparer.quote_schema.return_value = '"zg"'
        self.connection.dialect.identifier_preparer.quote.return_value = '"职务"'
        self.connection.execute.return_value.scalar_one_or_none.return_value = self.account_id

        restored = accounts.restore_cleared_session(
            self.connection, self.table, self.account_id, self.session_id,
        )

        self.assertTrue(restored)
        query, params = self.connection.execute.call_args.args
        sql = str(query)
        self.assertIn('SET session_id = :session_id', sql)
        self.assertIn('session_id IS NULL', sql)
        self.assertIn('cardinality(("职务").active) = 0', sql)
        self.assertIn('RETURNING account_id', sql)
        self.assertEqual(params, {'account_id': self.account_id, 'session_id': self.session_id})

    def test_non_business_table_or_missing_row_is_not_restored(self):
        other = sa.Table('account', sa.MetaData(), sa.Column('account_id', sa.Text()), schema='other')
        with patch.object(accounts, 'restore_cleared_session', wraps=accounts.restore_cleared_session):
            self.assertFalse(accounts.restore_cleared_session(MagicMock(), other, 'a', self.session_id))
        self.connection.execute.return_value.scalar_one_or_none.return_value = None
        self.assertFalse(accounts.restore_cleared_session(
            self.connection, self.table, self.account_id, self.session_id,
        ))


if __name__ == '__main__':
    unittest.main()
