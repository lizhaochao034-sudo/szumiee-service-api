"""核对本人消息的查询边界、旧账号保护及未接入时的行为。"""

from types import SimpleNamespace
import unittest

from fastapi import HTTPException
from starlette.datastructures import QueryParams

from app.api.messages import InboxOwner, mark_all, read_count, read_messages, remove_message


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
