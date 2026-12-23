"""验证账号角色 SQL 使用固定列及统一归一规则。"""

import unittest

from app.core.roles import role_match_sql


class RoleSqlTests(unittest.TestCase):
    def test_tutor_match_normalizes_case_and_spaces(self):
        expression = role_match_sql("reviewer.roles", "ta")

        self.assertIn('unnest(((reviewer."职务").active))', expression)
        self.assertIn("active_duty.kind::text", expression)
        self.assertNotIn("active_duty.value", expression)
        self.assertIn("= 'ta'", expression)
        self.assertNotIn("reviewer.roles", expression)

    def test_minister_match_uses_the_current_department_head_appointment(self):
        expression = role_match_sql("manager.roles", "department_head")

        self.assertIn('unnest(((manager."职务").active))', expression)
        self.assertIn("= 'department_head'", expression)

    def test_independent_authentication_keeps_explicit_role_tags(self):
        from unittest.mock import patch

        with patch("app.core.roles.AUTH_MODE", "service_auth"):
            expression = role_match_sql("manager.roles", "department_head")

        self.assertIn("unnest(coalesce(manager.roles, ARRAY[]::text[]))", expression)
        self.assertIn("ARRAY['mgmt', 'department_head', '部长']::text[]", expression)

    def test_untrusted_sql_identifiers_are_rejected(self):
        with self.assertRaises(ValueError):
            role_match_sql("roles); select true; --", "ta")

        with self.assertRaises(ValueError):
            role_match_sql("roles", "administrator")


if __name__ == "__main__":
    unittest.main()
