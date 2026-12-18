"""核对本人消息的查询边界、旧账号保护及未接入时的行为。"""

from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from fastapi import HTTPException
from starlette.datastructures import QueryParams

from app.api.messages import (
    AccountInboxStore,
    InboxOwner,
    _inbox_item,
    mark_all,
    read_count,
    read_messages,
    remove_message,
)


class MessageTests(unittest.TestCase):
    user = SimpleNamespace(id='sample')

    def request(self, method='GET', query=''):
        settings = SimpleNamespace(auth_origins='http://localhost')
        return SimpleNamespace(method=method, query_params=QueryParams(query),
                               headers=QueryParams('origin=http://localhost'),
                               app=SimpleNamespace(state=SimpleNamespace(settings=settings)))

    def test_incomplete_or_empty_window_is_not_all(self):
        for start, end in [(None, 1), (0, None), (1, 1), (1, 0)]:
            with self.subTest(start=start, end=end), self.assertRaises(HTTPException) as error:
                read_messages(self.request(), start, end, None, None, self.user)
            self.assertEqual(error.exception.status_code, 422)

    def test_page_requires_size(self):
        with self.assertRaises(HTTPException) as error:
            read_messages(self.request(), None, None, 1, None, self.user)
        self.assertEqual(error.exception.status_code, 422)

    def test_count_rejects_filters_and_other_accounts(self):
        for query in ['accountId=peer', 'startMs=0&endMs=1', 'pageSize=1']:
            with self.assertRaises(HTTPException) as error:
                read_count(self.request(query=query), self.user)
            self.assertEqual(error.exception.status_code, 422)

    def test_unconfigured_is_not_zero(self):
        with self.assertRaises(HTTPException) as error:
            read_count(self.request(), self.user)
        self.assertEqual(error.exception.status_code, 503)

    def test_previous_account_cannot_edit_shared_receipt(self):
        with self.assertRaises(HTTPException) as error:
            mark_all(self.request('POST'), InboxOwner(accountId='peer'), self.user)
        self.assertEqual(error.exception.status_code, 409)
        with self.assertRaises(HTTPException) as error:
            remove_message('shared', self.request('DELETE'), 'peer', self.user)
        self.assertEqual(error.exception.status_code, 409)

    def test_mark_all_does_not_accept_a_filter(self):
        with self.assertRaises(ValueError):
            InboxOwner(accountId='sample', page=1)
        with self.assertRaises(HTTPException) as error:
            mark_all(self.request('POST', 'startMs=0'), InboxOwner(accountId='sample'), self.user)
        self.assertEqual(error.exception.status_code, 422)

    def test_database_inbox_counts_are_scoped_to_account(self):
        """读取全局收件计数时只统计当前账号的未删除副本。"""
        connection = Mock()
        connection.execute.return_value.mappings.return_value.one.return_value = {'count': 2, 'total': 5}

        result = AccountInboxStore().counts(connection, 'mine')

        self.assertEqual((result.accountId, result.count, result.total), ('mine', 2, 5))
        query, params = connection.execute.call_args.args
        self.assertIn('received.account_id = :aid', str(query))
        self.assertEqual(params, {'aid': 'mine'})

    def test_database_inbox_converts_seconds_and_keeps_message_content(self):
        """数据库秒级小数换算为毫秒，摘要使用原消息正文。"""
        row = {'id': 'message-a', 'title': '通知', 'content': '  详细正文  ',
               'sent_at': Decimal('1790000000.25'), 'is_read': False}

        result = _inbox_item(row)

        self.assertEqual((result.sentAtMs, result.summary, result.unread),
                         (1790000000250, '详细正文', True))

    def test_database_inbox_list_filters_and_pages_private_receipts(self):
        """列表按本人收件记录及左闭右开时间筛选，并绑定分页参数。"""
        connection = Mock()
        connection.execute.return_value.mappings.return_value.all.return_value = []

        self.assertEqual(AccountInboxStore().list_items(connection, 'mine', 1000, 2000, 10, 20), [])

        query, params = connection.execute.call_args.args
        self.assertIn('received.account_id = :aid', str(query))
        self.assertIn('received.is_deleted is false', str(query))
        self.assertIn('message.sent_at * 1000 >= :start_ms', str(query))
        self.assertEqual(params, {'aid': 'mine', 'start_ms': 1000, 'end_ms': 2000,
                                  'limit': 10, 'offset': 20})

    def test_database_inbox_detail_and_writes_never_cross_accounts(self):
        """详情、已读与删除都由登录账号限定，不修改消息原文。"""
        connection = Mock()
        connection.execute.side_effect = [
            Mock(mappings=Mock(return_value=Mock(first=Mock(return_value={
                'id': 'message-a', 'title': '通知', 'content': '正文',
                'sent_at': Decimal('1790000000'), 'is_read': True,
            })))),
            Mock(rowcount=1),
            Mock(rowcount=1),
            Mock(rowcount=1),
        ]

        detail = AccountInboxStore().detail(connection, 'mine', 'message-a')
        self.assertEqual((detail.accountId, detail.content, detail.item.id), ('mine', '正文', 'message-a'))
        AccountInboxStore().mark_read(connection, 'mine', 'message-a')
        AccountInboxStore().mark_read(connection, 'mine', None)
        AccountInboxStore().remove(connection, 'mine', 'message-a')

        for query, params in [call.args for call in connection.execute.call_args_list]:
            self.assertEqual(params['aid'], 'mine')
        self.assertIn('received.message_id = :mid', str(connection.execute.call_args_list[0].args[0]))
        single_read_query, single_read_params = connection.execute.call_args_list[1].args
        self.assertIn('message_id = :mid', str(single_read_query))
        self.assertEqual(single_read_params, {'aid': 'mine', 'mid': 'message-a'})
        all_read_query, all_read_params = connection.execute.call_args_list[2].args
        self.assertNotIn(':mid', str(all_read_query))
        self.assertEqual(all_read_params, {'aid': 'mine'})
        self.assertIn('set is_deleted = true', str(connection.execute.call_args_list[-1].args[0]))

    def test_database_inbox_missing_private_copy_is_not_found(self):
        """他人、已删除与不存在的消息统一返回 404。"""
        connection = Mock()
        connection.execute.return_value.mappings.return_value.first.return_value = None

        with self.assertRaises(HTTPException) as error:
            AccountInboxStore().detail(connection, 'mine', 'private-message')

        self.assertEqual(error.exception.status_code, 404)
