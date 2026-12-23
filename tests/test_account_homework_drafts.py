"""验证首次草稿仅写应用表、首次提交关联真实记录且重试不新增提交。"""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock

from app.api import account_homework_drafts as drafts
from app.api import homework


class Rows:
    """提供作业入口查询所需的最小映射和标量读取接口。"""

    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return self.rows

    def scalar(self):
        return self.rows[0]['exists'] if self.rows else None


class GateConnection:
    """记录入口查询，分别模拟真实五态约束和旧合成库。"""

    def __init__(self, real):
        self.real = real
        self.enrollment = ''

    def execute(self, statement, params):
        query = str(statement)
        if 'from pg_constraint' in query:
            return Rows([{'exists': self.real}])
        if 'select enrollment.submission_id' in query:
            self.enrollment = query
            return Rows([SimpleNamespace(submission_id=None)])
        if 'from zg.submission' in query:
            return Rows([])
        raise AssertionError(query)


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

    def test_real_schema_allows_service_draft_for_unpublished_assignment(self):
        """真实库已给本人课程配置草稿作业时，首次保存不依赖发布后的成员视图。"""
        connection = GateConnection(real=True)
        params = {'account': 'student', 'course': 'course', 'assignment': 'work'}
        self.assertEqual(homework._current(connection, params, False), (None, None))
        self.assertNotIn('member_homework', connection.enrollment)
        self.assertIn("work.status in ('published', '已发布', 'draft', '草稿')", connection.enrollment)

    def test_legacy_schema_still_requires_published_membership(self):
        """旧合成库沿用成员视图的已发布门槛，不扩大到草稿配置。"""
        connection = GateConnection(real=False)
        params = {'account': 'student', 'course': 'course', 'assignment': 'work'}
        self.assertEqual(homework._current(connection, params, False), (None, None))
        self.assertIn("publication in ('published', '已发布')", connection.enrollment)
        self.assertNotIn('draft', connection.enrollment)


if __name__ == '__main__':
    unittest.main()
