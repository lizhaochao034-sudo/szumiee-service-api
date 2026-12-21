"""验证应用保存批次目录的读写契约、输入校验和账号模式装配。"""

import unittest
from unittest.mock import MagicMock
from uuid import UUID

from pydantic import ValidationError

from app.api.account_report_batches import AccountReportBatchStore
from app.api.report_batch_catalog import CreateReportBatch, SavedReportBatch
from app.main import app


class AccountReportBatchStoreTests(unittest.TestCase):
    """用脱敏模拟结果核对目录只写应用表且不提交外部事务。"""

    def setUp(self):
        self.connection = MagicMock()
        self.store = AccountReportBatchStore()
        self.sample = {
            'id': 'batch-1', 'name': '春季第一批', 'createdAt': '2026-12-21T07:30:00Z',
        }

    def test_list_reads_catalog_newest_first(self):
        self.connection.execute.return_value.mappings.return_value.all.return_value = [self.sample]

        rows = self.store.all(self.connection)

        self.assertEqual(rows, [self.sample])
        sql = str(self.connection.execute.call_args.args[0])
        self.assertIn('from service_storage.report_batch_catalog', sql)
        self.assertIn('order by created_at desc, batch_id', sql)

    def test_lookup_by_name_or_id_binds_value(self):
        self.connection.execute.return_value.mappings.return_value.first.return_value = self.sample

        self.assertEqual(self.store.find_by_name(self.connection, '春季第一批'), self.sample)
        sql, params = self.connection.execute.call_args.args
        self.assertIn('where name = :name', str(sql))
        self.assertEqual(params, {'name': '春季第一批'})

        self.assertEqual(self.store.find_by_id(self.connection, 'batch-1'), self.sample)
        sql, params = self.connection.execute.call_args.args
        self.assertIn('where batch_id = :id', str(sql))
        self.assertEqual(params, {'id': 'batch-1'})

    def test_create_generates_uuid_and_returns_database_row(self):
        self.connection.execute.return_value.mappings.return_value.one.return_value = self.sample

        row = self.store.create(self.connection, '春季第一批', 'manager-1')

        self.assertEqual(row, self.sample)
        sql, params = self.connection.execute.call_args.args
        self.assertIn('insert into service_storage.report_batch_catalog', str(sql))
        self.assertEqual(UUID(params['id']).hex, params['id'].replace('-', ''))
        self.assertEqual((params['name'], params['manager']), ('春季第一批', 'manager-1'))
        self.connection.commit.assert_not_called()

    def test_delete_targets_one_saved_batch(self):
        self.connection.execute.return_value.rowcount = 1

        removed = self.store.delete(self.connection, 'batch-1')

        self.assertEqual(removed, 1)
        sql, params = self.connection.execute.call_args.args
        self.assertIn('delete from service_storage.report_batch_catalog where batch_id = :id', str(sql))
        self.assertEqual(params, {'id': 'batch-1'})
        self.connection.commit.assert_not_called()

    def test_validates_trimmed_name_and_manager_body(self):
        body = CreateReportBatch(managerId=' manager-1 ', name='  春季第一批  ')
        self.assertEqual((body.managerId, body.name), ('manager-1', '春季第一批'))
        for change in (dict(name='   '), dict(name='批' * 41), dict(managerId=' '), dict(extra='x')):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                CreateReportBatch(**{'managerId': 'manager-1', 'name': '春季第一批', **change})
        SavedReportBatch.model_validate(self.sample)

    def test_account_mode_wires_catalog_store(self):
        self.assertIsInstance(app.state.report_batch_store, AccountReportBatchStore)


if __name__ == '__main__':
    unittest.main()
