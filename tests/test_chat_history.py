"""核对历史会话读取边界、隔离及期限，测试时钟可精确到微秒。"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import QueryParams

from app.api.chat_history import ChatCounts, ChatHeader, read_chat, read_chats


class ChatHistoryTests(unittest.TestCase):
    def setUp(self):
        self.user = SimpleNamespace(id='sample', menu_scopes=['department_head'])
        self.store = MagicMock()
        self.state = SimpleNamespace(chat_store=self.store)
        self.request = SimpleNamespace(app=SimpleNamespace(state=self.state), query_params=QueryParams())
        self.now = datetime(2026, 12, 12, tzinfo=timezone.utc)
        engine = MagicMock()
        self.connection = engine.begin.return_value.__enter__.return_value
        settings = patch('app.api.chat_history.auth_settings', return_value=(None, engine, None, None))
        settings.start()
        self.addCleanup(settings.stop)
        clock = patch('app.api.chat_history.datetime')
        clock.start().now.return_value = self.now
        self.addCleanup(clock.stop)

    def test_exact_boundary_and_owner(self):
        self.store.header.return_value = ChatHeader(title='样本', through=self.now)
        self.store.messages.return_value = []
        result = read_chat('one', self.request, self.user)
        self.assertEqual((result.accountId, result.remainingMs, result.messages), ('sample', 0, []))
        self.store.header.assert_called_once_with(self.connection, 'sample', 'one')
        self.store.messages.assert_called_once_with(self.connection, 'sample', 'one')
        self.connection.exec_driver_sql.assert_called_once_with(
            'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'
        )

    def test_no_message_read_for_expired_or_missing(self):
        past = self.now - timedelta(microseconds=1)
        for header, status in [(ChatHeader(title='样本', through=past), 410), (None, 404)]:
            self.store.header.return_value = header
            with self.assertRaises(HTTPException) as error:
                read_chat('one', self.request, self.user)
            self.assertEqual(error.exception.status_code, status)
        self.store.messages.assert_not_called()

    def test_unknown_deadline_is_not_a_valid_chat(self):
        for value in (None, self.now.replace(tzinfo=None)):
            self.store.header.side_effect = lambda *args: ChatHeader(title='样本', through=value)
            with self.assertRaises(HTTPException) as error:
                read_chat('one', self.request, self.user)
            self.assertEqual(error.exception.status_code, 503)
        self.store.messages.assert_not_called()

    def test_empty_page_uses_filtered_count(self):
        self.store.counts.return_value = ChatCounts(total=9, continuable=3, matched=1)
        result = read_chats(self.request, ' %_ ', 2, 1, self.user)
        self.store.counts.assert_called_once_with(self.connection, 'sample', '%_', self.now)
        self.assertEqual((result.total, result.continuable, result.matched, result.items), (9, 3, 1, []))
        self.store.summaries.assert_not_called()

    def test_reject_foreign_and_repeated_parameters(self):
        for query in ('accountId=other', 'q=one&q=two', 'page=1&page=2'):
            self.request.query_params = QueryParams(query)
            with self.assertRaises(HTTPException) as error:
                read_chats(self.request, user=self.user)
            self.assertEqual(error.exception.status_code, 422)
            with self.assertRaises(HTTPException) as error:
                read_chat('one', self.request, self.user)
            self.assertEqual(error.exception.status_code, 422)
        self.store.header.assert_not_called()
        self.store.counts.assert_not_called()

    def test_no_empty_result_on_unavailable_source(self):
        self.store.header.side_effect = SQLAlchemyError('sample')
        self.store.counts.side_effect = SQLAlchemyError('sample')
        for store in (self.store, None):
            self.state.chat_store = store
            for endpoint, args in [(read_chat, ('one', self.request)), (read_chats, (self.request,))]:
                with self.assertRaises(HTTPException) as error:
                    endpoint(*args, user=self.user)
                self.assertEqual((error.exception.status_code, error.exception.detail), (503, '历史会话暂不可用'))
