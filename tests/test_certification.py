"""核对本人要求课程的范围、完成位和逐课缺口。"""

from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from fastapi import HTTPException, Response
import sqlalchemy as sa
from starlette.datastructures import QueryParams

from app.api import certification
from app.api.certification import (
    AccountApplicationReader,
    AssignedCourses,
    PublishedLevel,
    RouteAssignment,
    _current_application,
    course_conditions,
    resolve_courses,
)


class ConditionTests(TestCase):
    """只从已确认的本人路线读取条件，不由学习目录反推要求。"""

    def setUp(self):
        self.connection = Mock()
        self.finished = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.connection.execute.return_value.mappings.return_value.all.return_value = [
            dict(course_id='done', account_completed=True, account_finished_at=self.finished),
            dict(course_id='exempt', account_completed=True, account_finished_at=None),
            dict(course_id='pending', account_completed=False, account_finished_at=None),
            dict(course_id='unknown', account_completed=None, account_finished_at=None),
        ]

    def test_all_levels_are_visible_but_only_two_are_in_scope(self):
        """完成但无完成时间也计入资格，清单外课程不影响结果。"""
        for level in ['basic', 'mid', 'high', 'top']:
            with self.subTest(level=level):
                assigned = AssignedCourses('me', level, 'published', ('exempt', 'done'))
                result = course_conditions(self.connection, 'me', level, assigned)
                self.assertIs(result.qualified, True)
                self.assertEqual(result.application_scope, level in ('basic', 'mid'))
                self.assertEqual([row.finished_at for row in result.courses], [None, self.finished])

    def test_missing_course_is_not_removed_when_requirements_change(self):
        """旧版满足，新版缺课。未知记录不能当作已完成或明确未完成。"""
        for version, ids, expected in [('old', ('done',), True), ('new', ('done', 'missing'), None),
                                       ('mixed', ('missing', 'unknown', 'pending', 'done'), False)]:
            with self.subTest(version=version):
                assigned = AssignedCourses('me', 'mid', version, ids)
                result = course_conditions(self.connection, 'me', 'mid', assigned)
                self.assertIs(result.qualified, expected)
                self.assertEqual(tuple(row.course_id for row in result.courses), ids)
        self.assertEqual([row.completed for row in result.courses], [None, None, False, True])
        self.assertEqual(self.connection.execute.call_args.args[1], {'aid': 'me'})

    def test_unverified_scope_is_not_a_passing_empty_set(self):
        """目录不可信时不查询账号记录，也不输出其他人的课程。"""
        for assigned in [None, AssignedCourses('other', 'mid', 'v1', ('done',)),
                         AssignedCourses('me', 'basic', 'v1', ('done',)), AssignedCourses('me', 'mid', ' ', ('done',)),
                         AssignedCourses('me', 'mid', 'v1', ()), AssignedCourses('me', 'mid', 'v1', (' ',)),
                         AssignedCourses('me', 'mid', 'v1', ('done', 'done'))]:
            with self.subTest(assigned=assigned):
                result = course_conditions(self.connection, 'me', 'mid', assigned)
                self.assertIsNone(result.qualified)
                self.assertEqual(result.courses, ())
        self.connection.execute.assert_not_called()


class ApplicationTests(TestCase):
    """申请范围、身份与在审状态均由后端复核。"""

    def setUp(self):
        self.connection = Mock()
        self.connection.begin_nested.return_value = MagicMock()
        self.connection.begin_nested.return_value.__enter__.return_value = self.connection
        self.store = Mock()
        self.body = certification.ApplyLevel(accountId='mine', level='mid', requestKey='first')

    def test_database_application_reader_maps_only_explicit_states(self):
        """只把明确提交与有效认定映射为确定状态，空时间和未知等级原样保留。"""
        submitted = 1_797_000_000_000
        cases = [
            ({'id': 'pending', 'level': '初阶', 'submitted_at': submitted, 'status': 'submitted',
              'minister_at': None, 'admin_at': None, 'granted': False}, 'basic', 'pendingMinister'),
            ({'id': 'pending-after-prior-grant', 'level': 'basic', 'submitted_at': submitted, 'status': 'submitted',
              'minister_at': None, 'admin_at': None, 'granted': True}, 'basic', 'pendingMinister'),
            ({'id': 'forwarded', 'level': 'mid', 'submitted_at': submitted, 'status': 'submitted',
              'minister_at': submitted, 'admin_at': None, 'granted': False}, 'mid', 'pendingAdmin'),
            ({'id': 'forwarded-after-prior-grant', 'level': 'mid', 'submitted_at': submitted, 'status': 'submitted',
              'minister_at': submitted, 'admin_at': None, 'granted': True}, 'mid', 'pendingAdmin'),
            ({'id': 'approved', 'level': 'basic', 'submitted_at': submitted, 'status': 'submitted',
              'minister_at': submitted, 'admin_at': submitted, 'granted': True}, 'basic', 'unknown'),
            ({'id': 'granted', 'level': 'basic', 'submitted_at': submitted, 'status': 'granted',
              'minister_at': submitted, 'admin_at': submitted, 'granted': True}, 'basic', 'granted'),
            ({'id': 'real-passed', 'level': '初阶', 'submitted_at': submitted, 'status': 'passed',
              'minister_at': submitted, 'admin_at': submitted, 'granted': True}, 'basic', 'granted'),
            ({'id': 'real-minister-approved', 'level': '中阶', 'submitted_at': submitted,
              'status': 'minister_approved', 'minister_at': submitted, 'admin_at': None, 'granted': False},
             'mid', 'pendingAdmin'),
            ({'id': 'real-processing', 'level': '初阶', 'submitted_at': submitted, 'status': 'processing',
              'minister_at': submitted, 'admin_at': None, 'granted': False}, 'basic', 'pendingAdmin'),
            ({'id': 'real-rejected', 'level': '初阶', 'submitted_at': submitted, 'status': 'rejected',
              'minister_at': submitted, 'admin_at': None, 'granted': False}, 'basic', 'rejected'),
            ({'id': 'other-level-grant', 'level': 'basic', 'submitted_at': submitted, 'status': 'submitted',
              'minister_at': None, 'admin_at': None, 'granted': False}, 'basic', 'pendingMinister'),
            ({'id': 'returned', 'level': 'mystery', 'submitted_at': None, 'status': 'rejected',
              'minister_at': None, 'admin_at': None, 'granted': False}, None, 'rejected'),
        ]
        for row, level, status in cases:
            with self.subTest(id=row['id']):
                result = _current_application(row)
                self.assertEqual((result.level, result.status), (level, status))
                self.assertEqual(result.submittedAt is None, row['submitted_at'] is None)

    def test_database_application_reader_scopes_current_items_to_account(self):
        """只读申请查询绑定当前账号，并使用中文数据库等级别名。"""
        row = {'id': 'one', 'level': '初阶', 'submitted_at': 1_797_000_000_000, 'status': 'submitted',
               'minister_at': None, 'admin_at': None, 'granted': False}
        self.connection.execute.return_value.mappings.return_value.all.return_value = [row]

        result = AccountApplicationReader().current(self.connection, 'mine')

        self.assertEqual([(item.level, item.status) for item in result], [('basic', 'pendingMinister')])
        self.assertEqual(self.connection.execute.call_args.args[1], {'aid': 'mine'})
        query = str(self.connection.execute.call_args.args[0])
        self.assertIn('granted.account_id = c.student_id', query)
        self.assertIn('granted.level = c.level', query)
        self.assertNotIn('granted.certification_id', query)

    def test_rejection_reason_is_only_serialized_for_rejected_real_rows(self):
        """旧申请响应不多出新空键；真实退回项带出数据库中的原因。"""
        submitted = 1_797_000_000_000
        pending = _current_application({
            'id': 'pending', 'level': '初阶', 'submitted_at': submitted, 'status': 'submitted',
            'minister_at': None, 'admin_at': None, 'granted': False, 'reject_reason': None,
        })
        self.assertEqual(set(pending.model_dump(mode='json')), {'id', 'level', 'submittedAt', 'status'})
        rejected = _current_application({
            'id': 'returned', 'level': '初阶', 'submitted_at': submitted, 'status': 'rejected',
            'minister_at': None, 'admin_at': None, 'granted': False, 'reject_reason': ' 材料需补充 ',
        })
        dumped = rejected.model_dump(mode='json')
        self.assertEqual(dumped['rejectionReason'], '材料需补充')
        no_reason = _current_application({
            'id': 'returned-no-text', 'level': '初阶', 'submitted_at': submitted, 'status': 'rejected',
            'minister_at': None, 'admin_at': None, 'granted': False, 'reject_reason': None,
        })
        self.assertNotIn('rejectionReason', no_reason.model_dump(mode='json'))

    def test_database_application_reader_has_no_effect_for_missing_records(self):
        """本人没有等级申请时返回可核实的空记录。"""
        self.connection.execute.return_value.mappings.return_value.all.return_value = []

        self.assertEqual(AccountApplicationReader().current(self.connection, 'mine'), [])

    def test_database_application_reader_keeps_missing_material_scope_unknown(self):
        """待办申请无逐课材料时不把必做任务误解锁。"""
        self.connection.execute.side_effect = [
            Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=['one'])))),
            Mock(mappings=Mock(return_value=Mock(all=Mock(return_value=[])))),
        ]

        self.assertIsNone(AccountApplicationReader().locked_courses(self.connection, 'mine'))

    def test_database_application_reader_keeps_scope_unknown_when_material_table_is_missing(self):
        """逐课材料表缺失时保留学习读取，并将锁定范围标为未知。"""
        missing_table = sa.exc.ProgrammingError('query', {}, Mock(sqlstate='42P01'))
        self.connection.execute.side_effect = [
            Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=['one'])))),
            missing_table,
        ]

        result = AccountApplicationReader().locked_courses(self.connection, 'mine')

        self.assertIsNone(result)
        self.connection.begin_nested.assert_called_once()

    def test_database_application_reader_does_not_mask_other_material_table_errors(self):
        """权限或服务错误不能被误报为可读取的未知锁状态。"""
        denied = sa.exc.ProgrammingError('query', {}, Mock(sqlstate='42501'))
        self.connection.execute.side_effect = [
            Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=['one'])))),
            denied,
        ]

        with self.assertRaises(sa.exc.ProgrammingError):
            AccountApplicationReader().locked_courses(self.connection, 'mine')

    def test_database_application_reader_locks_recorded_material_courses(self):
        """有完整逐课依据时只锁申请保存的课程，不看当前路线变化。"""
        self.connection.execute.side_effect = [
            Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=['one'])))),
            Mock(mappings=Mock(return_value=Mock(all=Mock(return_value=[
                {'certification_id': 'one', 'student_id': 'mine', 'course_id': 'course-a'},
                {'certification_id': 'one', 'student_id': 'mine', 'course_id': 'course-b'},
            ])))),
        ]

        self.assertEqual(AccountApplicationReader().locked_courses(self.connection, 'mine'), {'course-a', 'course-b'})

    def test_database_application_reader_allows_changes_without_submitted_applications(self):
        """确认本人没有待办理申请时返回空锁定集合。"""
        self.connection.execute.return_value.scalars.return_value.all.return_value = []

        self.assertEqual(AccountApplicationReader().locked_courses(self.connection, 'mine'), set())
        self.assertEqual(self.connection.execute.call_args.args[1], {'aid': 'mine'})

    def test_database_application_reader_rejects_partial_material_evidence(self):
        """多份待办申请缺少其中一份材料时仍保留未知锁定状态。"""
        self.connection.execute.side_effect = [
            Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=['one', 'two'])))),
            Mock(mappings=Mock(return_value=Mock(all=Mock(return_value=[
                {'certification_id': 'one', 'student_id': 'mine', 'course_id': 'course-a'},
            ])))),
        ]

        self.assertIsNone(AccountApplicationReader().locked_courses(self.connection, 'mine'))

    def test_database_application_reader_keeps_null_course_scope_unknown(self):
        """逐课材料缺少课程编号时不能把空值转换成有效锁定编号。"""
        self.connection.execute.side_effect = [
            Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=['one'])))),
            Mock(mappings=Mock(return_value=Mock(all=Mock(return_value=[
                {'certification_id': 'one', 'student_id': 'mine', 'course_id': None},
            ])))),
        ]

        self.assertIsNone(AccountApplicationReader().locked_courses(self.connection, 'mine'))

    def test_unconfigured_certificate_source(self):
        """未配置证书时不查询业务库，不把缺来源当作尚未签发。"""
        request = Mock(query_params=QueryParams())
        request.app.state.issued_certificates = None
        with patch.object(certification, 'current_account', return_value='mine'), \
                patch.object(certification.accounts, 'engine_for') as engine:
            result = certification.read_certificates(request)
            self.assertEqual(result.accountId, 'mine')
            self.assertFalse(result.available)
            self.assertEqual(result.items, [])
            engine.assert_not_called()

    def test_incomplete_certificate_is_not_invented(self):
        """摘要缺少证面日期时提示重读，不自动填入今天的日期。"""
        request = Mock(query_params=QueryParams())
        request.app.state.issued_certificates.return_value = [dict(applicationId='one', level='basic',
            title='证书示例', holderName='样本学员', number=None)]
        with patch.object(certification, 'current_account', return_value='mine'), \
                patch.object(certification.accounts, 'engine_for') as engine:
            with self.assertRaises(HTTPException) as caught:
                certification.read_certificates(request)
            self.assertEqual(caught.exception.status_code, 503)
            connection = engine.return_value.connect.return_value.__enter__.return_value
            connection.exec_driver_sql.assert_called_once_with('set transaction read only')
            request.app.state.issued_certificates.assert_called_once_with(connection, 'mine')

    def test_unconfigured_application_storage(self):
        """未接入真实映射时不开放写入，读侧区分没有申请与未接入。"""
        request = Mock(query_params=QueryParams())
        request.app.state.application_reader = None
        request.app.state.application_store = None
        with patch.object(certification, 'current_account', return_value='mine'), \
                patch.object(certification, 'check_origin'), patch.object(certification.accounts, 'engine_for') as engine:
            result = certification.read_applications(request)
            self.assertFalse(result.available)
            self.assertEqual(result.items, [])
            with self.assertRaises(HTTPException) as caught:
                certification.apply_certification(request, self.body)
            self.assertEqual(caught.exception.status_code, 503)
            engine.assert_not_called()

    def test_block_wrong_scope_or_unavailable_storage(self):
        """换号、范围外等级以及缺少适配均不能触发数据库写入。"""
        for account, level, store, status in [('other', 'mid', self.store, 409), ('mine', 'top', self.store, 403),
                                              ('mine', 'high', self.store, 403), ('mine', 'basic', None, 503)]:
            with self.subTest(level=level), self.assertRaises(HTTPException) as caught:
                body = self.body.model_copy(update={'level': level})
                certification.apply_level(self.connection, account, body, store)
            self.assertEqual(caught.exception.status_code, status)
        self.connection.execute.assert_not_called()
        self.store.create.assert_not_called()


class MinisterTests(TestCase):
    """部长需要有效任命与完整申请依据。"""

    def test_explicitly_changed_completion_can_be_reviewed_but_missing_is_unknown(self):
        """M011 允许按原依据初审，不能把未知状态当成已确认的变化。"""
        route = RouteAssignment('member', 'design', 'one')
        level = PublishedLevel('design', 'one', 'mid', ('sample',))
        snapshot = certification.RouteSnapshot((route,), (level,), {})
        item = certification.PendingApplication('first', route, 'mid', datetime.now(timezone.utc),
                                                (certification.CourseCondition('sample', True, None),))
        for completed in (False, True, None):
            recorded = {'sample': certification.CourseCondition('sample', completed, None)}
            with self.subTest(completed=completed):
                self.assertEqual(certification.review_hold(item, snapshot, recorded) is None, completed is not None)
        self.assertIsNotNone(certification.review_hold(item, snapshot, {}))

    def test_no_appointment_cannot_read_or_handle_pending_requests(self):
        """没有在任部长身份时不触碰申请清单。"""
        connection = Mock()
        connection.execute.return_value.scalar.return_value = None
        store = Mock()
        with self.assertRaises(HTTPException) as caught:
            certification.pending_applications(connection, 'former', store)
        self.assertEqual(caught.exception.status_code, 403)
        store.pending.assert_not_called()


class ReleaseTests(TestCase):
    """新发布不能改变原有分配，未定归属不猜测。"""

    def setUp(self):
        self.old = RouteAssignment('existing', 'design', 'one')
        self.new = RouteAssignment('new', 'design', 'two')
        self.assignments = (self.old, self.new)
        self.previous = PublishedLevel('design', 'one', 'mid', ('done',))
        self.latest = PublishedLevel('design', 'two', 'mid', ('extra', 'done'))
        self.levels = (self.previous, self.latest, PublishedLevel('other', 'one', 'mid', ('outside',)),
                       PublishedLevel('design', 'one', 'basic', ('intro',)))

    def test_later_publication_does_not_move_learners(self):
        """发布第三版不改变当前两人的版本和要求顺序。"""
        newer = PublishedLevel('design', 'three', 'mid', ('other',))
        for levels in (self.levels, (newer, *reversed(self.levels))):
            with self.subTest(levels=levels):
                self.assertEqual(resolve_courses('existing', 'mid', self.assignments, levels),
                                 AssignedCourses('existing', 'mid', 'one', ('done',)))
                self.assertEqual(resolve_courses('new', 'mid', self.assignments, levels),
                                 AssignedCourses('new', 'mid', 'two', ('extra', 'done')))
                self.assertEqual(resolve_courses('existing', 'basic', self.assignments, levels),
                                 AssignedCourses('existing', 'basic', 'one', ('intro',)))

    def test_guides_are_bound_to_one_release_and_level(self):
        """只返回同版资料，卓越指标可读但不能据此开放申请。"""
        guide = certification.LevelGuide.from_snapshot(dict(requirements=['试行要求'], source='示例版',
            metrics=[dict(name='第一项', description='演示')], provisional=True))
        published = (PublishedLevel('design', 'one', 'top', ('done',), guide),
                     PublishedLevel('design', 'two', 'top', ('done',)),
                     PublishedLevel('other', 'two', 'top', ('done',), guide))
        snapshot = certification.RouteSnapshot(self.assignments, published, {})
        connection = Mock()
        connection.execute.return_value.mappings.return_value.all.return_value = [
            dict(course_id='done', account_completed=True, account_finished_at=None)]
        result = certification.eligibility_snapshot(connection, 'existing', snapshot, 'top').levels[0]
        self.assertTrue(result.qualified)
        self.assertFalse(result.applicationScope)
        self.assertTrue(result.guide.provisional)
        self.assertEqual(result.guide.metrics[0].name, '第一项')
        for account in ('new', 'unassigned'):
            self.assertIsNone(certification.eligibility_snapshot(connection, account, snapshot, 'top').levels[0].guide)

    def test_incomplete_guide_preserves_course_checks(self):
        """缺出处、空要求和不明确的资料标记均不作成文要求展示。"""
        sample = dict(requirements=['要求'], source='版本', metrics=[], provisional=False)
        for change in [dict(source=' '), dict(requirements=[]), dict(requirements=['\n']),
                       dict(metrics=[dict(name='', description='说明')]), dict(provisional='false')]:
            with self.subTest(change=change):
                self.assertIsNone(certification.LevelGuide.from_snapshot({**sample, **change}))

    def test_read_once_across_levels_and_keep_missing_requirements(self):
        """同一快照只查一次完成位，缺课程名或个人记录时保留清单。"""
        connection = Mock()
        connection.execute.return_value.mappings.return_value.all.return_value = [
            dict(course_id='done', account_completed=True, account_finished_at=None),
        ]
        snapshot = certification.RouteSnapshot(self.assignments, self.levels, {'done': '示例课'})
        result = certification.eligibility_snapshot(connection, 'existing', snapshot, None)
        self.assertEqual([item.qualified for item in result.levels], [None, True, None, None])
        self.assertEqual([item.applicationScope for item in result.levels], [True, True, False, False])
        self.assertIsNone(result.levels[0].courses[0].name)
        self.assertEqual(result.levels[1].courses[0].name, '示例课')
        connection.execute.assert_called_once()
        self.assertEqual(connection.execute.call_args.args[1], {'aid': 'existing'})

    def test_missing_provider_does_not_guess_and_failure_is_retryable(self):
        """区分没有在读适配与存储读取失败。"""
        request = Mock(query_params=QueryParams())
        request.app.state.route_snapshot = None
        with patch.object(certification, 'current_account', return_value='existing'), \
                patch.object(certification.accounts, 'engine_for', side_effect=sa.exc.SQLAlchemyError()):
            response = Response()
            result = certification.read_eligibility(request, response)
            self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertEqual([item.qualified for item in result.levels], [None] * 4)
            self.assertTrue(all(not item.courses for item in result.levels))
            request.app.state.route_snapshot = Mock()
            with self.assertRaises(HTTPException) as caught:
                certification.read_eligibility(request, response)
            self.assertEqual(caught.exception.status_code, 503)

    def test_unknown_or_conflicting_assignment_never_chooses_a_release(self):
        """不按时间、排列顺序或同名版本选择路线。"""
        candidates = ((), (self.new,), (self.old, self.old), (self.old, RouteAssignment('existing', 'other', 'one')),
                      (RouteAssignment('existing', 'design', None),), (RouteAssignment('existing', '', 'one'),),
                      (RouteAssignment('existing', 'design', ' '),))
        for assignments in candidates:
            with self.subTest(assignments=assignments):
                self.assertIsNone(resolve_courses('existing', 'mid', assignments, self.levels))

    def test_minister_authorization_rechecks_current_account_role(self):
        """部长初审以账号 roles 中的正式 mgmt 标签为准，并在写入时锁定账号行。"""
        connection = Mock()
        connection.execute.return_value.scalar.return_value = True

        certification._require_minister(connection, 'minister', lock=True)

        statement, parameters = connection.execute.call_args.args
        self.assertIn(certification.role_match_sql('roles', 'department_head'), str(statement))
        self.assertIn('for share', str(statement).lower())
        self.assertEqual(parameters, {'manager': 'minister'})

    def test_missing_or_ambiguous_snapshot_does_not_fall_back(self):
        """快照缺失、冲突或课程目录损坏时不提供可用清单。"""
        for levels in (self.levels[1:], (*self.levels, self.previous), (),
                       (PublishedLevel('design', 'one', 'mid', ()),),
                       (PublishedLevel('design', 'one', 'mid', ('first', 'first')),)):
            with self.subTest(levels=levels):
                self.assertIsNone(resolve_courses('existing', 'mid', self.assignments, levels))
