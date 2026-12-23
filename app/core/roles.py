"""集中维护当前任命与独立认证角色的服务端授权条件。"""

import os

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
ACTIVE_DUTY_COLUMNS = {
    "roles": '("职务").active',
    "account.roles": '(account."职务").active',
    "manager.roles": '(manager."职务").active',
    "reviewer.roles": '(reviewer."职务").active',
}
AUTH_MODE = os.environ.get("AUTH_MODE", "account")


def role_match_sql(column: str, scope: str) -> str:
    """构造当前任命或独立认证角色的 SQL 授权条件。"""
    if column not in ROLE_SQL_COLUMNS or scope not in ROLE_SQL_ARRAYS:
        raise ValueError("不支持的角色列或职责范围")
    if AUTH_MODE == "account":
        duty_kind = {"ta": "ta", "department_head": "department_head"}[scope]
        return (
            "exists (select 1 from unnest((" + ACTIVE_DUTY_COLUMNS[column]
            + ")) as active_duty where lower(btrim(active_duty.kind::text)) = '"
            + duty_kind + "')"
        )
    return (
        "exists (select 1 from unnest(coalesce(" + column + ", ARRAY[]::text[])) as role_tag(value) "
        "where lower(btrim(role_tag.value)) = any (" + ROLE_SQL_ARRAYS[scope] + "))"
    )
