"""核对本人历史展示状态与旧仓库链接筛选。"""

import unittest

from app.api.history import _safe_repository, _status


class HomeworkHistoryTests(unittest.TestCase):
    """确保展示层不推测现场结论或透出仓库凭据。"""

    def test_status_uses_recorded_decision(self):
        """总分与现场结论分离，未映射状态保持未知。"""
        self.assertEqual(_status({'report_result': 'pass', 'status': 'rejected', 'published': False}), 'passed')
        self.assertEqual(_status({'report_result': None, 'status': 'scheduled', 'published': True}), 'scheduled')
        self.assertEqual(_status({'report_result': None, 'status': 'review', 'published': False}), 'review')
        self.assertEqual(_status({'report_result': None, 'status': 'legacy', 'published': False}), 'unknown')

    def test_repository_must_be_http_without_credentials(self):
        """拒绝脚本协议、缺少主机及内嵌账号口令。"""
        self.assertEqual(_safe_repository('https://example.org/repo'), 'https://example.org/repo')
        for value in ('javascript:alert(1)', 'https://user:secret@example.org/repo', '/local/path', None):
            self.assertIsNone(_safe_repository(value))


if __name__ == '__main__':
    unittest.main()
