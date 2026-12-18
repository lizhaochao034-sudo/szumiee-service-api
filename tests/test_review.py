"""验证材料审核、经办身份、通知事务和当场评分复核的边界。"""

from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.api import review
from app.api.materials import Assignment


class ScoreTests(TestCase):
    """按模板复核维度、步长与合计，不按分数推断结论。"""

    def setUp(self):
        self.criteria = [dict(id='logic', maxScore=Decimal('8.5')), dict(id='demo', maxScore=Decimal('5'))]

    def test_step_is_per_dimension_and_never_rounds_scores(self):
        """D004：无步长时保留输入原值，有步长时按十进制精确核对。"""
        rows = [review.DimensionScore(key='logic', score='8.2500'), review.DimensionScore(key='demo', score='0.3')]
        self.assertEqual(review.score_totals(self.criteria, rows)[0], Decimal('8.55'))
        self.assertEqual(str(rows[0].score), '8.2500')
        self.criteria[1]['scoreStep'] = Decimal('0.1')
        self.criteria[0]['scoreStep'] = Decimal('0.5')
        for value in ['8.25', '8.00000000000000000000000000001']:
            rows[0] = review.DimensionScore(key='logic', score=value)
            with self.subTest(value=value):
                with self.assertRaises(HTTPException) as issue:
                    review.score_totals(self.criteria, rows)
                self.assertEqual(issue.exception.status_code, 422)
        for value in ['0', '8.5']:
            rows[0] = review.DimensionScore(key='logic', score=value)
            self.assertEqual(review.score_totals(self.criteria, rows)[0], Decimal(value) + Decimal('0.3'))

    def test_invalid_step_blocks_scoring_instead_of_disabling_the_rule(self):
        """无效配置不可当作后台未限制。"""
        for step in [Decimal('0'), Decimal('-1'), Decimal('NaN'), Decimal('Infinity'), '0.1']:
            with self.subTest(step=step):
                with self.assertRaises(HTTPException) as issue:
                    review._score_limits([dict(self.criteria[0], scoreStep=step)])
                self.assertEqual(issue.exception.status_code, 409)

    def test_totals_use_template_and_accept_zero_in_any_order(self):
        """按维度编号取满分，所有大项均填零也属于有效输入。"""
        for logic, demo, total in [('0', '0', '0'), ('8.5', '5', '13.5'), ('0.1', '0.2', '0.3'),
                                   ('1.00000000000000000000000000001', '0.1', '1.10000000000000000000000000001')]:
            with self.subTest(logic=logic, demo=demo):
                rows = [review.DimensionScore(key='demo', score=Decimal(demo)),
                        review.DimensionScore(key='logic', score=Decimal(logic))]
                self.assertEqual(review.score_totals(self.criteria, rows), (Decimal(total), Decimal('13.5')))

    def test_dimension_fields_exclude_invalid_numbers_and_client_maximum(self):
        """拒绝非分数、空键和客户端自报的评分依据。"""
        for change in [dict(key=' '), dict(score=None), dict(score=True), dict(score=''), dict(score='NaN'),
                       dict(score='Infinity'), dict(score=-1), dict(maxScore=20), dict(total=100)]:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                review.DimensionScore(**{**dict(key='logic', score=0), **change})

    def test_exact_dimension_set_and_individual_limits_required(self):
        """等长替换、重复、缺项和轻微超出单项上限均不得被合计掩盖。"""
        logic = review.DimensionScore(key='logic', score=0)
        demo = review.DimensionScore(key='demo', score=1)
        foreign = review.DimensionScore(key='foreign', score=2)
        over = review.DimensionScore(key='logic', score=Decimal('8.5000000000000000000001'))
        for rows in ([], [logic], [logic, logic], [logic, demo, demo], [logic, foreign], [over, demo]):
            with self.subTest(rows=rows), self.assertRaises(HTTPException) as issue:
                review.score_totals(self.criteria, rows)
            self.assertEqual(issue.exception.status_code, 422)

    def test_version_tracks_reviewer_application_and_same_key_template_changes(self):
        """分值仍合法也要拒绝沿用别人的版本、旧考核点或旧维度顺序。"""
        row = dict(self.criteria[0], pos=1, name='验证', items=['初版'])
        version = review._rubric_version('ta', 'first', 'work', [row])
        self.assertTrue(version)
        self.assertEqual(version, review._rubric_version('ta', 'first', 'work', [dict(row)]))
        self.assertIsNone(review._rubric_version('ta', 'first', 'work', []))
        for change in [dict(items=['新版']), dict(name='新名称'), dict(pos=2), dict(id='new'),
                       dict(maxScore=Decimal('8.50000000000000000001')), dict(scoreStep=Decimal('0.5'))]:
            with self.subTest(change=change):
                self.assertNotEqual(version, review._rubric_version('ta', 'first', 'work', [dict(row, **change)]))
        for scope in [('other', 'first', 'work'), ('ta', 'next', 'work'), ('ta', 'first', 'different')]:
            with self.subTest(scope=scope):
                self.assertNotEqual(version, review._rubric_version(*scope, [row]))

    def test_onsite_identity_changes_stop_before_reading_the_rubric(self):
        """按当前登录身份核对页面归属，换号和缺少助教职责都不能读取细则。"""
        for account, roles in [('other', ['ta']), ('ta', ['student'])]:
            user = SimpleNamespace(id=account, menu_scopes=roles)
            with self.subTest(account=account), patch.object(review, '_onsite_rubric') as lookup:
                with self.assertRaises(HTTPException) as issue:
                    review.read_detail('sample', Mock(), 'ta', user, status='scheduled')
                self.assertEqual(issue.exception.status_code, 403)
                lookup.assert_not_called()

    def test_missing_or_invalid_rubric_is_not_a_zero_point_rubric(self):
        """模板异常优先报配置冲突，不把无细则处理成零项全部达标。"""
        criterion = self.criteria[0]
        for template in ([], [criterion, criterion], [dict(criterion, id='')], [dict(criterion, maxScore=None)],
                         [dict(criterion, maxScore=Decimal('NaN'))], [dict(criterion, maxScore=Decimal('-1'))]):
            with self.subTest(template=template), self.assertRaises(HTTPException) as issue:
                review.score_totals(template, [])
            self.assertEqual(issue.exception.status_code, 409)


class ReviewTests(TestCase):
    def test_comment_required_only_on_rejection(self):
        """通过可无意见，驳回须给学员可读的修改原因。"""
        for blank in (None, '', ' \n\t　'):
            with self.subTest(blank=blank):
                passed = review.ReviewDecision(reviewerId='ta', result='pass', comment=blank)
                self.assertIsNone(passed.checked_comment())
                rejected = review.ReviewDecision(reviewerId='ta', result='reject', comment=blank)
                with self.assertRaises(HTTPException) as issue:
                    rejected.checked_comment()
                self.assertEqual(issue.exception.status_code, 422)
        reason = review.ReviewDecision(reviewerId='ta', result='reject', comment='  补充演示  ')
        self.assertEqual(reason.checked_comment(), '补充演示')

    def test_only_review_fields_accepted(self):
        """审核请求不能代传学员、状态、通知结果或过长的意见。"""
        body = dict(reviewerId='ta', result='pass', comment='评' * 500)
        self.assertEqual(review.ReviewDecision(**body).checked_comment(), body['comment'])
        for change in (dict(studentId='another'), dict(status='approved'), dict(notified=True),
                       dict(reviewerId=''), dict(result='approved'), dict(comment='评' * 501)):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                review.ReviewDecision(**{**body, **change})

    def test_old_reviewer_or_missing_role_rejected_before_query(self):
        """切号或撤职后不再获取原页面的申请。"""
        for account, roles in [('other', ['ta']), ('ta', ['department_head'])]:
            user = SimpleNamespace(id=account, menu_scopes=roles)
            with self.subTest(account=account), patch.object(review, 'auth_settings') as settings:
                with self.assertRaises(HTTPException) as issue:
                    review.read_detail('sample', Mock(), 'ta', user)
                self.assertEqual(issue.exception.status_code, 403)
                settings.assert_not_called()

    def test_missing_notice_adapter_prevents_write(self):
        """站内通知尚未接入时，拒绝在业务表单独写入审核结果。"""
        connection = Mock()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
        body = review.ReviewDecision(reviewerId='ta', result='reject', comment='请补充演示')
        owner = Assignment('student', 'course', 'work')
        with (patch.object(review, 'check_origin'), patch.object(review, '_lock_progress'),
              patch.object(review, '_transaction', return_value=nullcontext(connection)),
              patch.object(review, '_pending', return_value=({}, owner)), self.assertRaises(HTTPException) as issue):
            review.review_homework('sample', body, request, SimpleNamespace(id='ta'))
        self.assertEqual(issue.exception.status_code, 503)
        connection.execute.assert_not_called()
