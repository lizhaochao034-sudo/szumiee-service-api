"""定义课程阶段、工程师认定等级和培养服务平台账号角色。

保留现有接口及字段表取值；模块末尾的职位和页面展示档位仅为
2026-12-01 会议草案，不作为接口、数据库字段或授权规则。
"""

from enum import Enum, unique
from types import MappingProxyType


# 课程阶段：沿用现有学习进度接口的分组值，不约束课程库取值。
@unique
class CourseStage(str, Enum):
    """表示学习进度接口中的课程分组。"""

    BASIC = "basic"
    MID = "mid"
    HIGH = "high"
    TOP = "top"


COURSE_STAGE_LABELS = MappingProxyType({
    CourseStage.BASIC: "初阶",
    CourseStage.MID: "中阶",
    CourseStage.HIGH: "高阶",
    CourseStage.TOP: "卓越",
})


# 工程师等级：认定的是人，而不是课程；取值沿用 certification 字段表。
@unique
class EngineerLevel(str, Enum):
    """表示工程师等级认定的申请或授予等级。"""

    BASIC = "初阶"
    MID = "中阶"
    HIGH = "高阶"
    TOP = "卓越"


# 账号角色：保留现有 roles 数组的成员值，不改变当前角色选取方式。
@unique
class AccountRole(str, Enum):
    """表示培养服务平台账号可拥有的一种角色。"""

    STUDENT = "student"
    TEACHING_ASSISTANT = "ta"
    DEPARTMENT_MANAGER = "mgmt"


# 会议草案：保留讨论过的身份／职务称呼，不补造后台的机器值。
@unique
class MeetingPositionDraft(str, Enum):
    """记录会议提到的身份和职位名称，不等同于账号角色。"""

    STUDENT = "学员"
    TEACHING_ASSISTANT = "助教"
    LECTURER = "讲师"
    DEPARTMENT_HEAD = "部长"
    CAMP_STUDENT = "卓工营学员"
    CAMP_TEACHING_ASSISTANT = "卓工营助教"
    CAMP_GROUP_LEADER = "卓工营组长"


# N30：档位名称沿用本地草稿，表示基础界面和附加功能，不是权限继承。
# 兼任时的档位选择与卓工营助教如何归组待确认，不在此处指定默认值。
MEETING_DISPLAY_TIER_DRAFT = MappingProxyType({
    "nonpriority": (
        MeetingPositionDraft.STUDENT,
        MeetingPositionDraft.LECTURER,
        MeetingPositionDraft.CAMP_STUDENT,
        MeetingPositionDraft.CAMP_GROUP_LEADER,
    ),
    "midprio": (MeetingPositionDraft.TEACHING_ASSISTANT,),
    "highprio": (MeetingPositionDraft.DEPARTMENT_HEAD,),
})