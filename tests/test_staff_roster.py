"""用合成账号和内存数据验证认证与名单隔离。"""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import sqlalchemy as sa
from fastapi import FastAPI, HTTPException

from app.api import auth, staff


class StaffRosterTests(unittest.IsolatedAsyncioTestCase):
    """通过内存 ASGI 请求验证六种职责状态。"""

    def test_incomplete_roster_is_not_an_empty_or_partial_list(self):
        """任何一行有问题，均不返回已有的其他姓名。"""
        engine = MagicMock()
        connection = engine.connect.return_value.__enter__.return_value
        user = SimpleNamespace(id='tutor', menu_scopes=['ta'])
        request = SimpleNamespace(query_params={})
        with patch.object(staff, 'auth_settings', return_value=(None, engine, None, None)):
            for item in ({'id': '', 'name': '乙'}, {'id': 'two', 'name': '  '}, {'id': 'two', 'name': None}):
                connection.execute.return_value.mappings.return_value = [{'id': 'one', 'name': '甲'}, item]
                with self.assertRaises(HTTPException) as error:
                    staff.roster('ta', request, user)
                self.assertEqual((error.exception.status_code, error.exception.detail), (503, '服务暂不可用'))

    def test_no_silent_fallback_to_unfiltered_roster(self):
        """基础名单不支持按课程筛选，拒绝参数而非返回全部学员。"""
        request = SimpleNamespace(query_params={'courseId': 'one'})
        user = SimpleNamespace(id='tutor', menu_scopes=['ta'])
        with self.assertRaises(HTTPException) as error:
            staff.roster('ta', request, user)
        self.assertEqual(error.exception.status_code, 422)

    def test_roster_reads_business_name_from_personal_composite(self):
        """正式 SQL 使用业务账号复合姓名，并保留当前负责和选课范围。"""
        engine = MagicMock()
        connection = engine.connect.return_value.__enter__.return_value
        connection.execute.return_value.mappings.return_value = [{'id': 'sample-a', 'name': '甲'}]
        request = SimpleNamespace(query_params={})
        user = SimpleNamespace(id='tutor', menu_scopes=['ta'])
        with patch.object(staff, 'auth_settings', return_value=(None, engine, None, None)):
            result = staff.roster('ta', request, user)

        self.assertEqual([item.model_dump() for item in result.items], [{'id': 'sample-a', 'name': '甲'}])
        query = str(connection.execute.call_args.args[0])
        self.assertIn('(a.personal).name as name', query)
        self.assertIn('current_tutors', query)
        self.assertIn('enrollment', query)
        self.assertNotIn('a.name', query)

    async def request(self, path, method="GET", cookie="", body=None):
        """直接执行 ASGI 请求并收集响应。"""
        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode()}

        headers = [(b"origin", b"http://test"), (b"content-type", b"application/json")]
        if cookie:
            headers.append((b"cookie", cookie.encode()))
        await self.app(
            {"type": "http", "method": method, "scheme": "http", "path": path,
             "query_string": b"", "headers": headers},
            receive,
            send,
        )
        return sent[0]["status"], dict(sent[0]["headers"]), sent[1]["body"]

    async def test_six_cases_and_session_lifecycle(self):
        """验证任命、分配、撤任、退出以及最小响应字段。"""
        self.app = FastAPI()
        self.app.include_router(auth.router)
        self.app.include_router(staff.router)
        self.app.state.settings = type("Settings", (), {
            "auth_origins": "http://test", "cookie_secure": False,
        })()
        engine = sa.create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=sa.pool.StaticPool,
        )
        self.addCleanup(engine.dispose)
        session = None
        row = {"account_id": "sample-tutor", "name": "合成助教", "roles": []}

        def claim(connection, table, username, password_hash, session_id):
            nonlocal session
            session = session_id
            return row

        def current(connection, table, account_id, session_id):
            return row if session_id == session else None

        def clear(connection, table, account_id, session_id):
            nonlocal session
            session = None

        with engine.begin() as connection:
            for statement in (
                "create table account (account_id text primary key, name text, private text)",
                "create table enrollment (account_id text, course_id text)",
                "create table current_tutors (student_account_id text, course_id text, tutor_account_id text)",
                "create table current_staff_scope (staff_account_id text, member_account_id text, scope text, course_id text)",
                "insert into account values ('sample-a','甲','隐藏'), ('sample-b','乙','隐藏'), ('other','丙','隐藏')",
                "insert into enrollment values ('sample-a','c1'), ('sample-a','c2'), ('sample-b','c1')",
            ):
                connection.exec_driver_sql(statement)

        settings = self.app.state.settings, engine, None, "synthetic-test-key" * 3
        with (
            patch.object(auth, "auth_settings", return_value=settings),
            patch.object(staff, "auth_settings", return_value=settings),
            patch.object(staff, "BUSINESS_SCHEMA", "main"),
            patch.object(staff, "_account_name", side_effect=lambda account_alias: f"{account_alias}.name"),
            patch.object(auth.accounts, "password_hash_of", return_value="synthetic"),
            patch.object(auth, "verify_password", return_value=True),
            patch.object(auth.accounts, "claim_session", side_effect=claim),
            patch.object(auth.accounts, "identity_by_session", side_effect=current),
            patch.object(auth.accounts, "clear_session", side_effect=clear),
        ):
            row["roles"] = ["student"]
            status, headers, body = await self.request(
                "/api/auth/login", "POST", body={"username": "synthetic", "password": "synthetic"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["menu_scopes"], ["student"])
            cookie = headers[b"set-cookie"].decode().split(";", 1)[0]
            cases = (
                ("student", ["student"], [], [], None, None),
                ("ta-empty", ["ta"], [], [], [], None),
                ("ta-assigned", ["ta"], [("sample-a", "c1"), ("sample-a", "c2")], [], ["sample-a"], None),
                ("head-empty", ["mgmt"], [], [], None, ["sample-a", "sample-b"]),
                ("head-other-scope", ["mgmt"], [], [
                    ("sample-tutor", "sample-a", "advisor", None),
                ], None, ["sample-a", "sample-b"]),
                ("head-other-manager", ["mgmt"], [], [
                    ("someone-else", "sample-a", "department_head", None),
                ], None, ["sample-a", "sample-b"]),
                ("head-assigned-deduplicated", ["mgmt"], [], [
                    ("sample-tutor", "sample-a", "department_head", None),
                    ("sample-tutor", "sample-a", "department_head", None),
                    ("sample-tutor", "sample-b", "department_head", None),
                    ("sample-tutor", "other", "department_head", None),
                ], None, ["sample-a", "sample-b"]),
                ("dual", ["mgmt", "department_head", "ta"], [("sample-b", "c1")], [
                    ("sample-tutor", "sample-a", "department_head", None),
                    ("sample-tutor", "sample-b", "department_head", None),
                ], ["sample-b"], ["sample-a", "sample-b"]),
                ("after-ta-revoked", ["mgmt"], [("sample-b", "c1")], [
                    ("sample-tutor", "sample-a", "department_head", None),
                    ("sample-tutor", "sample-b", "department_head", None),
                ], None, ["sample-a", "sample-b"]),
            )
            names = {"sample-a": "甲", "sample-b": "乙"}
            prefix = "/api/v1/me/learning-progress/staff"
            for case, roles, assignments, head_assignments, ta, head in cases:
                with self.subTest(case=case):
                    row["roles"] = roles
                    with engine.begin() as connection:
                        connection.exec_driver_sql("delete from current_tutors")
                        connection.exec_driver_sql("delete from current_staff_scope")
                        connection.exec_driver_sql(
                            "insert into current_tutors values (?, ?, ?)",
                            [
                                ("sample-b", "wrong-course", row["account_id"]),
                                ("other", "c1", row["account_id"]),
                                ("sample-a", "c1", "other-tutor"),
                                *((member, course, row["account_id"]) for member, course in assignments),
                            ],
                        )
                        if head_assignments:
                            connection.exec_driver_sql(
                                "insert into current_staff_scope values (?, ?, ?, ?)",
                                head_assignments,
                            )
                    status, _, body = await self.request("/api/auth/me", cookie=cookie)
                    self.assertEqual(status, 200)
                    scopes = ["student"] + (["ta"] if ta is not None else [])
                    if head is not None:
                        scopes.append("department_head")
                    self.assertEqual(json.loads(body)["menu_scopes"], scopes)
                    self.assertEqual(json.loads(body)["role"], roles[0])
                    for scope, expected in (("ta", ta), ("department_head", head)):
                        status, headers, body = await self.request(f"{prefix}/{scope}/roster", cookie=cookie)
                        self.assertEqual(headers[b"cache-control"], b"no-store")
                        self.assertEqual(status, 403 if expected is None else 200)
                        if expected is not None:
                            self.assertEqual(json.loads(body), {
                                "items": [{"id": member, "name": names[member]} for member in expected],
                            })

            status, headers, body = await self.request("/api/auth/logout", "POST", cookie=cookie)
            self.assertEqual((status, body), (204, b""))
            self.assertIn(b"Max-Age=0", headers[b"set-cookie"])
            for path in ("/api/auth/me", f"{prefix}/ta/roster", f"{prefix}/department_head/roster"):
                status, headers, _ = await self.request(path, cookie=cookie)
                self.assertEqual(status, 401)
                self.assertEqual(headers[b"cache-control"], b"no-store")
