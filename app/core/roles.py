"""集中维护账号角色标签及其业务入口映射。"""

ROLE_TAGS = {
    "student": "student",
    "学员": "student",
    "ta": "ta",
    "助教": "ta",
    "department_head": "department_head",
    "部长": "department_head",
    "mgmt": "mgmt",
}

ROLE_SQL_ARRAYS = {
    "ta": "ARRAY['ta', '助教']::text[]",
    "department_head": "ARRAY['mgmt', 'department_head', '部长']::text[]",
}

ROLE_SQL_COLUMNS = frozenset({"roles", "account.roles", "manager.roles", "reviewer.roles"})


def role_match_sql(column: str, scope: str) -> str:
    """构造与登录标签归一规则一致的数据库角色条件。"""
    if column not in ROLE_SQL_COLUMNS or scope not in ROLE_SQL_ARRAYS:
        raise ValueError("不支持的角色列或职责范围")
    return (
        "exists (select 1 from unnest(coalesce(" + column + ", ARRAY[]::text[])) as role_tag(value) "
        "where lower(btrim(role_tag.value)) = any (" + ROLE_SQL_ARRAYS[scope] + "))"
    )
