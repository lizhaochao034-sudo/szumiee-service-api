"""验证真实等级申请存储、本人范围、证据回执与初审转入真实状态。"""

from datetime import datetime, timezone
import json
from unittest import TestCase
from unittest.mock import MagicMock, patch

from app.api.account_application_store import (
    AccountApplicationStore,
    _evidence_snapshot,
    _from_epoch_ms,
    _stored_evidence,
)
from app.api.certification import ApplyLevel, CourseCondition, CurrentApplication, RouteAssignment
from app.main import app


class AccountApplicationStoreTests(TestCase):
    """用调用参数和纯函数验证真实 schema 适配，不依赖数据库服务。"""

    def setUp(self):
        self.store = AccountApplicationStore()
        self.connection = MagicMock()
        self.ms = 1_797_000_000_123
        self.when = datetime.fromtimestamp(self.ms / 1000, tz=timezone.utc)

    def test_epoch_millisecond_conversion_and_invalid_values(self):
        self.assertEqual(_from_epoch_ms(self.ms), self.when)
        self.assertIsNone(_from_epoch_ms(None))
        self.assertIsNone(_from_epoch_ms('not-a-time'))

    def test_evidence_snapshot_roundtrip_and_malformed_values(self):
        evidence = (CourseCondition('course-a', True, self.when), CourseCondition('course-b', True, None))
        stored = _stored_evidence(json.loads(_evidence_snapshot(evidence)))
        self.assertEqual(stored, evidence)
        for invalid in (None, [], {}, [{'courseId': 'course-a', 'completed': False}],
                        [{'courseId': '', 'completed': True}], [{'courseId': 'course-a', 'completed': True, 'finishedAt': 1}],
                        [{'courseId': 'course-a', 'completed': True, 'finishedAt': 'bad'}]):
            with self.subTest(invalid=invalid):
                self.assertIsNone(_stored_evidence(invalid))

    def test_find_returns_only_the_original_receipt(self):
        self.connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
            'certification_id': 'cert-1', 'level': 'basic', 'submitted_at': self.ms,
        }
        receipt = self.store.find(self.connection, 'student', 'key-1')
        self.assertEqual(receipt.id, 'cert-1')
        self.assertEqual(receipt.level, 'basic')
        self.assertEqual(receipt.submittedAt, self.when)
        sql, params = self.connection.execute.call_args.args
        self.assertIn('service_storage.certification_application_receipt', str(sql))
        self.assertEqual(params, {'aid': 'student', 'key': 'key-1'})

    def test_has_record_queries_real_chinese_level_for_current_account(self):
        self.connection.execute.return_value.scalar.return_value = True
        self.assertTrue(self.store.has_record(self.connection, 'student', 'basic'))
        sql, params = self.connection.execute.call_args.args
        self.assertIn('from zg.certification', str(sql))
        self.assertIn("status <> 'rejected'", str(sql))
        self.assertEqual(params, {'aid': 'student', 'level': '初阶'})

    def test_current_returns_latest_application_per_level(self):
        self.connection.execute.return_value.mappings.return_value.all.return_value = []
        old = CurrentApplication(id='old', level='basic', submittedAt=self.when, status='rejected',
                                 rejectionReason='材料待补充')
        new = CurrentApplication(id='new', level='basic', submittedAt=self.when, status='pendingMinister')
        mid = CurrentApplication(id='mid', level='mid', submittedAt=self.when, status='pendingAdmin')
        with patch('app.api.certification.AccountApplicationReader.current', return_value=[old, new, mid]):
            result = self.store.current(self.connection, 'student')
        self.assertEqual(result, [new, mid])

    def test_locked_courses_requires_evidence_for_every_stored_application(self):
        self.connection.execute.return_value.mappings.return_value.all.return_value = []
        self.assertEqual(self.store.locked_courses(self.connection, 'student'), set())
        self.connection.execute.return_value.mappings.return_value.all.return_value = [
            {'certification_id': 'a', 'course_id': 'course-a'},
            {'certification_id': 'a', 'course_id': 'course-b'},
            {'certification_id': 'b', 'course_id': 'course-a'},
        ]
        self.assertEqual(self.store.locked_courses(self.connection, 'student'), {'course-a', 'course-b'})
        self.connection.execute.return_value.mappings.return_value.all.return_value = [
            {'certification_id': 'a', 'course_id': None},
        ]
        self.assertIsNone(self.store.locked_courses(self.connection, 'student'))

    def test_create_writes_real_certification_materials_and_receipt(self):
        submissions = MagicMock()
        submissions.mappings.return_value.all.return_value = [{'course_id': 'course-a', 'submission_id': 'submission-a'}]
        previous = MagicMock()
        previous.scalar_one_or_none.return_value = None
        timestamp = MagicMock()
        timestamp.scalar_one.return_value = self.ms
        self.connection.execute.side_effect = [submissions, previous, timestamp, MagicMock(), MagicMock(), MagicMock()]
        body = ApplyLevel(accountId='student', level='basic', requestKey='key-1')
        assignment = RouteAssignment('student', 'route-1', '2026-12-01T00:00:00+00:00')
        receipt = self.store.create(
            self.connection, body, assignment, (CourseCondition('course-a', True, self.when),),
        )
        self.assertEqual(receipt.level, 'basic')
        self.assertEqual(receipt.status, 'pendingMinister')
        sqls = [str(call.args[0]) for call in self.connection.execute.call_args_list]
        self.assertTrue(any('insert into zg.certification' in sql for sql in sqls))
        self.assertTrue(any('insert into zg.certification_application_material' in sql for sql in sqls))
        self.assertTrue(any('insert into service_storage.certification_application_receipt' in sql for sql in sqls))
        sql, params = self.connection.execute.call_args_list[0].args
        self.assertEqual(params, {'aid': 'student', 'courses': ['course-a']})
        sql, params = self.connection.execute.call_args_list[3].args
        self.assertEqual(params['level'], '初阶')
        self.assertIn('insert into zg.certification', str(sql))
        self.assertEqual(params['aid'], 'student')
        self.connection.commit.assert_not_called()

    def test_create_links_new_application_to_rejected_predecessor(self):
        """真实触发器要求新提交关联被驳回的旧申请，不能用初次申请绕过再提交。"""
        submissions = MagicMock()
        submissions.mappings.return_value.all.return_value = [{'course_id': 'course-a', 'submission_id': 'submission-a'}]
        previous = MagicMock()
        previous.scalar_one_or_none.return_value = 'old-cert'
        timestamp = MagicMock()
        timestamp.scalar_one.return_value = self.ms
        self.connection.execute.side_effect = [submissions, previous, timestamp, MagicMock(), MagicMock(), MagicMock(), MagicMock()]
        body = ApplyLevel(accountId='student', level='basic', requestKey='key-2')
        receipt = self.store.create(
            self.connection, body, RouteAssignment('student', 'route-1', 'release'),
            (CourseCondition('course-a', True, self.when),),
        )
        sqls = [(str(call.args[0]), call.args[1] if len(call.args) > 1 else {})
                for call in self.connection.execute.call_args_list]
        links = [(sql, params) for sql, params in sqls if 'insert into zg.certification_resubmission' in sql]
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0][1]['previous'], 'old-cert')
        self.assertEqual(links[0][1]['id'], receipt.id)
        self.assertEqual(links[0][1]['level'], '初阶')
        self.assertIn('status = \'rejected\'', sqls[1][0])

    def test_create_refuses_missing_submission_evidence_before_insert(self):
        self.connection.execute.return_value.mappings.return_value.all.return_value = []
        body = ApplyLevel(accountId='student', level='basic', requestKey='key-1')
        with self.assertRaises(Exception) as raised:
            self.store.create(
                self.connection, body, RouteAssignment('student', 'route-1', 'release'),
                (CourseCondition('course-a', True, None),),
            )
        self.assertEqual(getattr(raised.exception, 'status_code', None), 409)
        self.assertEqual(self.connection.execute.call_count, 1)

    def test_forward_updates_real_status_and_returns_review_time(self):
        self.connection.execute.return_value.scalar_one_or_none.return_value = self.ms
        result = self.store.forward(self.connection, 'cert-1', 'manager-1')
        self.assertEqual(result, self.when)
        sql, params = self.connection.execute.call_args.args
        self.assertIn("set status = 'minister_approved'", str(sql))
        self.assertIn("item.status = 'submitted'", str(sql))
        self.assertEqual(params, {'identifier': 'cert-1', 'manager': 'manager-1'})

    def test_account_mode_wires_real_application_store_and_reader(self):
        self.assertIsInstance(app.state.application_store, AccountApplicationStore)
        self.assertIs(app.state.application_reader, app.state.application_store)


if __name__ == '__main__':
    unittest.main()
