"""验证批次发布输入、经办人和未接入正式通知时的行为。"""

from types import SimpleNamespace
from datetime import time
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.api import report_actions as actions
from app.api import publish


class ReportActionTests(TestCase):
    sample = dict(managerId='head', assignmentId='work', submissionIds=['second', 'first'],
                  batchName='  春季汇报 ', date='2026-12-20', idempotencyKey='publish-one')

    def test_request_comparison(self):
        """相同名单的顺序及批次名首尾空格不改变发布内容。"""
        original = actions.PublishRequest(**self.sample)
        retry = actions.PublishRequest(**{**self.sample, 'submissionIds': ['first', 'second'], 'batchName': '春季汇报'})
        self.assertEqual(original, retry)

    def test_invalid_release(self):
        """不存在的日期、空名单、重复编号和外加审批字段均不能办理。"""
        for change in (dict(date='2026-02-30'), dict(date=1234), dict(date='2026-12-20T00:00:00Z'),
                       dict(submissionIds=['first', ' first']), dict(submissionIds=[]), dict(batchName='  '),
                       dict(batchName='字' * 41), dict(idempotencyKey='  '), dict(status='scheduled')):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                actions.PublishRequest(**{**self.sample, **change})

    def test_report_period_is_explicit_and_legacy_midnight_is_unspecified(self):
        self.assertIsNone(actions.PublishRequest(**self.sample).period)
        self.assertEqual(actions.PublishRequest(**self.sample, period='上午').period, '上午')
        self.assertEqual(actions.PublishRequest(**self.sample, period='下午').period, '下午')
        for value in ['', '晚上', True, 1]:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                actions.PublishRequest(**{**self.sample, 'period': value})
        self.assertIsNone(actions._report_period(time(0, 0)))
        self.assertEqual(actions._report_period(time(8, 0)), '上午')
        self.assertEqual(actions._report_period(time(14, 0)), '下午')

    def test_explicit_unassigned_state(self):
        """首次指派必须明确旧评审为空，不能用缺字段覆盖已有指派。"""
        with self.assertRaises(ValidationError):
            actions.AssignRequest(managerId='head', assistantId='other')
        body = actions.AssignRequest(managerId='head', assistantId='other', expectedAssistantId=None)
        self.assertIsNone(body.expectedAssistantId)

    def test_reschedule_input(self):
        """改期仅允许日历日期，必须带回原页面看到的日期和人数。"""
        sample = dict(managerId='head', expectedStudentCount=3, expectedDate='2026-12-23', date='2026-12-25')
        self.assertEqual(actions.RescheduleRequest(**sample).model_dump(mode='json', exclude_none=True), sample)
        self.assertEqual(actions.RescheduleRequest(**sample, period='下午').period, '下午')
        for change in (dict(expectedDate=None), dict(date='2026-02-30'), dict(expectedDate='1766448000'),
                       dict(date='2026-12-25T00:00:00Z'), dict(expectedStudentCount=0),
                       dict(expectedStudentCount=True), dict(assistantId='other')):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                actions.RescheduleRequest(**{**sample, **change})

    def test_reschedule_requires_matching_period_for_confirmed_slots(self):
        """未知时段允许首次补选；已确认的时段不能随日期被清零或悄悄更换。"""
        first = SimpleNamespace(period=None, day_time=time(0), day='2026-12-23')
        self.assertEqual(actions._reschedule_period(first, None), None)
        self.assertEqual(actions._reschedule_period(first, '下午'), '下午')
        first.period = '上午'
        first.day_time = time(8)
        self.assertEqual(actions._reschedule_period(first, None), '上午')
        self.assertEqual(actions._reschedule_period(first, '上午'), '上午')
        with self.assertRaises(HTTPException) as raised:
            actions._reschedule_period(first, '下午')
        self.assertEqual(raised.exception.status_code, 409)

    def test_closed_batch_cannot_reschedule(self):
        """批次出现已办记录时，不允许再改整批日期。"""
        row = SimpleNamespace(batch='仿真组', day='2026-12-23', assignment_id='work', reviewer=None, status='passed')
        with patch.object(actions, '_lock'), patch('sqlalchemy.engine.Connection') as connection:
            connection.execute.return_value.mappings.return_value.all.return_value = [row]
            with self.assertRaises(HTTPException) as raised:
                actions._batch_rows(connection, 'simulated')
            self.assertEqual(raised.exception.status_code, 409)

    def test_unavailable_notice_and_wrong_identity(self):
        """缺通知适配器或页面已换号时不触达写入事务。"""
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
        body = actions.PublishRequest(**self.sample)
        for account, status in [('head', 503), ('other', 403)]:
            user = SimpleNamespace(id=account, menu_scopes=['department_head'])
            with patch.object(actions, 'check_origin'), patch.object(actions, 'auth_settings') as settings:
                with self.assertRaises(HTTPException) as raised:
                    actions.publish_batch(body, request, user)
                self.assertEqual(raised.exception.status_code, status)
                settings.assert_not_called()

    def test_manager_read_rechecks_current_mgmt_role(self):
        """部长读取端同时识别正式 mgmt 标签和显式历史标签。"""
        request = SimpleNamespace()
        user = SimpleNamespace(id='head', menu_scopes=['department_head'])
        connection = MagicMock()
        connection.execute.return_value.mappings.return_value.first.return_value = {'items': []}
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection

        with patch('app.api.publish.auth_settings', return_value=(None, engine, None, None)):
            result = publish._read(request, user, 'select 1 as items')

        self.assertEqual(result, {'items': []})
        statement = str(connection.execute.call_args.args[0])
        self.assertIn(publish.role_match_sql('manager.roles', 'department_head'), statement)
