"""验证账号角色 SQL 使用固定列及统一归一规则。"""

import unittest

from app.core.roles import role_match_sql


class RoleSqlTests(unittest.TestCase):
    def test_tutor_match_normalizes_case_and_spaces(self):
        expression = role_match_sql("reviewer.roles", "ta")

        self.assertIn("unnest(coalesce(reviewer.roles, ARRAY[]::text[]))", expression)
        self.assertIn("lower(btrim(role_tag.value))", expression)
        self.assertIn("ARRAY['ta', '助教']::text[]", expression)

    def test_minister_match_accepts_formal_and_explicit_compatibility_tags(self):
        expression = role_match_sql("manager.roles", "department_head")

        self.assertIn("ARRAY['mgmt', 'department_head', '部长']::text[]", expression)

    def test_untrusted_sql_identifiers_are_rejected(self):
        with self.assertRaises(ValueError):
            role_match_sql("roles); select true; --", "ta")

        with self.assertRaises(ValueError):
            role_match_sql("roles", "administrator")


if __name__ == "__main__":
    unittest.main()
