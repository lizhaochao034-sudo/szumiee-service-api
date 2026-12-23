"""验证真实作业状态与旧样本状态只归一办理阶段，不混淆草稿和未知值。"""

from unittest import TestCase

from app.api.history import _status
from app.api.homework_status import (
    display_homework_status, homework_result, homework_status_values, homework_transition,
    is_real_homework_status, normalize_homework_status,
)


class HomeworkStatusTests(TestCase):
    """覆盖真实五态、旧隔离枚举和中文展示值。"""

    def test_normalizes_real_and_legacy_stages(self):
        expected = {
            'submitted': 'review', 'review': 'review', '待审核': 'review',
            'minister_approved': 'approved', 'approved': 'approved', '材料已通过': 'approved',
            'processing': 'scheduled', 'scheduled': 'scheduled', '已排期': 'scheduled',
            'passed': 'passed', '通过': 'passed', 'rejected': 'rejected', '不通过': 'rejected',
        }
        for value, stage in expected.items():
            with self.subTest(value=value):
                self.assertEqual(normalize_homework_status(value), stage)
        for value in (None, '', '  ', 'draft', '草稿', '测试', 'unknown'):
            with self.subTest(value=value):
                self.assertIsNone(normalize_homework_status(value))

    def test_transitions_stay_inside_the_current_status_family(self):
        self.assertEqual(homework_transition('submitted', 'approved'), 'minister_approved')
        self.assertEqual(homework_transition('minister_approved', 'scheduled'), 'processing')
        self.assertEqual(homework_transition('processing', 'passed'), 'passed')
        self.assertEqual(homework_transition('processing', 'rejected'), 'rejected')
        self.assertEqual(homework_transition('review', 'approved'), 'approved')
        # rejected 同时存在于两套枚举，重提按真实五态恢复为 submitted。
        self.assertEqual(homework_transition('rejected', 'review'), 'submitted')

    def test_progress_display_maps_real_statuses_but_keeps_legacy_labels(self):
        """旧样本原本返回的审核中/已排期不被改写，真实五态转为界面契约值。"""
        self.assertEqual(display_homework_status('submitted'), 'review')
        self.assertEqual(display_homework_status('minister_approved'), 'approved')
        self.assertEqual(display_homework_status('processing'), 'scheduled')
        self.assertEqual(display_homework_status('passed'), 'passed')
        self.assertEqual(display_homework_status('rejected'), 'rejected')
        for legacy in ('review', '审核中', '材料已通过', 'scheduled', '已排期', '未提交', '测试', None):
            self.assertEqual(display_homework_status(legacy), legacy)

    def test_db_query_values_and_written_results_cover_both_families(self):
        self.assertIn('submitted', homework_status_values('review'))
        self.assertIn('minister_approved', homework_status_values('approved'))
        self.assertIn('processing', homework_status_values('scheduled'))
        self.assertIn('review', homework_status_values('review'))
        self.assertNotIn('draft', homework_status_values('review'))
        self.assertTrue(is_real_homework_status('submitted'))
        self.assertFalse(is_real_homework_status('review'))
        self.assertEqual(homework_result('submitted', True), '通过')
        self.assertEqual(homework_result('processing', False), '不通过')
        self.assertEqual(homework_result('review', True), 'pass')
        self.assertEqual(homework_result('scheduled', False), 'reject')

    def test_history_reads_real_statuses_and_results(self):
        def row(status, **extra):
            return {'status': status, 'report_result': None, 'published': False, **extra}

        self.assertEqual(_status(row('submitted')), 'review')
        self.assertEqual(_status(row('minister_approved')), 'approved')
        self.assertEqual(_status(row('processing', published=True)), 'scheduled')
        self.assertEqual(_status(row('processing')), 'unknown')
        self.assertEqual(_status(row('passed', report_result='通过')), 'passed')
        self.assertEqual(_status(row('rejected', report_result='不通过')), 'rejected')
        self.assertEqual(_status(row('测试')), 'unknown')
