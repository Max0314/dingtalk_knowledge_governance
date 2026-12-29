"""Versioned, deterministic scoring for the R&D document-review pilot."""
from dataclasses import dataclass
from decimal import Decimal
import re

VERSION = "RD-1.0"
SAMPLE_VERSION = "RD-S3.0"
HELD_SCORE_VERSIONS = ("RD-S2.0", SAMPLE_VERSION)
UPLOAD_MONTH_VERSIONS = ("RD-S1.0", *HELD_SCORE_VERSIONS)
SAMPLE_TRIGGER = "rd_month_sample"
WEIGHTS = (20, 15, 20, 15, 10, 10, 5, 5)
CLARITY = ("结构按用途组织，关键信息易定位", "术语、对象、单位和表述一致可理解")
STATES = {"met": 2, "partial": 1, "missing": 0}
REASONS = frozenset({"supported", "incomplete", "missing", "conflicting", "inapplicable"})
CRITICAL_STATES = {"present", "missing", "conflicting", "not_applicable"}


@dataclass(frozen=True)
class Rubric:
    tier: str
    checks: tuple[str, ...]
    critical: str = ""


RUBRICS = {
    "规范制度": Rubric("A", ("目的、范围和对象", "职责、约束和例外", "判定条件和执行要求", "例外处理及责任人", "版本、生效日期、责任部门", "条款或上位依据"), "适用边界、必执行条款或冲突条款"),
    "操作手册": Rubric("A", ("环境和前置条件", "输入、权限和预期结果", "可执行的正文步骤", "异常处置、结果检查或回退", "适用版本和维护者", "验证依据、示例或操作入口"), "高风险步骤的结果检查或恢复条件"),
    "需求规格": Rubric("A", ("目标、范围和排除项", "角色、场景和约束", "可验证验收标准", "关键边界、异常及依赖", "需求标识、版本或变更", "来源、决策或验收依据"), "核心需求的可判定验收条件"),
    "方案设计": Rubric("B", ("背景、目标和边界", "架构或选型理由", "步骤、协作和接口", "风险、验证及必要回退", "版本和维护者", "决策、实验或约束依据"), "核心方案的验证方法或可执行路径"),
    "接口与数据契约": Rubric("B", ("范围、调用方和鉴权", "字段、单位、空值与约束", "请求响应示例和错误语义", "版本兼容与迁移行为", "契约版本、提供方和变更", "来源定义或可复核样例"), "关键字段语义、失败行为或兼容边界"),
    "部署变更与回滚": Rubric("B", ("环境、版本、影响和前置条件", "执行角色和窗口", "变更步骤及上线检查", "回滚条件、动作与验收", "变更单、制品或基线版本", "验证记录或关联监控"), "生产变更的回滚条件、动作或验收"),
    "测试用例": Rubric("B", ("目标、场景和数据", "环境和前置条件", "可复现测试步骤和输入", "预期结果及判定", "对应需求或缺陷标识", "适用版本和数据来源"), "核心场景的步骤或预期结果"),
    "培训资料": Rubric("B", ("受众、目标和前置知识", "覆盖范围和术语", "可跟做的示例或演示", "练习、答案或效果检查", "版本和适用范围", "示例出处或参考"), "关键演示的可复核性与一致性"),
    "故障复盘": Rubric("B", ("事件、影响和时间线", "处置与恢复结论", "根因或待证假设的验证方法", "防复发行动和责任期限", "工单及事件证据位置", "验证记录或指标"), "根因证据或重大行动责任人"),
    "其他工程知识": Rubric("B", ("用途和受众", "适用边界与核心信息", "复用方法和示例", "验证、注意点或限制", "维护者和版本", "可定位出处或证据"), "使用或验证路径"),
    "测试报告": Rubric("C", ("范围、环境和对象版本", "结果与遗留风险", "结果与用例或范围对照", "失败、限制与复验", "批次、时间及责任", "结果数据或证据"), "通过结论的测试范围和依据"),
    "会议纪要": Rubric("C", ("议题与讨论范围", "决议或未决事项", "可执行行动", "责任人和期限", "日期及记录来源", "材料或决定位置"), "已决定行动的责任人和期限"),
    "数据报告": Rubric("C", ("指标、范围和周期", "结论与限制", "口径、单位与样本", "关键数字可复核", "数据来源与版本", "查询、原记录或计算证据"), "结论可核对数据和关键一致性"),
    "汇报总结": Rubric("C", ("周期、范围和目标", "进展、结果及问题", "进度及差异证据", "行动或完成结论", "日期和责任信息", "任务、数据或工作成果"), "重大进度或风险的证据"),
    "通知公告": Rubric("C", ("对象、事项及生效时间", "影响或有效期", "须做的事或无需行动", "执行时间、反馈或咨询方式", "发布主体与版本", "原决定或受控入口"), "有执行要求时的对象、时点与动作"),
    "问题记录": Rubric("C", ("现象、范围及环境", "状态、影响或优先级", "复现或核实路径", "处置和下一步责任", "问题标识和时间", "相关记录或证据"), "需处理问题的定位信息"),
    "数据台账与原始明细": Rubric("D", ()),
    "合同法务": Rubric("D", ()),
    "外部参考与原始附件": Rubric("D", ()),
}

DEFAULT_HINTS = (
    ("合同法务", r"合同|保密协议|采购协议|法务|授权书|劳动协议"),
    ("数据台账与原始明细", r"台账|BOM|物料清单|登记表|原始明细"),
    ("外部参考与原始附件", r"外部参考|原始附件|外部资料|仅供参考"),
    ("接口与数据契约", r"接口协议|接口说明|接口定义|接口契约|数据契约|API[ _-]*(设计|说明|文档|规范)"),
    ("部署变更与回滚", r"(?:部署|上线|发布|变更).{0,8}(?:方案|手册|回滚|回退|步骤)|回滚方案"),
    ("故障复盘", r"故障复盘|事故复盘|故障分析报告"),
    ("测试用例", r"测试用例|验收用例"),
    ("测试报告", r"测试报告|验证报告|测试结果"),
    ("需求规格", r"需求规格|需求说明书|需求文档|\bPRD\b|\bSRS\b"),
    ("规范制度", r"管理制度|管理办法|管理规范|技术标准|操作规程"),
    ("操作手册", r"操作手册|作业指导书|使用手册|使用指南|\bSOP\b"),
    ("培训资料", r"培训资料|培训课件|培训教程"),
    ("方案设计", r"技术方案|设计方案|架构设计|详细设计|概要设计|设计说明书"),
    ("会议纪要", r"会议纪要|会议记录"),
    ("数据报告", r"统计报告|数据报告|数据分析报告"),
    ("汇报总结", r"工作总结|汇报总结|周报|月报"),
    ("通知公告", r"通知公告|发布公告|变更公告"),
    ("问题记录", r"问题记录|缺陷记录|问题跟踪"),
)
HINTS = tuple((genre, re.compile(pattern, re.I)) for genre, pattern in DEFAULT_HINTS)
RESTRICTED = re.compile(r"草稿|内部绝密|机密|敏感|仅限|未定稿|WIP|DRAFT|身份证|工资|薪酬|密钥|凭据", re.I)


def metadata_hint(name: str, path: str) -> str:
    """Opt-in candidates only. A file name never overrides a restricted directory."""
    if RESTRICTED.search(name) or RESTRICTED.search(path):
        return ""
    # Explicit storage/registry categories win before considering a document name.
    for genre, pattern in HINTS[:3]:
        if pattern.search(name) or pattern.search(path):
            return genre
    matches = {genre for genre, pattern in HINTS[3:] if pattern.search(name)}
    if "部署变更与回滚" in matches:
        matches.discard("操作手册")
        matches.discard("方案设计")
    return next(iter(matches)) if len(matches) == 1 else ""


def fixed_checks(genre: str) -> tuple[str, ...]:
    return RUBRICS[genre].checks + CLARITY


def score(genre: str, values: list, critical: str, *, max_position: int = 100000) -> dict:
    rubric = RUBRICS.get(genre)
    if not rubric or rubric.tier == "D" or critical not in CRITICAL_STATES or len(values) != len(WEIGHTS):
        raise ValueError("invalid_review_schema")
    result = []
    for value, weight in zip(values, WEIGHTS, strict=True):
        if not isinstance(value, list) or len(value) != 3:
            raise ValueError("invalid_check_schema")
        status, reason, position = value
        if (not isinstance(status, str) or status not in STATES or not isinstance(reason, str) or reason not in REASONS
                or type(position) is not int or not 0 <= position <= max_position):
            raise ValueError("invalid_check_value")
        if (status in {"met", "partial"} and position == 0) or (status == "met" and reason not in {"supported", "inapplicable"}):
            raise ValueError("invalid_check_evidence")
        points = Decimal(weight * STATES[status]) / 2
        result.append([status, reason, position, float(points)])
    total = sum(row[3] for row in result)
    return {"genre": genre, "tier": rubric.tier, "score": total, "checks": result, "critical": critical,
            "suggestion": "manual_review" if critical in {"missing", "conflicting"} else "pass" if total >= 70 else "return"}
