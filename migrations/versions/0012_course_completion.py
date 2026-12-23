"""按必做学习任务与大作业现场汇报派生账号课程完成结论。

课程完成必须同时满足：
1. 至少有一项必做任务，且所有必做任务均已完成；选做任务不参与判断；
2. 课程配置了大作业时，每份大作业都已有本人现场汇报通过的记录；没有大作业的课程不要求汇报。

学习者显式完成的课程（如教师确认免修）保持完成，不因缺少任务或汇报记录被覆盖。
完成时间优先保留显式记录，否则取必做任务最后完成时间及通过汇报时间中较晚的一项。
"""

import os
import re

from alembic import op

revision = "0012_course_completion"
down_revision = "0011_report_batch_catalog"
branch_labels = None
depends_on = None


def _schema() -> str:
    """读取并校验业务模式名，防止标识符插值越界。"""
    schema = os.environ.get("BUSINESS_SCHEMA", "zg")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
        raise ValueError("BUSINESS_SCHEMA 只能包含标准 SQL 标识符字符")
    return schema


def _previous_learning_function(schema: str) -> str:
    """恢复升级前的课程完成派生函数，供结构回退使用。"""
    return f"""
CREATE OR REPLACE FUNCTION {schema}.account_learning_record(aid text, route text)
 RETURNS {schema}.acct_learning
 LANGUAGE sql
 STABLE
 SET search_path TO 'pg_catalog', '{schema}'
AS $function$
 SELECT ROW(route,ARRAY(SELECT ROW(e.course_id,
  coalesce((SELECT bool_and(COALESCE(s.all_done,false)) FROM {schema}.chapter ch LEFT JOIN {schema}.account_chapter_state s ON
    (s.account_id,s.course_id,s.chapter_id)=(e.account_id,ch.course_id,ch.chapter_id) WHERE ch.course_id=e.course_id),e.completed),
  coalesce((SELECT jsonb_object_agg(s.chapter_id,jsonb_build_object('required',s.required,'optional',s.optional)) FROM {schema}.account_chapter_state s
    WHERE s.account_id=aid AND s.course_id=e.course_id AND s.classified),'{{}}'::jsonb),
  sub.assignment_id,e.started_at,e.finished_at)::{schema}.acct_learning_course FROM {schema}.enrollment_data e LEFT JOIN {schema}.submission sub ON sub.submission_id=e.submission_id
  WHERE e.account_id=aid ORDER BY e.course_id))::{schema}.acct_learning
$function$
"""


def _learning_function(schema: str) -> str:
    """生成按学习与汇报事实计算完成结论的账号派生函数。"""
    return f"""
CREATE OR REPLACE FUNCTION {schema}.account_learning_record(aid text, route text)
 RETURNS {schema}.acct_learning
 LANGUAGE sql
 STABLE
 SET search_path TO 'pg_catalog', '{schema}'
AS $function$
WITH facts AS (
 SELECT e.account_id, e.course_id, e.completed AS explicit_completed, e.submission_id,
        sub.assignment_id, e.started_at, e.finished_at,
        (SELECT count(*) FROM {schema}.task t
          WHERE t.course_id=e.course_id AND t.requirement='required') AS required_total,
        (SELECT bool_and(COALESCE(p.done,false))
           FROM {schema}.task t LEFT JOIN {schema}.task_progress p
             ON p.account_id=e.account_id AND p.course_id=t.course_id
            AND p.chapter_id=t.chapter_id AND p.task_id=t.task_id
          WHERE t.course_id=e.course_id AND t.requirement='required') AS required_done,
        (SELECT max(p.updated_at)
           FROM {schema}.task t JOIN {schema}.task_progress p
             ON p.account_id=e.account_id AND p.course_id=t.course_id
            AND p.chapter_id=t.chapter_id AND p.task_id=t.task_id
          WHERE t.course_id=e.course_id AND t.requirement='required' AND p.done) AS required_done_at,
        EXISTS (SELECT 1 FROM {schema}.assignment a WHERE a.course_id=e.course_id) AS has_assignment,
        NOT EXISTS (
          SELECT 1 FROM {schema}.assignment a
           WHERE a.course_id=e.course_id AND NOT EXISTS (
             SELECT 1 FROM {schema}.presentation_result pr
             JOIN {schema}.submission s ON s.submission_id=pr.submission_id
              WHERE s.student_account_id=e.account_id AND s.course_id=e.course_id
                AND s.assignment_id=a.assignment_id AND pr.result IN ('pass','通过')
           )
        ) AS reports_passed,
        (SELECT max(pr.completed_at)
           FROM {schema}.presentation_result pr JOIN {schema}.submission s ON s.submission_id=pr.submission_id
          WHERE s.student_account_id=e.account_id AND s.course_id=e.course_id
            AND pr.result IN ('pass','通过')) AS report_passed_at
 FROM {schema}.enrollment_data e
 LEFT JOIN {schema}.submission sub ON sub.submission_id=e.submission_id
 WHERE e.account_id=aid
), evaluated AS (
 SELECT f.*,
        (f.explicit_completed IS TRUE OR
         (f.required_total > 0 AND COALESCE(f.required_done,false) AND f.reports_passed)) AS is_completed
 FROM facts f
)
SELECT ROW(route,ARRAY(
 SELECT ROW(e.course_id,e.is_completed,
  COALESCE((SELECT jsonb_object_agg(s.chapter_id,jsonb_build_object('required',s.required,'optional',s.optional))
    FROM {schema}.account_chapter_state s
    WHERE s.account_id=aid AND s.course_id=e.course_id AND s.classified),'{{}}'::jsonb),
  e.assignment_id,e.started_at,
  CASE WHEN e.explicit_completed IS TRUE THEN e.finished_at
       WHEN e.is_completed AND e.has_assignment THEN GREATEST(e.required_done_at,e.report_passed_at)
       WHEN e.is_completed THEN e.required_done_at
       ELSE NULL END)::{schema}.acct_learning_course
 FROM evaluated e ORDER BY e.course_id
))::{schema}.acct_learning
$function$
"""


def _completion_trigger_function(schema: str) -> str:
    """生成汇报结果或作业配置变化后的账号刷新触发器函数。"""
    return f"""
CREATE OR REPLACE FUNCTION {schema}.refresh_course_completion_from_evidence()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO pg_catalog, {schema}, pg_temp
AS $function$
DECLARE ids text[]; oldrow jsonb; newrow jsonb;
BEGIN
 IF TG_OP<>'INSERT' THEN oldrow:=to_jsonb(OLD); END IF;
 IF TG_OP<>'DELETE' THEN newrow:=to_jsonb(NEW); END IF;
 IF TG_TABLE_NAME='presentation_result' THEN
  SELECT array_agg(DISTINCT s.student_account_id) INTO ids
    FROM {schema}.submission s
   WHERE s.submission_id=ANY(ARRAY[oldrow->>'submission_id',newrow->>'submission_id']);
 ELSIF TG_TABLE_NAME='assignment' THEN
  SELECT array_agg(DISTINCT e.account_id) INTO ids
    FROM {schema}.enrollment_data e
   WHERE e.course_id=ANY(ARRAY[oldrow->>'course_id',newrow->>'course_id']);
 END IF;
 IF ids IS NOT NULL THEN
  PERFORM 1 FROM {schema}.account a WHERE a.account_id=ANY(ids) ORDER BY a.account_id FOR UPDATE;
  UPDATE {schema}.account SET "职务"="职务" WHERE account_id=ANY(ids);
 END IF;
 RETURN NULL;
END;
$function$;
DROP TRIGGER IF EXISTS refresh_course_completion_from_evidence ON {schema}.presentation_result;
CREATE TRIGGER refresh_course_completion_from_evidence
 AFTER INSERT OR UPDATE OR DELETE ON {schema}.presentation_result
 FOR EACH ROW EXECUTE FUNCTION {schema}.refresh_course_completion_from_evidence();
DROP TRIGGER IF EXISTS refresh_course_completion_from_evidence ON {schema}.assignment;
CREATE TRIGGER refresh_course_completion_from_evidence
 AFTER INSERT OR UPDATE OR DELETE ON {schema}.assignment
 FOR EACH ROW EXECUTE FUNCTION {schema}.refresh_course_completion_from_evidence();
"""


def upgrade_sql(schema: str) -> list[str]:
    """返回升级语句：替换派生、安装刷新触发器并回填现有账号。"""
    return [
        _learning_function(schema),
        _completion_trigger_function(schema),
        f'UPDATE {schema}.account SET "职务"="职务"',
    ]


def downgrade_sql(schema: str) -> list[str]:
    """返回回退语句：移除新增触发器并恢复旧的课程完成派生。"""
    return [
        f"DROP TRIGGER IF EXISTS refresh_course_completion_from_evidence ON {schema}.assignment",
        f"DROP TRIGGER IF EXISTS refresh_course_completion_from_evidence ON {schema}.presentation_result",
        f"DROP FUNCTION IF EXISTS {schema}.refresh_course_completion_from_evidence()",
        _previous_learning_function(schema),
        f'UPDATE {schema}.account SET "职务"="职务"',
    ]


def upgrade() -> None:
    """应用统一课程完成派生规则并回填已有账号结论。"""
    for statement in upgrade_sql(_schema()):
        op.execute(statement)


def downgrade() -> None:
    """仅在结构回退时恢复旧派生，不删除任务、汇报或选课记录。"""
    for statement in downgrade_sql(_schema()):
        op.execute(statement)
