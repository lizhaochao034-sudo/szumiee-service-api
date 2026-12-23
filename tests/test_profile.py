"""核对本人资料不越权，正式来源未配置或认定不明确时不产生假结论。"""

from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import QueryParams

from app.api.certification import CurrentApplication
from app.api.profile import AccountProfileStore, ProfileFields, granted_levels, read_profile


def record(level, status):
    """构造带有明确时区的合成认定记录。"""
    return CurrentApplication(id=level, level=level, status=status, submittedAt='2026-01-01T00:00:00Z')


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.user = SimpleNamespace(id='sample')
        self.state = SimpleNamespace()
        self.request = SimpleNamespace(app=SimpleNamespace(state=self.state), query_params=QueryParams())

    def test_no_grant_yet(self):
        self.assertEqual(granted_levels([]), [])
        self.assertEqual(granted_levels([record('basic', 'pendingAdmin'), record('mid', 'pendingMinister')]), [])

    def test_account_fields_are_scoped_and_roles_match_navigation(self):
        connection = MagicMock()
        connection.dialect.identifier_preparer.quote_schema.return_value = 'zg'
        fields = dict.fromkeys(ProfileFields.model_fields)
        fields.pop('identity')
        connection.execute.return_value.mappings.return_value.one.return_value = {
            **fields, 'account_id': 'sample', 'roles': ['ta'], 'school': '示例学校',
        }
        result = AccountProfileStore().read(connection, 'sample')
        query, parameters = connection.execute.call_args.args
        self.assertIn('WHERE account_id = :account_id', str(query))
        self.assertEqual(parameters, {'account_id': 'sample'})
        self.assertEqual(result.identity, '学员 · 助教')
        self.assertEqual(result.school, '示例学校')
        self.assertIsNone(result.trainingStatus)

    def test_grants_in_title_order(self):
        records = [record(level, 'granted') for level in ('top', 'high', 'basic')]
        self.assertEqual(granted_levels(records + [record('mid', 'pendingAdmin')]), ['basic', 'high', 'top'])

    def test_unknown_or_ambiguous_is_not_empty(self):
        self.assertIsNone(granted_levels([record('high', 'unknown')]))
        self.assertIsNone(granted_levels([record('mid', 'granted'), record('mid', 'pendingAdmin')]))

    def test_session_only(self):
        self.request.query_params = QueryParams('accountId=other')
        with self.assertRaises(HTTPException) as error:
            read_profile(self.request, self.user)
        self.assertEqual(error.exception.status_code, 422)

    def test_missing_profile_store(self):
        with self.assertRaises(HTTPException) as error:
            read_profile(self.request, self.user)
        self.assertEqual(error.exception.status_code, 503)

    @patch('app.api.profile.auth_settings')
    def test_missing_level_source_and_shared_snapshot(self, settings):
        engine = MagicMock()
        settings.return_value = (None, engine, None, None)
        connection = engine.begin.return_value.__enter__.return_value
        self.state.profile_store = MagicMock()
        self.state.profile_store.read.return_value = ProfileFields(**dict.fromkeys(ProfileFields.model_fields))
        profile = read_profile(self.request, self.user)
        self.assertEqual(profile.accountId, self.user.id)
        self.assertIsNone(profile.studentNumber)
        self.assertIsNone(profile.engineerLevels)
        self.state.application_reader = MagicMock()
        self.state.application_reader.current.return_value = [record('basic', 'granted')]
        self.assertEqual(read_profile(self.request, self.user).engineerLevels, ['basic'])
        self.state.profile_store.read.assert_called_with(connection, self.user.id)
        self.state.application_reader.current.assert_called_once_with(connection, self.user.id)
        self.state.profile_store.read.side_effect = SQLAlchemyError('sample')
        with self.assertRaises(HTTPException) as error:
            read_profile(self.request, self.user)
        self.assertEqual((error.exception.status_code, error.exception.detail), (503, '个人资料暂不可用'))
