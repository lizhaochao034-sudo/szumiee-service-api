"""学习进度的公开响应结构，供 FastAPI 校验和生成前端调用代码。"""

from datetime import date as CalendarDate, datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.api.report_time import ReportPeriod


class Task(BaseModel):
    id: str
    name: str
    description: str
    requirement: Literal['required', 'optional'] | None
    done: bool


class Section(BaseModel):
    id: str
    name: str
    topic: str
    tasks: list[Task]


class ProgressSummary(BaseModel):
    id: str
    progressPercent: int = Field(ge=0, le=100)


class Chapter(ProgressSummary):
    """全部与必做分开计数，completed 仍表示全部任务完成。"""

    name: str
    version: int = Field(ge=0)
    sections: list[Section]
    completedTasks: int
    totalTasks: int
    completedRequiredTasks: int
    totalRequiredTasks: int
    completed: bool


class Resource(BaseModel):
    name: str
    url: str
    code: str


class ReportSchedule(BaseModel):
    date: CalendarDate
    period: ReportPeriod | None = None
    batchName: str
    assistantName: str | None


class ReportRejection(BaseModel):
    """本次现场已判未通过，历史数据缺少原因时仍保留该结论。"""

    reason: str | None = Field(description='现场不通过的原因，历史记录未填写时为空')


class Homework(BaseModel):
    accountId: str = Field(description='本次学习进度查询的本人账号，用于丢弃换号前的异步结果')
    assignmentId: str
    submissionId: str | None = Field(description='本人选课当前关联的同一作业正式申请，无当前引用时为空')
    resubmitFrom: str | None = Field(default=None, description='具备重提适配时的本人当前退回申请编号')
    reportPassed: bool = Field(description='本人当前作业申请已有正式的现场通过结论')
    reportRejection: ReportRejection | None = Field(description='本人当前申请的现场未过记录，其他情况为空')
    name: str
    status: str
    url: str
    reviewComment: str | None = Field(default=None, description='本人当前申请的材料审核意见，未填写时为空')
    schedule: ReportSchedule | None = Field(default=None, description='本人当次申请已发布的汇报安排')


class CourseSummary(ProgressSummary):
    requiredTasksLocked: bool | None = Field(description='本人等级申请涉及的必做是否锁定，未接入申请来源时为空')
    courseCompleted: bool | None = Field(description='本人账号中对应课程的完成状态，记录缺失或不唯一时为空')
    courseFinishedAt: datetime | None = Field(description='本人账号记录的课程完成时间，未完成或未记录时间时为空')


class Course(CourseSummary):
    name: str
    teacher: str
    ta: str
    resources: list[Resource]
    homework: Homework | None = None
    chapters: list[Chapter]


class Level(ProgressSummary):
    name: str
    locked: bool
    courses: list[Course]


class Progress(BaseModel):
    draftScope: str = Field(min_length=1, description='本人草稿分区，用于识别换号前的编辑上下文')
    levels: list[Level]


class UpdatedProgress(BaseModel):
    chapter: Chapter
    course: CourseSummary
    level: ProgressSummary


class ProgressError(BaseModel):
    detail: str


class InvalidProgress(BaseModel):
    detail: str | list[dict]
