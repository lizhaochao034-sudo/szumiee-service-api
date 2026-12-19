"""验证真实徽章颁发记录到本人成就明细的只读映射。"""

import unittest
from unittest.mock import MagicMock

from app.api.account_achievements import AccountAchievementStore
from app.main import app


class AccountAchievementStoreTests(unittest.TestCase):
    """不依赖数据库，核对颁发记录、原因和未知项目来源的返回口径。"""

    def setUp(self):
        self.connection = MagicMock()

    def set_rows(self, rows):
        self.connection.execute.return_value.mappings.return_value.all.return_value = rows

    def test_each_award_row_maps_to_one_badge_detail(self):
        self.set_rows([
            {'id': 'award-1', 'name': '实践之星', 'reason': '志愿服务'},
            {'id': 'award-2', 'name': '学习之星', 'reason': None},
        ])

        badges = AccountAchievementStore().badges(self.connection, 'account-1')

        self.assertEqual([(b.id, b.name, b.reason, b.count) for b in badges], [
            ('award-1', '实践之星', '志愿服务', 1),
            ('award-2', '学习之星', None, 1),
        ])
        query, params = self.connection.execute.call_args.args
        sql = str(query)
        self.assertIn('badge_award', sql)
        self.assertIn('join', sql)
        self.assertIn('admin_badge_award_meta', sql)
        self.assertIn('award.owner_id = :account_id', sql)
        self.assertIn('order by award.awarded_at, award.badge_award_id', sql)
        self.assertEqual(params, {'account_id': 'account-1'})

    def test_no_award_rows_is_a_known_empty_result(self):
        self.set_rows([])

        self.assertEqual(AccountAchievementStore().badges(self.connection, 'account-1'), [])

    def test_missing_project_source_is_unknown_not_empty(self):
        store = AccountAchievementStore()

        self.assertIsNone(store.projects(self.connection, 'account-1'))
        self.connection.execute.assert_not_called()

    def test_account_mode_wires_achievement_store(self):
        self.assertIsInstance(app.state.achievement_store, AccountAchievementStore)


if __name__ == '__main__':
    unittest.main()
