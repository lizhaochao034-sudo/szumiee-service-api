"""验证正式规划适配器的本人范围、顺序和幂等冲突处理。"""

import unittest
from datetime import date
from unittest.mock import MagicMock
from uuid import UUID

from fastapi import HTTPException

from app.api.account_plan_store import AccountPlanStore
from app.api.plans import CreatePlan, EditPlan


class AccountPlanStoreTests(unittest.TestCase):
    """以脱敏数据库回包核对正式存储契约。"""

    def setUp(self):
        self.connection = MagicMock()
        self.store = AccountPlanStore()
        self.request_key = UUID('010c851b-b8b9-42f4-bbf2-1552c1fb029a')
        self.body = CreatePlan(
            accountId='student-1', scope='week', content='整理笔记',
            date='2026-12-16', requestKey=self.request_key,
        )

    def test_read_binds_account_scope_and_keeps_creation_order(self):
        self.connection.execute.return_value.mappings.return_value.all.return_value = [{
            'id': 'plan-1', 'scope': 'week', 'content': '整理笔记',
            'date': date(2026, 12, 16), 'version': 1,
        }]

        rows = self.store.read(self.connection, 'student-1', 'week')

        self.assertEqual(rows[0].id, 'plan-1')
        query, params = self.connection.execute.call_args.args
        self.assertIn('account_id = :account_id', str(query))
        self.assertIn('order by position', str(query))
        self.assertEqual(params, {'account_id': 'student-1', 'scope': 'week'})

    def test_create_writes_request_key_and_returns_first_item(self):
        self.connection.execute.return_value.scalar_one_or_none.return_value = 'plan-id'

        item = self.store.create(self.connection, 'student-1', self.body)

        request_query, request_params = self.connection.execute.call_args_list[0].args
        plan_query, plan_params = self.connection.execute.call_args_list[1].args
        self.assertEqual((item.id, item.version, item.content), (plan_params['id'], 1, '整理笔记'))
        self.assertIn('on conflict (account_id, request_key) do nothing', str(request_query))
        self.assertEqual(request_params['request_key'], self.request_key)
        self.assertIn('service_storage.personal_plan', str(plan_query))
        self.assertEqual(plan_params['account_id'], 'student-1')

    def test_create_replay_requires_an_unchanged_original_item(self):
        existing = {
            'id': 'plan-id', 'scope': 'week', 'content': '整理笔记',
            'date': date(2026, 12, 16), 'version': 1,
        }
        self.connection.execute.side_effect = [
            MagicMock(scalar_one_or_none=MagicMock(return_value=None)),
            MagicMock(scalar_one=MagicMock(return_value='plan-id')),
            MagicMock(mappings=MagicMock(return_value=MagicMock(one_or_none=MagicMock(return_value=existing)))),
        ]

        item = self.store.create(self.connection, 'student-1', self.body)

        self.assertEqual(item.id, 'plan-id')
        self.assertEqual(self.connection.execute.call_count, 3)

    def test_create_replay_after_edit_or_delete_is_conflict(self):
        edited = {
            'id': 'plan-id', 'scope': 'week', 'content': '整理笔记',
            'date': date(2026, 12, 16), 'version': 2,
        }
        self.connection.execute.side_effect = [
            MagicMock(scalar_one_or_none=MagicMock(return_value=None)),
            MagicMock(scalar_one=MagicMock(return_value='plan-id')),
            MagicMock(mappings=MagicMock(return_value=MagicMock(one_or_none=MagicMock(return_value=edited)))),
        ]

        with self.assertRaises(HTTPException) as error:
            self.store.create(self.connection, 'student-1', self.body)

        self.assertEqual(error.exception.status_code, 409)

    def test_change_checks_owner_and_version_before_update_or_delete(self):
        self.connection.execute.side_effect = [
            MagicMock(mappings=MagicMock(return_value=MagicMock(
                one_or_none=MagicMock(return_value={'version': 1}),
            ))),
            MagicMock(mappings=MagicMock(return_value=MagicMock(one_or_none=MagicMock(return_value={
                'id': 'plan-id', 'scope': 'week', 'content': '补充实验结果',
                'date': date(2026, 12, 19), 'version': 2,
            })))),
        ]
        edit = EditPlan(
            accountId='student-1', content='补充实验结果',
            date='2026-12-19', expectedVersion=1,
        )

        updated = self.store.change(self.connection, 'student-1', 'plan-id', 1, edit)

        self.assertEqual((updated.version, updated.content), (2, '补充实验结果'))
        select_query = self.connection.execute.call_args_list[0].args[0]
        update_query = self.connection.execute.call_args_list[1].args[0]
        self.assertIn('account_id = :account_id', str(select_query))
        self.assertIn('version = version + 1', str(update_query))

    def test_delete_removes_only_the_owned_plan_body(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'version': 3,
        }
        self.connection.execute.return_value.scalar_one_or_none.return_value = 'plan-id'

        result = self.store.change(self.connection, 'student-1', 'plan-id', 3, None)

        query, params = self.connection.execute.call_args_list[1].args
        self.assertIsNone(result)
        self.assertIn('delete from service_storage.personal_plan', str(query))
        self.assertEqual(params, {'account_id': 'student-1', 'id': 'plan-id', 'version': 3})

    def test_change_hides_another_accounts_plan(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = None

        with self.assertRaises(HTTPException) as error:
            self.store.change(self.connection, 'student-2', 'plan-id', 1, None)

        self.assertEqual(error.exception.status_code, 404)
        query, params = self.connection.execute.call_args.args
        self.assertIn('account_id = :account_id', str(query))
        self.assertEqual(params, {'account_id': 'student-2', 'id': 'plan-id'})

    def test_change_rejects_a_stale_version(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'version': 2,
        }

        with self.assertRaises(HTTPException) as error:
            self.store.change(self.connection, 'student-1', 'plan-id', 1, None)

        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.connection.execute.call_count, 1)

    def test_delete_removes_only_the_owned_plan_body(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'version': 3,
        }
        self.connection.execute.return_value.scalar_one_or_none.return_value = 'plan-id'

        result = self.store.change(self.connection, 'student-1', 'plan-id', 3, None)

        query, params = self.connection.execute.call_args_list[1].args
        self.assertIsNone(result)
        self.assertIn('delete from service_storage.personal_plan', str(query))
        self.assertEqual(params, {'account_id': 'student-1', 'id': 'plan-id', 'version': 3})

    def test_change_hides_another_accounts_plan(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = None

        with self.assertRaises(HTTPException) as error:
            self.store.change(self.connection, 'student-2', 'plan-id', 1, None)

        self.assertEqual(error.exception.status_code, 404)
        query, params = self.connection.execute.call_args.args
        self.assertIn('account_id = :account_id', str(query))
        self.assertEqual(params, {'account_id': 'student-2', 'id': 'plan-id'})

    def test_change_rejects_a_stale_version(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'version': 2,
        }

        with self.assertRaises(HTTPException) as error:
            self.store.change(self.connection, 'student-1', 'plan-id', 1, None)

        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.connection.execute.call_count, 1)


if __name__ == '__main__':
    unittest.main()
