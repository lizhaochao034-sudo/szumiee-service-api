"""验证认证响应只公开数据库确认的当前职责。"""

import unittest

from app.api.auth import identity


class AuthIdentityTests(unittest.TestCase):
    """覆盖复合账号职责与兼容角色的身份映射。"""

    def test_student_without_current_duty_keeps_student_scope(self):
        result = identity({"account_id": "student", "name": "学员", "roles": []})

        self.assertEqual(result.role, "student")
        self.assertEqual(result.menu_scopes, ["student"])

    def test_active_ta_assignment_adds_ta_scope(self):
        result = identity({
            "account_id": "ta",
            "name": "助教",
            "roles": [],
            "active_duty_kinds": [],
            "has_active_ta_assignment": True,
        })

        self.assertEqual(result.role, "ta")
        self.assertEqual(result.menu_scopes, ["student", "ta"])

    def test_active_head_duty_adds_department_head_scope(self):
        result = identity({
            "account_id": "head",
            "name": "部长",
            "roles": [],
            "active_duty_kinds": ["department_head"],
            "has_active_ta_assignment": False,
        })

        self.assertEqual(result.role, "department_head")
        self.assertEqual(result.menu_scopes, ["student", "department_head"])

    def test_legacy_and_active_duties_are_combined(self):
        result = identity({
            "account_id": "dual",
            "name": "兼任成员",
            "roles": ["student"],
            "active_duty_kinds": ["ta", "department_head"],
            "has_active_ta_assignment": False,
        })

        self.assertEqual(result.role, "student")
        self.assertEqual(result.menu_scopes, ["student", "ta", "department_head"])

    def test_expired_ta_assignment_does_not_add_ta_scope(self):
        result = identity({
            "account_id": "former-ta",
            "name": "已结束职责",
            "roles": [],
            "active_duty_kinds": [],
            "has_active_ta_assignment": False,
        })

        self.assertEqual(result.menu_scopes, ["student"])


if __name__ == "__main__":
    unittest.main()
