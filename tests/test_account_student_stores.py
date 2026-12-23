"""验证业务账号学生适配器的映射、范围条件和未知状态处理。"""

import unittest
from unittest.mock import MagicMock

from app.api.account_student_stores import AccountManagementStudentStore, AccountStudentStore


class AccountStudentStoreTests(unittest.TestCase):
    """用脱敏查询结果确认账号学生视图不推断缺失业务字段。"""

    def setUp(self):
        self.connection = MagicMock()
        self.connection.dialect.identifier_preparer.quote_schema.return_value = '"zg"'

    def set_rows(self, rows):
        self.connection.execute.return_value.mappings.return_value.all.return_value = rows

    def query_and_params(self):
        query, params = self.connection.execute.call_args.args
        return str(query), params

    def test_tutor_assignments_read_learning_state_for_active_scope(self):
        self.set_rows([{
            'id': 'course-1', 'name': '基础课程', 'level': 'basic', 'completed': False,
            'active': True, 'chapter': '第 3 章 分支与循环', 'updated_at': '2026-12-20T01:26:46+08:00', 'status': '正常',
            'student_id': 'student-1', 'student_name': '样本学员',
        }])

        rows = AccountStudentStore().assignments(self.connection, 'tutor-1', None)

        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].active)
        self.assertEqual(rows[0].chapter, '第 3 章 分支与循环')
        self.assertEqual(rows[0].updated_at.isoformat(), '2026-12-20T01:26:46+08:00')
        self.assertEqual(rows[0].status, '正常')
        query, params = self.query_and_params()
        self.assertIn('current_tutors', query)
        self.assertIn('e.course_id = ct.course_id', query)
        self.assertIn('current_chapter.name as chapter', query)
        self.assertIn('max(progress.updated_at)', query)
        self.assertIn("case when completion.completed is not null then '正常' end as status", query)
        self.assertEqual(params, {'tutor_id': 'tutor-1'})

        AccountStudentStore().assignments(self.connection, 'tutor-1', 'student-2')
        query, params = self.query_and_params()
        self.assertIn('and e.account_id = :student_id', query)
        self.assertEqual(params, {'tutor_id': 'tutor-1', 'student_id': 'student-2'})

    def test_tutor_detail_rechecks_student_course_and_counts_required_tasks(self):
        self.set_rows([{
            'id': 'chapter-1', 'name': '第一章', 'number': '1', 'total': 2, 'done': 1,
        }])

        chapters = AccountStudentStore().chapters(
            self.connection, 'tutor-1', 'student-1', 'course-1',
        )

        self.assertEqual((chapters[0].done, chapters[0].total), (1, 2))
        query, params = self.query_and_params()
        self.assertIn('current_tutors', query)
        self.assertIn("task.requirement = 'required'", query)
        self.assertIn('ct.student_account_id = :student_id', query)
        self.assertEqual(params, {
            'tutor_id': 'tutor-1', 'student_id': 'student-1', 'course_id': 'course-1',
        })

    def test_tutor_attention_counts_are_distinct_people_in_current_scope(self):
        """待审核按负责关系去重，待我认定只计待初审的真实认定申请。"""
        self.connection.execute.return_value.mappings.return_value.one.return_value = {
            'pending_review': 2, 'pending_evaluation': 1, 'pending_recognition': 1,
        }
        self.assertEqual(AccountStudentStore().attention_counts(self.connection, 'tutor-1'), (2, 1, 1))
        query, params = self.query_and_params()
        self.assertIn('current_tutors', query)
        self.assertIn('count(distinct student_account_id)', query)
        self.assertIn('select distinct item.student_id', query)
        self.assertIn("item.status = 'submitted' and item.minister_at is null", query)
        self.assertIn('item.student_account_id <> :tutor_id', query)
        self.assertIn('pending_evaluation', query)
        self.assertIn('plan.presentation_ta_account_id = :tutor_id', query)
        self.assertEqual(params['tutor_id'], 'tutor-1')
        self.assertIn('review', params['review_statuses'])

    def test_tutor_attention_counts_reject_negative_results(self):
        """异常计数不冒充为零或有效人数。"""
        for row in ({'pending_review': -1, 'pending_evaluation': 0, 'pending_recognition': 0},
                    {'pending_review': 0, 'pending_evaluation': -1, 'pending_recognition': 0},
                    {'pending_review': 0, 'pending_evaluation': 0, 'pending_recognition': -1},
                    {'pending_review': None, 'pending_evaluation': 0, 'pending_recognition': 0}):
            with self.subTest(row=row):
                self.connection.execute.return_value.mappings.return_value.one.return_value = row
                with self.assertRaises(Exception) as error:
                    AccountStudentStore().attention_counts(self.connection, 'tutor-1')
                self.assertEqual(getattr(error.exception, 'status_code', None), 503)

    def test_management_range_reads_realtime_activity_and_explicit_completion(self):
        self.set_rows([
            {'student_id': 'a', 'student_name': '甲', 'course_id': 'c1',
             'course_name': '初阶课程', 'level': '初阶', 'completed': True,
             'has_activity': False, 'duties': ['学员']},
            {'student_id': 'b', 'student_name': '乙', 'course_id': 'c1',
             'course_name': '初阶课程', 'level': 'basic', 'completed': False,
             'has_activity': False, 'duties': ['学员']},
            {'student_id': 'b2', 'student_name': '习', 'course_id': 'c1',
             'course_name': '初阶课程', 'level': 'basic', 'completed': False,
             'has_activity': True, 'duties': ['学员']},
            {'student_id': 'c', 'student_name': '丙', 'course_id': 'other',
             'course_name': '未映射课程', 'level': 'unknown', 'completed': None,
             'has_activity': True, 'duties': ['学员']},
        ])

        store = AccountManagementStudentStore()
        rows = store.assignments(self.connection, 'manager-1')

        self.assertEqual([row.state for row in rows], ['已完成', '未开始', '在学', '待核对'])
        self.assertEqual([row.phase for row in rows], ['basic', 'basic', 'basic', None])
        query, params = self.query_and_params()
        self.assertNotIn('current_staff_scope', query)
        self.assertIn('from "zg".enrollment e', query)
        self.assertIn('from "zg".task_progress progress', query)
        self.assertIn('from "zg".account_term term', query)
        self.assertIn('term.ended_at is null', query)
        self.assertNotIn('css.', query)
        self.assertEqual(params, {})

    def test_management_attention_keeps_risk_and_activity_unknown(self):
        self.set_rows([
            {'student_id': 'a', 'student_name': '甲', 'course_id': 'c1',
             'course_name': '课程一', 'level': 'basic', 'completed': False},
            {'student_id': 'a', 'student_name': '甲', 'course_id': 'c2',
             'course_name': '课程二', 'level': 'mid', 'completed': True},
        ])

        rows = AccountManagementStudentStore().attention(self.connection, 'manager-1')

        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].status)
        self.assertIsNone(rows[0].updatedAt)
        self.assertEqual(rows[0].studyStatus, '待核对')
        self.assertEqual(rows[0].studyingCourses, [])

    def test_management_matrix_preserves_database_names_and_phase(self):
        self.set_rows([{
            'student_id': 'student-1', 'student_name': '样本学员',
            'course_id': 'course-1', 'course_name': '初阶课程',
            'level': '初阶', 'completed': True,
            'has_activity': True, 'duties': ['学员', '助教'],
        }])

        rows = AccountManagementStudentStore().matrix(self.connection, 'manager-1')

        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].studentName, rows[0].courseName), ('样本学员', '初阶课程'))
        self.assertEqual((rows[0].phase, rows[0].state), ('basic', '已完成'))
        self.assertEqual((rows[0].status, rows[0].duties), ('正常', ['学员', '助教']))
        query, params = self.query_and_params()
        self.assertNotIn('current_staff_scope', query)
        self.assertIn('from "zg".enrollment e', query)
        self.assertIn('from "zg".task_progress progress', query)
        self.assertIn('from "zg".account_term term', query)
        self.assertEqual(params, {})

    def test_management_matrix_uses_student_role_fallback_and_marks_missing_source(self):
        self.set_rows([
            {'student_id': 'a', 'student_name': '甲', 'course_id': 'c1',
             'course_name': '课程一', 'level': 'basic', 'completed': False,
             'has_activity': True, 'duties': []},
            {'student_id': 'b', 'student_name': '乙', 'course_id': 'c1',
             'course_name': '课程一', 'level': 'basic', 'completed': None,
             'has_activity': True, 'duties': ['助教']},
        ])

        rows = AccountManagementStudentStore().matrix(self.connection, 'manager-1')

        self.assertEqual([(row.status, row.duties) for row in rows],
                         [('正常', ['学员']), ('待核对', ['助教'])])

    def test_management_homework_uses_current_scope_and_left_joins(self):
        row = {
            'scopeStudentId': 'student-1', 'scopeCourseId': 'course-1',
            'studentId': 'student-1', 'studentName': '样本学员',
            'submissionId': 'submission-1', 'courseId': 'course-1',
            'courseName': '初阶课程', 'assignmentName': '课程大作业',
            'submittedAt': None, 'submissionStatus': 'draft',
            'materialReviewResult': None, 'presentationResult': None,
            'schedulePublished': False, 'reportDate': None,
            'requiredTaskCount': 2, 'completedRequiredTaskCount': 1,
        }
        self.set_rows([row])

        rows = AccountManagementStudentStore().homework_status(self.connection, 'manager-1')

        self.assertEqual(rows, [row])
        query, params = self.query_and_params()
        self.assertIn('e.submission_id is not null', query)
        self.assertIn('left join "zg".submission item on item.submission_id = e.submission_id', query)
        self.assertIn('left join "zg".material_review decision', query)
        self.assertIn('left join "zg".presentation_schedule schedule', query)
        self.assertIn('left join "zg".presentation_result outcome', query)
        self.assertNotIn('current_staff_scope', query)
        self.assertIn('from "zg".enrollment e', query)
        self.assertNotIn('css.', query)
        self.assertIn("count(distinct (task.chapter_id, task.task_id))", query)
        self.assertIn("task.requirement = 'required'", query)
        self.assertIn("at time zone 'Asia/Shanghai'", query)
        self.assertEqual(params, {})
