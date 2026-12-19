"""验证首次草稿仅写应用表、首次提交关联真实记录且重试不新增提交。"""

from unittest import TestCase
from unittest.mock import MagicMock

from app.api import account_homework_drafts as drafts


class AccountHomeworkDraftsTests(TestCase):
    """以 SQL 调用参数核对真实草稿适配的存储边界。"""

    def setUp(self):
        self.connection = MagicMock()
        self.params = {
            'id': 'draft-id', 'account': 'student', 'course': 'course', 'assignment': 'work',
            'repo': 'https://example.org/work', 'ppt': 'ppt-key', 'ppt_name': 'report.pdf',
            'video': None, 'video_name': None,
        }

    def test_detection_is_false_without_connection_or_on_legacy_schema(self):
        self.assertFalse(drafts.uses_service_drafts(None))
        self.connection.execute.return_value.scalar.return_value = False
        self.assertFalse(drafts.uses_service_drafts(self.connection))
        sql, params = self.connection.execute.call_args.args
        self.assertIn('pg_get_constraintdef', str(sql))
        self.assertIn('minister_approved', str(sql))
        self.assertEqual(params, {'table': 'zg.submission'})

    def test_read_only_reads_the_service_draft_row(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = None
        self.assertIsNone(drafts.read_draft(self.connection, 'student', 'course', 'work'))
        sql, params = self.connection.execute.call_args.args
        self.assertIn('service_storage.homework_draft', str(sql))
        self.assertEqual(params, {'account': 'student', 'course': 'course', 'assignment': 'work'})

        drafts.read_draft(self.connection, 'student', 'course', 'work', lock=True)
        sql, _ = self.connection.execute.call_args.args
        self.assertIn('for update', str(sql).lower())

    def test_first_save_inserts_only_in_service_storage(self):
        row = {'draft_id': 'draft-id', 'saved_at': 'saved'}
        self.connection.execute.return_value.mappings.return_value.one.return_value = row
        self.assertEqual(drafts.save_draft(self.connection, None, self.params), row)
        sql, params = self.connection.execute.call_args.args
        self.assertIn('insert into service_storage.homework_draft', str(sql))
        self.assertNotIn('insert into zg.submission', str(sql))
        self.assertEqual(params['id'], 'draft-id')

    def test_existing_save_updates_same_draft_and_retains_unselected_materials(self):
        row = {'draft_id': 'draft-id', 'saved_at': 'newer'}
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = row
        result = drafts.save_draft(self.connection, {'draft_id': 'draft-id'}, self.params)
        self.assertEqual(result, row)
        sql, params = self.connection.execute.call_args.args
        self.assertIn('update service_storage.homework_draft', str(sql))
        self.assertIn('coalesce(:ppt, ppt_oss_key)', str(sql))
        self.assertIn('submitted_submission_id is null', str(sql))
        self.assertEqual(params['draft_id'], 'draft-id')

    def test_mark_submitted_keeps_receipt_and_requires_one_change(self):
        self.connection.execute.return_value.rowcount = 1
        self.assertTrue(drafts.mark_submitted(self.connection, 'draft-id', 'submission-id'))
        sql, params = self.connection.execute.call_args.args
        self.assertIn('submitted_submission_id = :submission', str(sql))
        self.assertIn('submitted_submission_id is null', str(sql))
        self.assertEqual(params, {'draft': 'draft-id', 'submission': 'submission-id'})
        self.connection.execute.return_value.rowcount = 0
        self.assertFalse(drafts.mark_submitted(self.connection, 'draft-id', 'submission-id'))


if __name__ == '__main__':
    unittest.main()
