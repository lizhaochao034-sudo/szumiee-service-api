"""验证正式账号模式下发布回执的读取、JSON 保存和入口装配。"""

import json
import unittest
from unittest.mock import MagicMock

from app.api.account_report_receipts import AccountReportReceiptStore
from app.main import app


class AccountReportReceiptStoreTests(unittest.TestCase):
    """以数据库调用参数核对回执存储契约。"""

    def setUp(self):
        self.connection = MagicMock()
        self.store = AccountReportReceiptStore()

    def test_missing_receipt_returns_none(self):
        self.connection.execute.return_value.mappings.return_value.first.return_value = None

        result = self.store.find(self.connection, 'manager-1', 'request-1')

        self.assertIsNone(result)
        sql, params = self.connection.execute.call_args.args
        self.assertIn('service_storage.report_batch_receipt', str(sql))
        self.assertEqual(params, {'manager': 'manager-1', 'key': 'request-1'})

    def test_find_exposes_first_payload_and_receipt(self):
        self.connection.execute.return_value.mappings.return_value.first.return_value = {
            'payload': {'date': '2026-12-20'}, 'receipt': {'notifiedCount': 2},
        }

        result = self.store.find(self.connection, 'manager-1', 'request-1')

        self.assertEqual(result.payload, {'date': '2026-12-20'})
        self.assertEqual(result.receipt, {'notifiedCount': 2})

    def test_save_serializes_both_json_values_in_same_transaction(self):
        payload = {'managerId': 'manager-1', 'submissionIds': ['a', 'b']}
        receipt = {'notifiedCount': 2}

        self.store.save(self.connection, 'manager-1', 'request-1', payload, receipt)

        sql, params = self.connection.execute.call_args.args
        self.assertIn('insert into service_storage.report_batch_receipt', str(sql))
        self.assertEqual(json.loads(params['payload']), payload)
        self.assertEqual(json.loads(params['receipt']), receipt)
        self.assertEqual((params['manager'], params['key']), ('manager-1', 'request-1'))
        self.connection.commit.assert_not_called()

    def test_account_mode_wires_report_receipts(self):
        self.assertIsInstance(app.state.report_receipts, AccountReportReceiptStore)


if __name__ == '__main__':
    unittest.main()
