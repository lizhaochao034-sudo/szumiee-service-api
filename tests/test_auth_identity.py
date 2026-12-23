"""验证认证响应只公开数据库确认的当前职责。"""

import unittest

from app.api.auth import identity


class AuthIdentityTests(unittest.TestCase):
    """覆盖复合账号职责与兼容角色的身份映射。"""

    def test_student_without_current_duty_keeps_student_scope(self):
        result = identity({"account_id": "student", "name": "学员", "roles": []})

        self.assertEqual(result.role, "student")
        self.assertEqual(result.menu_scopes, ["student"])

    def test_ta_tag_keeps_personal_learning(self):
        result = identity({
            "account_id": "ta",
            "name": "助教",
            "roles": ["ta"],
        })

        self.assertEqual(result.role, "ta")
        self.assertEqual(result.menu_scopes, ["student", "ta"])

    def test_chinese_ta_tag_adds_ta_scope(self):
        result = identity({
            "account_id": "ta",
            "name": "助教",
            "roles": [" 助教 "],
        })

        self.assertEqual(result.role, "ta")
        self.assertEqual(result.menu_scopes, ["student", "ta"])

    def test_role_tag_case_and_surrounding_spaces_are_normalized(self):
        result = identity({
            "account_id": "ta",
            "name": "助教",
            "roles": [" TA "],
        })

        self.assertEqual(result.menu_scopes, ["student", "ta"])

    def test_head_tag_keeps_personal_learning(self):
        result = identity({
            "account_id": "head",
            "name": "部长",
            "roles": ["department_head"],
        })

        self.assertEqual(result.role, "department_head")
        self.assertEqual(result.menu_scopes, ["student", "department_head"])

    def test_current_mgmt_tag_adds_department_head_scope(self):
        result = identity({
            "account_id": "head",
            "name": "部长",
            "roles": ["mgmt"],
        })

        self.assertEqual(result.role, "mgmt")
        self.assertEqual(result.menu_scopes, ["student", "department_head"])

    def test_chinese_minister_tag_adds_department_head_scope(self):
        result = identity({
            "account_id": "head",
            "name": "部长",
            "roles": ["部长"],
        })

        self.assertEqual(result.role, "department_head")
        self.assertEqual(result.menu_scopes, ["student", "department_head"])

    def test_multiple_tags_are_additive_without_duplicates(self):
        result = identity({
            "account_id": "dual",
            "name": "兼任成员",
            "roles": ["学员", "ta", "mgmt", "助教", "部长"],
        })

        self.assertEqual(result.role, "student")
        self.assertEqual(result.menu_scopes, ["student", "ta", "department_head"])

    def test_unknown_roles_do_not_grant_staff_scopes(self):
        result = identity({
            "account_id": "unknown",
            "name": "未知权限",
            "roles": ["administrator", "管理员"],
        })

        self.assertEqual(result.role, "student")
        self.assertEqual(result.menu_scopes, ["student"])

    def test_business_account_uses_current_duty_kinds(self):
        result = identity({
            "account_id": "dual",
            "name": "兼任成员",
            "roles": [],
            "active_duty_kinds": [" TA ", "department_head"],
        })

        self.assertEqual(result.role, "ta")
        self.assertEqual(result.menu_scopes, ["student", "ta", "department_head"])

    def test_generated_role_tags_cannot_override_empty_current_duties(self):
        result = identity({
            "account_id": "former-ta",
            "name": "已结束职责",
            "roles": ["ta", "mgmt"],
            "active_duty_kinds": [],
        })

        self.assertEqual(result.role, "student")
        self.assertEqual(result.menu_scopes, ["student"])


if __name__ == "__main__":
    unittest.main()
