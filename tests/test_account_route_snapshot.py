"""验证真实账号路线发布快照到资格计算的字段映射。"""

import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock

from app.api.account_route_snapshot import AccountRouteSnapshot
from app.api.certification import eligibility_snapshot
from app.main import app


class AccountRouteSnapshotTests(unittest.TestCase):
    """不依赖数据库，逐字段核对已发布路线快照的读取结果。"""

    def setUp(self):
        self.connection = MagicMock()
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'route_id': 'route-1',
            'published_updated_at': datetime(2026, 12, 1, tzinfo=timezone.utc),
            'snapshot': {
                'name': '学习路线',
                'stages': [
                    {'name': '初阶', 'courses': [
                        {'course_id': 'course-a', 'name': 'C 语言'},
                        {'course_id': 'course-b', 'name': '数字电路'},
                    ]},
                    {'name': '中阶', 'courses': []},
                    {'name': '卓越', 'courses': [{'course_id': 'course-top', 'name': '顶石'}]},
                ],
            },
        }

    def test_maps_published_stages_to_ordered_courses(self):
        result = AccountRouteSnapshot()(self.connection, 'student-1')

        self.assertEqual(len(result.assignments), 1)
        self.assertEqual(result.assignments[0].route_id, 'route-1')
        self.assertEqual(result.assignments[0].release, '2026-12-01T00:00:00+00:00')
        self.assertEqual([item.level for item in result.published], ['basic', 'top'])
        self.assertEqual(result.published[0].course_ids, ('course-a', 'course-b'))
        self.assertEqual(result.names, {'course-a': 'C 语言', 'course-b': '数字电路', 'course-top': '顶石'})

    def test_missing_route_returns_empty_snapshot(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = None

        result = AccountRouteSnapshot()(self.connection, 'student-1')

        self.assertEqual(result.assignments, ())
        self.assertEqual(result.published, ())
        self.assertEqual(result.names, {})

    def test_real_snapshot_shape_resolves_a_required_course(self):
        result = AccountRouteSnapshot()(self.connection, 'student-1')
        only_basic = type(result)(result.assignments, (result.published[0],), result.names)

        eligibility = eligibility_snapshot(self.connection, 'student-1', only_basic, 'basic')

        self.assertEqual([course.id for course in eligibility.levels[0].courses], ['course-a', 'course-b'])

    def test_account_mode_wires_route_snapshot(self):
        self.assertIsInstance(app.state.route_snapshot, AccountRouteSnapshot)


if __name__ == '__main__':
    unittest.main()
