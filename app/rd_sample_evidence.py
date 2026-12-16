"""Local document checks for the official sample. Never persist the matched text."""
import re

from .rd_review_rubric import HINTS, RESTRICTED, metadata_hint


def excluded(*values):
    return any(RESTRICTED.search(value) or any(p.search(value) for _, p in HINTS[:3])
               for value in values if value)


# Each expression is a distinct kind of evidence. Repeated phrases count once.
SIGNALS = {
    "规范制度": ("适用范围|适用对象", "职责|责任部门", "应当|必须|不得", "施行|生效|例外"),
    "操作手册": ("操作步骤|使用步骤", "登录|点击|依次选择", "前置条件|操作环境", "常见问题|操作结果"),
    "需求规格": ("需求背景|用户故事", "功能需求|非功能需求", "验收标准|验收条件", "需求范围|业务规则"),
    "方案设计": ("设计目标|方案背景", "架构图|架构说明|模块设计", "技术选型|方案对比", "验证方案|风险分析"),
    "接口与数据契约": ("请求参数|入参", "返回字段|响应示例|出参", "错误码|状态码", "请求方式|鉴权方式"),
    "部署变更与回滚": ("变更窗口|上线时间", "部署步骤|上线步骤|变更步骤", "回滚条件|回退步骤", "上线检查|发布验证"),
    "测试用例": ("用例编号|用例名称", "前置条件|测试数据", "测试步骤|执行步骤", "预期结果|预期输出"),
    "培训资料": ("学习目标|课程目标", "授课对象|适合人群", "课堂练习|课后练习", "课程大纲|实操演示"),
    "故障复盘": ("故障时间|事件时间线", "影响范围|影响时长", "根因分析|根本原因", "防复发|改进措施"),
    "测试报告": ("测试范围|测试环境|测试版本", "通过率|全部通过|全量通过|失败数", "测试结论|测试结果|验证结论", "遗留问题|缺陷统计|复测结果"),
    "会议纪要": ("参会人|与会人员", "会议时间|会议议题", "会议决议|会议结论", "行动项|待办事项"),
    "数据报告": ("统计口径|指标定义", "统计周期|样本量", "数据来源|数据集", "分析结论|同比|环比"),
    "汇报总结": ("本周工作|本月工作", "完成情况|工作进展", "下周计划|下月计划", "存在问题|工作成果"),
    "通知公告": ("通知如下|特此公告|特此通知", "通知对象|致各部门", "生效时间|执行时间", "反馈方式|咨询方式"),
    "问题记录": ("问题描述|问题现象", "复现步骤|复现条件", "严重程度|优先级", "处理状态|实际结果"),
}


def classify(content, hint):
    """Require independent evidence in the body, including for an apparently precise filename."""
    if excluded(content):
        raise ValueError("restricted_content")
    title = next((line.strip() for line in content.splitlines() if line.strip()), "")[:100]
    heading = metadata_hint(title, "")
    counts = {genre: sum(bool(re.search(pattern, content)) for pattern in patterns)
              for genre, patterns in SIGNALS.items()}
    best = max(counts.values())
    leaders = [genre for genre, count in counts.items() if count == best]
    if len(leaders) == 1:
        genre = leaders[0]
        if best >= 2 and (not heading or heading == genre):
            return genre, "body"
        if best == 1 and genre == heading == hint:
            # Title repetitions do not provide a second, independent signal.
            if any(re.search(p, content) and not re.search(p, title) for p in SIGNALS[genre]):
                return genre, "body_title"
    raise ValueError("classification_pending")


# A condition may be waived only on affirmative evidence, never just because the
# document is silent. Any counterexample elsewhere in the document blocks it.
CONDITIONS = {
    "测试报告": ((4,), r"全部通过|全量通过|通过率[：:\s]*100(?:\.0+)?\s*%(?!\d)|失败数[：:\s]*0(?!\d)",
             r"未通过|未全部通过|失败(?!数[：:\s]*0(?!\d))|未执行|阻塞|未覆盖|遗留(?:风险|问题)(?![：:\s]*(?:无|0))|"
             r"通过率[：:\s]*\d{1,2}(?:\.\d+)?\s*%|限制条件|待复[验测]"),
    "会议纪要": ((3, 4), r"无(?:需|后续)?行动项|无待办(?:事项)?|无需后续行动",
             r"责任人[：:]|截止(?:日期|时间)|须在|落实人|待办[：:]\s*[^无\s]"),
    "通知公告": ((4,), r"无需(?:操作|执行|行动|反馈)|仅供知悉", r"须在|务必|请于|截止(?:日期|时间)"),
}


def exemptions(content, genre):
    if genre not in CONDITIONS:
        return {}
    items, positive, negative = CONDITIONS[genre]
    if re.search(negative, content):
        return {}
    lines = (s.strip() for s in content.splitlines() if s.strip())
    for number, line in enumerate(lines, 1):
        if re.search(positive, line) and not re.search(r"若|假如|如果|目标|预期|并非|是否|不代表|未能|并未|不能|[?？]", line):
            return dict.fromkeys(items, number)
    return {}
