"""从业务库当前职责、选课与课程目录读取助教和部长学生视图。"""

import sqlalchemy as sa

from app.api.learning import LEVEL_ALIASES
from app.api.mgmt_students import (
    ManagementAttentionSource,
    ManagementCourseAssignment,
    ManagementMatrixAssignment,
)
from app.api.students import AssignmentRow, ChapterCounts, _unavailable
from app.api.homework_status import homework_status_values
from app.api.report_time import local_report_period
from app.api.students import WorkbenchReportRow
from app.core.accounts import BUSINESS_SCHEMA


_ACCOUNT_COMPLETION = """
    left join lateral (
        select case when count(*) = 1 then bool_or(entry.completed) end as completed
        from unnest((member.learning).courses) as entry
        where entry.course_id = c.course_id
    ) completion on true
"""


def _qualified_schema(connection) -> str:
    """按当前数据库方言安全引用业务 schema 名。"""
    return connection.dialect.identifier_preparer.quote_schema(BUSINESS_SCHEMA)


class AccountStudentStore:
    """按助教当前同课程分配读取学员课程和必做章节统计。"""

    attention_source = 'database'

    def assignments(self, connection, tutor: str, student: str | None) -> list[AssignmentRow]:
        """读取本人负责课程的学员；没有位置与风险来源时保留未知。"""
        schema = _qualified_schema(connection)
        student_filter = ''
        params = {'tutor_id': tutor}
        if student is not None:
            student_filter = 'and e.account_id = :student_id'
            params['student_id'] = student
        rows = connection.execute(sa.text(f"""
            select c.course_id as id, c.name, c.level,
                   completion.completed,
                   case when completion.completed is true then false
                        when completion.completed is false then true end as active,
                   current_chapter.name as chapter,
                   activity.updated_at,
                   case when completion.completed is not null then '正常' end as status,
                   member.account_id as student_id,
                   coalesce((member.personal).name, '') as student_name
            from {schema}.current_tutors ct
            join {schema}.enrollment e
              on e.account_id = ct.student_account_id
             and e.course_id = ct.course_id
            join {schema}.account member on member.account_id = e.account_id
            join {schema}.course c on c.course_id = e.course_id
            {_ACCOUNT_COMPLETION}
            left join lateral (
                select max(progress.updated_at) as updated_at
                from {schema}.task_progress progress
                where progress.account_id = e.account_id and progress.course_id = e.course_id
            ) activity on true
            left join lateral (
                select candidate.name
                from {schema}.chapter candidate
                where candidate.course_id = e.course_id
                  and (exists (
                      select 1 from {schema}.task item
                      left join {schema}.task_progress progress
                        on progress.account_id = e.account_id and progress.course_id = item.course_id
                       and progress.chapter_id = item.chapter_id and progress.task_id = item.task_id
                      where item.course_id = candidate.course_id and item.chapter_id = candidate.chapter_id
                        and item.requirement = 'required' and progress.done is not true
                  ) or exists (
                      select 1 from {schema}.task_progress progress
                      where progress.account_id = e.account_id and progress.course_id = candidate.course_id
                        and progress.chapter_id = candidate.chapter_id
                  ))
                order by case when exists (
                    select 1 from {schema}.task item
                    left join {schema}.task_progress progress
                      on progress.account_id = e.account_id and progress.course_id = item.course_id
                     and progress.chapter_id = item.chapter_id and progress.task_id = item.task_id
                    where item.course_id = candidate.course_id and item.chapter_id = candidate.chapter_id
                      and item.requirement = 'required' and progress.done is not true
                ) then 0 else 1 end,
                  case when exists (
                      select 1 from {schema}.task item
                      left join {schema}.task_progress progress
                        on progress.account_id = e.account_id and progress.course_id = item.course_id
                       and progress.chapter_id = item.chapter_id and progress.task_id = item.task_id
                      where item.course_id = candidate.course_id and item.chapter_id = candidate.chapter_id
                        and item.requirement = 'required' and progress.done is not true
                  ) then candidate.pos else -candidate.pos end
                limit 1
            ) current_chapter on true
            where ct.tutor_account_id = :tutor_id
              {student_filter}
            order by member.account_id, c.name, c.course_id
        """), params).mappings().all()
        return [AssignmentRow.model_validate(row) for row in rows]

    def chapters(self, connection, tutor: str, student: str, course: str) -> list[ChapterCounts]:
        """按当前助教、学员和同课程关系读取必做完成数。"""
        schema = _qualified_schema(connection)
        rows = connection.execute(sa.text(f"""
            select chapter.chapter_id as id, chapter.name,
                   chapter.no::text as number,
                   count(distinct task.task_id) filter (
                       where task.requirement = 'required'
                   ) as total,
                   count(distinct task.task_id) filter (
                       where task.requirement = 'required' and progress.done is true
                   ) as done
            from {schema}.current_tutors ct
            join {schema}.enrollment e
              on e.account_id = ct.student_account_id
             and e.course_id = ct.course_id
            join {schema}.chapter chapter on chapter.course_id = e.course_id
            left join {schema}.task task
              on task.course_id = chapter.course_id
             and task.chapter_id = chapter.chapter_id
            left join {schema}.task_progress progress
              on progress.account_id = e.account_id
             and progress.course_id = chapter.course_id
             and progress.chapter_id = chapter.chapter_id
             and progress.task_id = task.task_id
            where ct.tutor_account_id = :tutor_id
              and ct.student_account_id = :student_id
              and ct.course_id = :course_id
            group by chapter.chapter_id, chapter.name, chapter.no, chapter.pos
            order by chapter.pos, chapter.chapter_id
        """), {'tutor_id': tutor, 'student_id': student, 'course_id': course}).mappings().all()
        return [ChapterCounts.model_validate(row) for row in rows]

    def upcoming_reports(self, connection, tutor: str, students: list[str], course: str) -> list[WorkbenchReportRow]:
        """工作台读取同一既定场次，日期与上午/下午和发布、改期保持一致。"""
        if not students:
            return []
        schema = _qualified_schema(connection)
        rows = connection.execute(sa.text(f"""
            select item.submission_id as "submissionId", item.student_account_id as "studentId",
                   (student.personal).name as "studentName", item.course_id as "courseId",
                   course.name as "courseName",
                   (plan.scheduled_at at time zone 'Asia/Shanghai')::date as date,
                   {local_report_period('plan.scheduled_at')} as period
            from {schema}.presentation_schedule plan
            join {schema}.submission item using (submission_id)
            join {schema}.course course on course.course_id = item.course_id
            join {schema}.account student on student.account_id = item.student_account_id
            where plan.published and plan.presentation_ta_account_id = :tutor
              and item.student_account_id = any(:students)
              and (cast(:course as text) is null or item.course_id = cast(:course as text))
              and item.status in ('scheduled', 'processing', '已排期')
              and exists (select 1 from {schema}.material_review decision
                          where decision.submission_id = item.submission_id
                            and decision.result in ('pass', '通过'))
              and exists (select 1 from {schema}.member_homework work
                          where work.account_id = item.student_account_id and work.course_id = item.course_id
                            and work.assignment_id = item.assignment_id and work.submission_id = item.submission_id
                            and work.publication in ('published', '已发布', 'draft', '草稿'))
              and not exists (select 1 from {schema}.presentation_result result
                              where result.submission_id = item.submission_id)
            order by date, plan.scheduled_at, item.submission_id
            limit 3
        """), {'tutor': tutor, 'students': students, 'course': course}).mappings().all()
        return [WorkbenchReportRow.model_validate(dict(row, status='scheduled')) for row in rows]

    def attention_counts(self, connection, tutor: str) -> tuple[int, int, int]:
        """统计待我材料审核、待我现场评价、待我认定的学员去重人数。"""
        schema = _qualified_schema(connection)
        row = connection.execute(sa.text(f"""
            with pending_review as (
                select item.student_account_id
                from {schema}.submission item
                join {schema}.enrollment enrollment
                  on enrollment.account_id = item.student_account_id
                 and enrollment.course_id = item.course_id
                 and enrollment.submission_id = item.submission_id
                join {schema}.current_tutors tutor
                  on tutor.student_account_id = item.student_account_id
                 and tutor.course_id = item.course_id
                 and tutor.tutor_account_id = :tutor_id
                where item.submitted_at is not null and item.student_account_id <> :tutor_id
                  and item.status = any(:review_statuses)
            ), pending_recognition as (
                select distinct item.student_id
                from {schema}.certification item
                where item.status = 'submitted' and item.minister_at is null
                  and item.student_id <> :tutor_id
                  and exists (
                      select 1 from {schema}.current_tutors tutor
                      where tutor.student_account_id = item.student_id
                        and tutor.tutor_account_id = :tutor_id
                  )
            ), pending_evaluation as (
                select item.student_account_id
                from {schema}.submission item
                where item.submitted_at is not null and item.student_account_id <> :tutor_id
                  and item.status in ('scheduled', 'processing', '已排期')
                  and exists (
                      select 1 from {schema}.enrollment enrollment
                      where enrollment.account_id = item.student_account_id and enrollment.course_id = item.course_id
                        and enrollment.submission_id = item.submission_id
                  )
                  and exists (
                      select 1 from {schema}.presentation_schedule plan
                      where plan.submission_id = item.submission_id and plan.published
                        and plan.presentation_ta_account_id = :tutor_id
                  )
                  and exists (
                      select 1 from {schema}.material_review decision
                      where decision.submission_id = item.submission_id and decision.result in ('pass', '通过')
                  )
                  and exists (
                      select 1 from {schema}.member_homework work
                      where work.account_id = item.student_account_id and work.course_id = item.course_id
                        and work.assignment_id = item.assignment_id and work.submission_id = item.submission_id
                        and work.publication in ('published', '已发布', 'draft', '草稿')
                  )
                  and not exists (
                      select 1 from {schema}.presentation_result result where result.submission_id = item.submission_id
                  )
            )
            select (select count(distinct student_account_id) from pending_review) as pending_review,
                   (select count(distinct student_account_id) from pending_evaluation) as pending_evaluation,
                   (select count(*) from pending_recognition) as pending_recognition
        """), {'tutor_id': tutor, 'review_statuses': list(homework_status_values('review'))}).mappings().one()
        try:
            review, evaluation, recognition = (int(row['pending_review']), int(row['pending_evaluation']),
                                               int(row['pending_recognition']))
        except (TypeError, ValueError):
            raise _unavailable() from None
        if review < 0 or evaluation < 0 or recognition < 0:
            raise _unavailable()
        return review, evaluation, recognition


class AccountManagementStudentStore:
    """按当前部长范围、选课及账号完成位读取学生概览和课程矩阵。"""

    attention_source = 'database'

    def _assignments(self, connection, manager_id: str) -> list[dict]:
        """读取全部选课、实时学习记录和当前任职，供部长矩阵展示。"""
        schema = _qualified_schema(connection)
        rows = connection.execute(sa.text(f"""
            select member.account_id as student_id,
                   coalesce((member.personal).name, '') as student_name,
                   c.course_id as course_id, c.name as course_name, c.level,
                   completion.completed,
                   exists (
                       select 1 from {schema}.task_progress progress
                       where progress.account_id = e.account_id
                         and progress.course_id = e.course_id
                   ) as has_activity,
                   coalesce((
                       select array_agg(term.title order by term.started_at, term.term_id)
                       from {schema}.account_term term
                       where term.account_id = e.account_id
                         and term.ended_at is null
                         and nullif(btrim(term.title), '') is not null
                   ), array[]::text[]) as duties
            from {schema}.enrollment e
            join {schema}.account member on member.account_id = e.account_id
            join {schema}.course c on c.course_id = e.course_id
            {_ACCOUNT_COMPLETION}
            order by member.account_id, c.course_id
        """), {}).mappings().all()
        return [dict(row) for row in rows]

    @staticmethod
    def _phase(level: str | None) -> str | None:
        """只把数据库中明确的课程等级映射为阶段键。"""
        return LEVEL_ALIASES.get(level) if level is not None else None

    @staticmethod
    def _state(completed: bool | None, has_activity: bool) -> str:
        """账号明确完成优先；未完成时按是否已有学习记录区分在学与未开始。"""
        if completed is True:
            return '已完成'
        if completed is False:
            return '在学' if has_activity else '未开始'
        return '待核对'

    def assignments(self, connection, manager_id: str) -> list[ManagementCourseAssignment]:
        """返回部长范围内的学员课程状态。"""
        return [ManagementCourseAssignment(
            studentId=row['student_id'], courseId=row['course_id'],
            phase=self._phase(row['level']),
            state=self._state(row['completed'], bool(row.get('has_activity'))),
        ) for row in self._assignments(connection, manager_id)]

    def matrix(self, connection, manager_id: str) -> list[ManagementMatrixAssignment]:
        """返回矩阵课程状态、当前任职及按现有口径汇总的学员状态。"""
        rows = self._assignments(connection, manager_id)
        known: dict[str, bool] = {}
        duties: dict[str, list[str]] = {}
        for row in rows:
            student_id = row['student_id']
            known[student_id] = known.get(student_id, True) and row['completed'] is not None
            titles = [title.strip() for title in (row.get('duties') or []) if title.strip()]
            current = duties.setdefault(student_id, titles or ['学员'])
            if current != (titles or ['学员']):
                raise ValueError('部长名册中的职务来源冲突')
        return [ManagementMatrixAssignment(
            studentId=row['student_id'], studentName=row['student_name'],
            courseId=row['course_id'], courseName=row['course_name'],
            phase=self._phase(row['level']),
            state=self._state(row['completed'], bool(row.get('has_activity'))),
            status='正常' if known[row['student_id']] else '待核对',
            duties=duties[row['student_id']],
        ) for row in rows]

    def attention(self, connection, manager_id: str) -> list[ManagementAttentionSource]:
        """返回真实名册中的未知关注状态，不从完成率或日期推导风险。"""
        students = {}
        for row in self._assignments(connection, manager_id):
            student_id = row['student_id']
            student_name = row['student_name']
            if student_id in students and students[student_id] != student_name:
                raise ValueError('部长名册中的学员姓名来源冲突')
            students[student_id] = student_name
        return [ManagementAttentionSource(
            studentId=student_id,
            studentName=student_name,
            status=None,
            updatedAt=None,
            studyStatus='待核对',
            studyingCourses=[],
        ) for student_id, student_name in sorted(students.items())]

    def homework_status(self, connection, manager_id: str) -> list[dict]:
        """读取部长当前名册内各课程所指向的当轮提交和办理状态。"""
        schema = _qualified_schema(connection)
        rows = connection.execute(sa.text(f"""
            select e.account_id as "scopeStudentId", e.course_id as "scopeCourseId",
                   item.student_account_id as "studentId",
                   coalesce((student.personal).name, '') as "studentName",
                   item.submission_id as "submissionId", item.course_id as "courseId",
                   course.name as "courseName", assignment.name as "assignmentName",
                   item.submitted_at as "submittedAt", item.status as "submissionStatus",
                   decision.result as "materialReviewResult",
                   outcome.result as "presentationResult",
                   coalesce(schedule.published, false) as "schedulePublished",
                   case
                       when outcome.result is not null
                           then (outcome.completed_at at time zone 'Asia/Shanghai')::date
                       when schedule.published
                           then (schedule.scheduled_at at time zone 'Asia/Shanghai')::date
                   end as "reportDate",
                   task_counts.required_count as "requiredTaskCount",
                   task_counts.completed_count as "completedRequiredTaskCount"
            from {schema}.enrollment e
            left join {schema}.submission item on item.submission_id = e.submission_id
            left join {schema}.account student on student.account_id = item.student_account_id
            left join {schema}.course course on course.course_id = item.course_id
            left join {schema}.material_review decision on decision.submission_id = item.submission_id
            left join {schema}.presentation_schedule schedule on schedule.submission_id = item.submission_id
            left join {schema}.presentation_result outcome on outcome.submission_id = item.submission_id
            left join lateral (
                select min(work.name) as name
                from {schema}.member_homework work
                where work.account_id = item.student_account_id
                  and work.course_id = item.course_id
                  and work.assignment_id = item.assignment_id
                  and work.submission_id = item.submission_id
            ) assignment on true
            left join lateral (
                select count(distinct (task.chapter_id, task.task_id)) filter (
                           where task.requirement = 'required'
                       ) as required_count,
                       count(distinct (task.chapter_id, task.task_id)) filter (
                           where task.requirement = 'required' and progress.done is true
                       ) as completed_count
                from {schema}.chapter chapter
                left join {schema}.task task
                  on task.course_id = chapter.course_id
                 and task.chapter_id = chapter.chapter_id
                left join {schema}.task_progress progress
                  on progress.account_id = e.account_id
                 and progress.course_id = chapter.course_id
                 and progress.chapter_id = chapter.chapter_id
                 and progress.task_id = task.task_id
                where chapter.course_id = e.course_id
            ) task_counts on true
            where e.submission_id is not null
            order by e.account_id, e.course_id, item.submitted_at, item.submission_id
        """), {}).mappings().all()
        return [dict(row) for row in rows]
