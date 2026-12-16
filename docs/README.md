# 文档索引

按问题选择入口，直接查相关章节。[工程约束](../AGENTS.md)规定项目边界，[项目说明](../README.md)介绍服务和本地开发。

## 开发与部署入口

| 任务 | 查阅内容 |
| --- | --- |
| 看板、检索、下钻 | [统计与检索](performance-resilience.md#看板与检索)、[交互与身份](performance-resilience.md#交互与身份) |
| 开放检索、应用授权、目录修复 | [接入说明与本地预览](connector-api.md)、[OpenAPI 定义](knowledge-search-v1.openapi.json) |
| 查询性能、缓存 | [目标与边界](performance-resilience.md#目标与边界)、[读取路径](performance-resilience.md#读取路径)、[诊断](performance-resilience.md#页面诊断) |
| 采集、限流、断点 | [增量与校准](performance-resilience.md#采集与统计发布)、[额度与校准配置](deployment-guide.md#六-调用预算与月度校准保护) |
| 生产变更、故障恢复 | [部署与运维](deployment-guide.md)分首次部署、升级、启用、验收、回滚与恢复。按获批版本和运行模式操作 |
| 运行脚本 | [脚本索引](../scripts/README.md)列出入口、外呼和写入风险。测试放在 `tests/`，运行数据、日志和真实资料不得提交、打入镜像或批量清理 |

## 契约和业务参考

| 任务 | 查阅内容 |
| --- | --- |
| 主动推送统计至 bi_center | [增量投影和分区存储](bi-center-push-and-metadata-collection-plan.md#172-增量投影和预聚合)、[研发部门指标](bi-center-push-and-metadata-collection-plan.md#175-研发部门指标月度分区)，发布准入见同文 §17.1 |
| 兼容已有调用方 | [BI 导出契约](bi-center-export-contract.md)，按发布版本的实现与契约测试核对 |
| 增量口径 | [基线与实时增量](incremental-design.md)提供设计背景，组织归属取对应月份的 bi_center 快照 |
| 文档评审 | [V1.1 评分映射](scoring-standard-v1.1-mapping.md)、[研发七部门试评](rd-document-review-plan.md)，区分规则版本、试评范围和正式开关 |

## 发布与验收记录

以下记录描述当时的操作与结果。查询实时状态请核对目标环境，历史授权不延续到新批次。

- **2026-11-06** [断点续采结果](reviews/2026-11-05-failed-scan-repair.md#2026-11-06-续采结果)。只恢复 42 个失败库，原 107 个成功库未重扫，11 月该批次最终 149/149 成功。
- **2026-11-05** [首轮补采](reviews/2026-11-05-first-full-backfill.md) · [失败诊断与大文件修复](reviews/2026-11-05-failed-scan-repair.md) · [增量额度等待](reviews/2026-11-05-incremental-quota-wait.md) · [共享限速与增量补偿](reviews/2026-11-05-ui-qps-compensation.md)
- **2026-11-04** [元数据与统计发布](reviews/2026-11-04-statistics-push.md) · [采集读取修复](reviews/2026-11-04-collector-bounded-reads.md) · [页面与扫描优化](reviews/2026-11-04-page-and-scan-optimization.md)
- **2026-11-02** [内网部署](reviews/2026-11-02-internal-deployment.md)
- **2026-10-10** [工程审查](reviews/2026-10-10-review.md) · [发布验收](reviews/2026-10-10-release-validation.md)

## 历史规划（保留追溯，不作为现行部署方案）

[一期规划](archive/phase-1-plan.md)和[可行性与设计](archive/feasibility-and-design.md)中的 Redis、旧端口和待定方案仅供追溯。
