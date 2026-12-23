"""核对本人成就与独立奖章查询的口径、权限范围和失败边界。"""

from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import QueryParams

from app.api.achievements import BadgeDetail, MemberProject, read_achievements, read_badges


class AchievementTests(unittest.TestCase):
    def setUp(self):
        self.user = SimpleNamespace(id='sample', menu_scopes=['department_head'])
        self.store = MagicMock()
        self.store.badges.return_value = []
        self.store.projects.return_value = []
        self.state = SimpleNamespace(achievement_store=self.store)
        self.request = SimpleNamespace(app=SimpleNamespace(state=self.state), query_params=QueryParams())
        engine = MagicMock()
        self.connection = engine.begin.return_value.__enter__.return_value
        settings = patch('app.api.achievements.auth_settings', return_value=(None, engine, None, None))
        settings.start()
        self.addCleanup(settings.stop)

    def test_summary_is_quantity_not_names(self):
        self.store.badges.return_value = [
            BadgeDetail(id='one', name='实践', reason='演示', count=2),
            BadgeDetail(id='two', name='实践', reason='参展', count=4),
        ]
        summary = read_achievements(self.request, self.user)
        self.assertEqual(summary.total, 6)
        self.assertEqual(summary.accountId, 'sample')
        self.store.badges.assert_called_once_with(self.connection, 'sample')
        self.store.projects.assert_called_once_with(self.connection, 'sample')
        self.connection.exec_driver_sql.assert_called_once_with(
            'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'
        )
        self.assertEqual(summary.model_dump(exclude={'projects'}), read_badges(self.request, self.user).model_dump())

    def test_missing_projects_are_not_empty(self):
        self.assertEqual(read_achievements(self.request, self.user).projects, [])
        self.store.projects.return_value = None
        result = read_achievements(self.request, self.user)
        self.assertIsNone(result.projects)
        self.assertEqual((result.total, result.badges), (0, []))

    def test_separate_badges_need_no_projects(self):
        self.store.projects.side_effect = SQLAlchemyError('sample')
        self.assertEqual(read_badges(self.request, self.user).total, 0)
        self.store.projects.assert_not_called()
        with self.assertRaises(HTTPException) as error:
            read_achievements(self.request, self.user)
        self.assertEqual((error.exception.status_code, error.exception.detail), (503, '成就暂不可用'))

    def test_reject_parameters_for_both_queries(self):
        for endpoint in (read_achievements, read_badges):
            for query in ('accountId=peer', 'scope=all', 'id=one&id=two'):
                self.request.query_params = QueryParams(query)
                with self.assertRaises(HTTPException) as error:
                    endpoint(self.request, self.user)
                self.assertEqual(error.exception.status_code, 422)
        self.store.badges.assert_not_called()

    def test_unconfigured_store(self):
        del self.state.achievement_store
        for endpoint in (read_achievements, read_badges):
            with self.assertRaises(HTTPException) as error:
                endpoint(self.request, self.user)
            self.assertEqual(error.exception.status_code, 503)

    def test_duplicate_rows_are_not_counted(self):
        badge = BadgeDetail(id='one', name='实践', reason=None, count=1)
        project = MemberProject(id='one', name='演示', status='unknown')
        for badges, projects in [([badge, badge], []), ([], [project, project])]:
            self.store.badges.return_value = badges
            self.store.projects.return_value = projects
            with self.assertRaises(HTTPException) as error:
                read_achievements(self.request, self.user)
            self.assertEqual(error.exception.status_code, 503)

    def test_reject_invalid_quantities(self):
        for count in (0, -1, 1.25, True, '2'):
            with self.assertRaises(ValueError):
                BadgeDetail(id='one', name='实践', reason=None, count=count)
