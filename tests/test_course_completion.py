"""验证课程完成派生迁移只由必做任务与适用的汇报事实决定。"""

import importlib.util
from pathlib import Path
from unittest import TestCase


MIGRATION = Path(__file__).resolve().parents[1] / 'migrations' / 'versions' / '0012_course_completion.py'
spec = importlib.util.spec_from_file_location('migration_0012_course_completion', MIGRATION)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class CourseCompletionMigrationTests(TestCase):
    def setUp(self):
        self.learning = module._learning_function('zg')
        self.trigger = module._completion_trigger_function('zg')

    def test_migration_replaces_derivation_and_refreshes_both_fact_tables(self):
        """升级重建唯一派生函数、回填现有账号，并监听汇报与作业配置变化。"""
        self.assertEqual(module.down_revision, '0011_report_batch_catalog')
        self.assertIn('CREATE OR REPLACE FUNCTION zg.account_learning_record', self.learning)
        for table in ('assignment', 'presentation_result'):
            self.assertIn(f'AFTER INSERT OR UPDATE OR DELETE ON zg.{table}', self.trigger)
        self.assertIn('UPDATE zg.account SET "职务"="职务"', module.upgrade_sql('zg')[-1])

    def test_required_tasks_and_report_are_both_required_only_when_assignment_exists(self):
        """选做不拦；有作业必须现场通过；无作业不能因找不到汇报而失败。"""
        self.assertIn("t.requirement='required'", self.learning)
        self.assertIn('f.required_total > 0', self.learning)
        self.assertIn('f.reports_passed', self.learning)
        self.assertIn('EXISTS (SELECT 1 FROM zg.assignment a WHERE a.course_id=e.course_id)', self.learning)
        self.assertIn("pr.result IN ('pass','通过')", self.learning)
        self.assertIn('s.assignment_id=a.assignment_id', self.learning)
        self.assertNotIn('s.all_done', self.learning)

    def test_explicit_completion_and_evidence_time_are_preserved(self):
        """显式完成（如免修）不被任务或汇报缺失覆盖，派生完成取较晚达标时间。"""
        self.assertIn('f.explicit_completed IS TRUE', self.learning)
        self.assertIn('GREATEST(e.required_done_at,e.report_passed_at)', self.learning)
        self.assertIn("WHEN e.explicit_completed IS TRUE THEN e.finished_at", self.learning)

    def test_downgrade_removes_new_observers_and_restores_previous_derivation(self):
        """回退仅移除新增派生，不伤及业务源记录。"""
        statements = module.downgrade_sql('zg')
        self.assertTrue(any('DROP FUNCTION IF EXISTS zg.refresh_course_completion_from_evidence()' in s for s in statements))
        self.assertTrue(any('IF NOT EXISTS' not in s and 'DROP TRIGGER IF EXISTS' in s for s in statements))
        self.assertTrue(any('CREATE OR REPLACE FUNCTION zg.account_learning_record' in s for s in statements))
        self.assertFalse(any('DELETE FROM' in s for s in statements))
