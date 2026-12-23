"""重新提交只接受本人明确选择的三项材料，不接受客户端指定办理结果。"""

from unittest import TestCase
from unittest.mock import Mock

from fastapi import HTTPException
from pydantic import ValidationError

from app.api.resubmission import Resubmission, resubmit
from scripts.export_openapi import export_schema


class ResubmissionTests(TestCase):
    """验证字段、换号和未接入存储时的保护。"""

    def setUp(self):
        self.values = dict(courseId='course', assignmentId='work', draftScope='student', requestKey='again',
                           pptKey='report', repoUrl=' https://example.org/new ', videoKey='video',
                           expectedUpdatedAt='2026-12-15T10:23:00.123456Z')

    def test_round_contract(self):
        """本人重提提供独立的读、存、提交操作和学习页入口。"""
        schema = export_schema()
        for name in ('readResubmission', 'saveResubmission', 'resubmitHomework', 'resubmitFrom', 'previousId'):
            self.assertTrue(name in schema, name)
        for version in ('2026-12-15T10:23:00', 12345):
            with self.assertRaises(ValidationError):
                Resubmission(**{**self.values, 'expectedUpdatedAt': version})

    def test_requires_all_materials_and_request_identity(self):
        """缺件、空值或未传请求标识不能按上一次记录静默补全。"""
        self.assertEqual(Resubmission(**self.values).repoUrl, 'https://example.org/new')
        for key in self.values:
            missing = self.values.copy()
            missing.pop(key)
            for values in [missing, {**self.values, key: '　'}, {**self.values, key: None}]:
                with self.subTest(key=key), self.assertRaises(ValidationError):
                    Resubmission(**values)

    def test_rejects_invalid_repository_and_client_decisions(self):
        """拒绝带口令的链接、客户端代填的原名、轮次、结论及旧版地址字段。"""
        for change in [dict(repoUrl='https://user:sample@example.org'), dict(repoUrl='local'), dict(round=2),
                       dict(pptName='report.pdf'), dict(status='passed'), dict(videoUrl='https://example.org')]:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                Resubmission(**{**self.values, **change})

    def test_no_store_or_wrong_account_cannot_write(self):
        """换号和未配置轮次适配时不访问数据库。"""
        for account, rounds, expected in [('other', Mock(), 409), ('student', None, 503)]:
            connection = Mock()
            with self.assertRaises(HTTPException) as error:
                resubmit(connection, account, 'original', Resubmission(**self.values), Mock(), rounds)
            self.assertEqual(error.exception.status_code, expected)
            self.assertEqual(connection.mock_calls, [])
