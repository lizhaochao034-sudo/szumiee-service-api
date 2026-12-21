"""现场确认请求只能携带本人看到的细则版本与逐项选择。"""

from decimal import Decimal
from datetime import datetime, time, timezone
from unittest import TestCase

from pydantic import ValidationError

from app.api.onsite import ConfirmedScore, ConfirmedPresentation, PresentationEvaluation, ScoreConfirmation
from scripts.export_openapi import export_schema
from app.api.report_time import local_report_period, report_period
from app.api.learning_models import ReportSchedule
from app.api.history import HomeworkDetailBatch, HomeworkHistoryItem
from app.api.review import ReviewItem


class ConfirmationTests(TestCase):
    """内部评分输入不能指定评审、替学员写课程完成或覆盖服务器统计值。"""

    def setUp(self):
        self.sample = dict(reviewerId='ta', rubricVersion='v1', result='pass',
                           dimensions=[dict(key='logic', score='8.2500')])

    def test_http_contract_and_exact_decimal_text(self):
        """浏览器只能发送原始十进制文本，禁止预先转成浮点数。"""
        self.assertIn('/api/v1/ta/homework-submissions/{id}/score', export_schema())
        for value in [8.25, 1, True, '1e1', '8.', ' 8 ', '-1', 'NaN']:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                ScoreConfirmation.model_validate({**self.sample, 'dimensions': [dict(key='logic', score=value)]})

    def test_receipt_uses_plain_decimal_text(self):
        """小数位很多或满分带正指数时，回执与页面统一使用不含指数的文本。"""
        receipt = ConfirmedScore(submissionId='sample', status='passed', total=Decimal('1E-29'),
                                 maxTotal=Decimal('1E+2'), notified=True).model_dump(mode='json')
        self.assertEqual(receipt['total'], '0.00000000000000000000000000001')
        self.assertEqual(receipt['maxTotal'], '100')

    def test_preserve_input_and_trim_comment(self):
        """原始小数不经二进制转换，空白记录不当作已填写。"""
        body = ScoreConfirmation(**self.sample, comment='  ')
        self.assertEqual(body.dimensions[0].score, '8.2500')
        self.assertIsNone(body.comment)
        self.assertEqual(ScoreConfirmation(**self.sample, comment=' 建议 ').comment, '建议')

    def test_reject_invalid_or_unowned_fields(self):
        """缺版本、无大项、错误结论、超长记录和代填字段必须在写入前拒绝。"""
        for change in [dict(rubricVersion=' '), dict(dimensions=[]), dict(result='pending'), dict(comment='评' * 1001),
                       dict(total=42), dict(reviewer='other'), dict(courseCompleted=True), dict(maxTotal=55)]:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                ScoreConfirmation.model_validate({**self.sample, **change})

    def test_rejection_requires_a_reason_even_for_a_full_score(self):
        """D005 不通过时，省略、空值或全空白都不能确认。"""
        rejected = {**self.sample, 'result': 'reject'}
        for values in [{}, dict(comment=None), dict(comment=''), dict(comment='\n　\t')]:
            with self.subTest(values=values), self.assertRaises(ValidationError):
                ScoreConfirmation(**rejected, **values)
        self.assertEqual(ScoreConfirmation(**rejected, comment='  补演示  ').comment, '补演示')


class PresentationEvaluationTests(TestCase):
    """无评分细则时只收汇报评价和通过结论，不允许代填评审或夹带分数。"""

    def test_pass_comment_is_optional_and_trimmed(self):
        self.assertIsNone(PresentationEvaluation(reviewerId='ta', result='pass').comment)
        self.assertEqual(PresentationEvaluation(reviewerId='ta', result='pass', comment='  重点清楚  ').comment,
                         '重点清楚')
        receipt = ConfirmedPresentation(submissionId='sample', status='passed', notified=True)
        self.assertEqual(receipt.model_dump(), {'submissionId': 'sample', 'status': 'passed', 'notified': True})

    def test_reject_needs_comment_and_unknown_fields_are_forbidden(self):
        for body in [dict(reviewerId='ta', result='reject'), dict(reviewerId='ta', result='reject', comment='  '),
                     dict(reviewerId='ta', result='pending'), dict(reviewerId='ta', result='pass', score='100'),
                     dict(reviewerId='ta', result='pass', comment='评' * 1001)]:
            with self.subTest(body=body), self.assertRaises(ValidationError):
                PresentationEvaluation(**body)
        self.assertEqual(PresentationEvaluation(reviewerId='ta', result='reject', comment=' 缺演示 ').comment, '缺演示')

    def test_evaluation_route_is_in_exported_contract(self):
        self.assertIn('/api/v1/ta/homework-submissions/{id}/evaluation', export_schema())


class ReportTimeContractTests(TestCase):
    """所有公开汇报日期模型保留日期和可选时段，旧记录不补造时段。"""

    def test_both_persisted_periods_and_legacy_unknown(self):
        self.assertEqual(report_period(time(8)), '上午')
        self.assertEqual(report_period(time(14)), '下午')
        self.assertIsNone(report_period(time(0)))
        self.assertIsNone(report_period(None))
        self.assertIn('Asia/Shanghai', local_report_period('plan.scheduled_at'))
        self.assertIn("time '00:00'", local_report_period('plan.scheduled_at'))

    def test_public_date_projections_share_legacy_compatibility(self):
        self.assertIsNone(ReportSchedule(date='2026-12-22', batchName='历史批次', assistantName=None, period=None).period)
        self.assertEqual(ReportSchedule(date='2026-12-22', batchName='上午批次', assistantName=None, period='上午').period, '上午')
        self.assertEqual(HomeworkDetailBatch(batchName='历史批次', date='2026-12-22', assistantName=None, period='下午').period, '下午')
        self.assertEqual(HomeworkHistoryItem(id='sample', courseId='c', courseName='C 语言', assignmentId='a',
            assignmentName='作业', status='scheduled', round=1, submittedAt=datetime(2026, 12, 20, tzinfo=timezone.utc),
            scheduledDate='2026-12-22', scheduledPeriod='上午', score=None).scheduledPeriod, '上午')
        self.assertEqual(ReviewItem(submissionId='sample', studentId='student', studentName='学员', courseId='c',
            courseName='C 语言', assignmentName='作业', submittedAt=datetime(2026, 12, 20, tzinfo=timezone.utc),
            status='scheduled', batchName='上午批次', date='2026-12-22', period='上午').period, '上午')
