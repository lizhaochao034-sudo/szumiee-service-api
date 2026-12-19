"""验证真实账号库重提只更新原提交记录，并保存同记录幂等回执。"""

import json
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock

from app.api.account_round_store import AccountRoundStore
from app.api.materials import Assignment
from app.api.resubmission import RoundReceipt, Resubmission
from app.main import app


class AccountRoundStoreTests(unittest.TestCase):
    """以数据库调用参数核对原地更新契约，不创建新的作业版本。"""

    def setUp(self):
        self.connection = MagicMock()
        self.store = AccountRoundStore()
        self.owner = Assignment('student', 'course', 'work')
        self.materials = {
            'ppt_oss_key': 'ppt-key', 'ppt_original_name': 'report.pdf',
            'video_oss_key': 'video-key', 'video_original_name': 'demo.mp4',
            'repository_url': 'https://example.org/work',
        }
        self.body = Resubmission(
            courseId='course', assignmentId='work', draftScope='student', requestKey='again',
            pptKey='ppt-key', videoKey='video-key', repoUrl='https://example.org/work',
            expectedUpdatedAt='2026-12-19T10:23:00.123456Z',
        )

    def test_draft_reads_the_original_record(self):
        """首次打开以原送审时间为版本，不查询独立轮次草稿。"""
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'submission_id': 'original', 'saved_at': datetime.now(timezone.utc),
        }

        self.store.draft(self.connection, self.owner, 'original')

        sql, params = self.connection.execute.call_args.args
        self.assertIn('from zg.submission', str(sql))
        self.assertIn('coalesce(saved_at, submitted_at)', str(sql))
        self.assertEqual(params['previous'], 'original')

    def test_save_updates_materials_in_place_with_new_version(self):
        """保存只改原退回记录的材料和版本，不创建额外提交行。"""
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'saved_at': datetime.now(timezone.utc),
        }

        self.store.save(self.connection, self.owner, 'original', self.materials)

        sql, params = self.connection.execute.call_args.args
        self.assertIn('update zg.submission set', str(sql))
        self.assertIn("status = 'rejected'", str(sql))
        self.assertEqual(params['previous'], 'original')
        self.assertNotIn('insert into', str(sql).lower())

    def test_history_accepts_only_one_current_submission(self):
        """没有版本历史时只返回当前一条记录，旧的多条链保持未知。"""
        self.assertIsNone(self.store.history(self.connection, self.owner, {'a', 'b'}))
        self.connection.execute.return_value.scalar_one_or_none.return_value = None
        self.assertIsNone(self.store.history(self.connection, self.owner, {'a'}))

        self.connection.execute.return_value.scalar_one_or_none.return_value = 1
        self.assertEqual(self.store.history(self.connection, self.owner, {'a'}), ['a'])

    def test_find_returns_original_payload_and_receipt(self):
        """回执回放保留首次请求内容，供上层比较换作业或换材料。"""
        receipt = RoundReceipt(id='original', previousId='original', status='review',
                               submittedAt=datetime(2026, 12, 19, tzinfo=timezone.utc))
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'payload': self.body.model_dump(mode='json'), 'receipt': receipt.model_dump(mode='json'),
        }

        payload, found = self.store.find(self.connection, 'student', 'again')

        self.assertEqual(payload, self.body)
        self.assertEqual(found, receipt)
        sql, params = self.connection.execute.call_args.args
        self.assertIn('service_storage.homework_resubmission_receipt', str(sql))
        self.assertEqual(params, {'account': 'student', 'key': 'again'})

    def test_create_resets_same_record_and_clears_old_results(self):
        """正式重提复用原编号，状态恢复 submitted 并移除旧结论和评分。"""
        submitted = datetime(2026, 12, 19, tzinfo=timezone.utc)
        first = MagicMock()
        first.scalar_one_or_none.return_value = submitted
        self.connection.execute.side_effect = [first, MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock()]

        receipt = self.store.create(self.connection, self.owner, 'original', self.body, self.materials)

        self.assertEqual(receipt.id, 'original')
        self.assertEqual(receipt.previousId, 'original')
        self.assertEqual(receipt.submittedAt, submitted)
        sqls = [str(item.args[0]) for item in self.connection.execute.call_args_list]
        self.assertIn('update zg.submission set status = \'submitted\'', sqls[0])
        self.assertTrue(all('insert into zg.submission' not in sql.lower() for sql in sqls))
        for table in ('criterion_score', 'presentation_result', 'presentation_schedule', 'material_review'):
            self.assertTrue(any(sql.startswith(f'delete from zg.{table}') for sql in sqls), table)
        receipt_sql, params = self.connection.execute.call_args_list[-1].args
        self.assertIn('insert into service_storage.homework_resubmission_receipt', str(receipt_sql))
        self.assertEqual(json.loads(params['receipt'])['id'], 'original')
        self.connection.commit.assert_not_called()

    def test_account_mode_wires_same_record_store(self):
        """账号模式装配真实重提存储，不再因缺少适配隐藏已退回作业入口。"""
        self.assertIsInstance(app.state.round_store, AccountRoundStore)


if __name__ == '__main__':
    unittest.main()
