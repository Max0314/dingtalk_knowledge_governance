# DingTalk Knowledge Governance · 钉钉知识库治理

面向"入库可追溯 · 质量可评审 · 增量可统计"的知识库治理服务。
运行模式以发布单为准：公司内网为正式服务，原阿里云应用保持停止。2026-11-04 授权恢复元数据采集和向 bi_center 主动推送统计，AI 自动评审、正文读取和通知继续暂停；实现与分阶段启用见 [主动推送方案](docs/bi-center-push-and-metadata-collection-plan.md)，实际发布状态见 [内网部署记录](docs/reviews/2026-11-02-internal-deployment.md)。

## 钉钉调用量保护

- 事件增量只搜索并查询单个节点，原生文档也不再触发整库遍历；定位最多 3 次，10/20 分钟退避，之后记录死信。
- 本地额度耗尽不消耗事件失败重试次数：已知触顶直接等待，并发中途触顶恢复原次数；日额度按北京时间次日恢复、月额度下月恢复。普通定位与已确认节点刷新均适用，不反复改写等待事件。元数据事件首次接收时核对24小时资格，合格后持久保留资格，额度等待不再使其过期；实际定位最多3次失败。旧无资格记录仍被拦截，历史补偿必须使用明确范围和固定授权ID。
- Wiki错误按安全业务码区分权限、限流、服务异常和未知403；分页临时故障最多原页短重试3次，长Retry-After持久延期并阻止其他库继续消耗尝试。2026-11-06已获授权沿原断点完成42库续采，详见[失败库修复与续采记录](docs/reviews/2026-11-05-failed-scan-repair.md)。
- 全量校准默认每月 10 日一轮；生产元数据模式逐页提交节点、已见标记和游标，每片最多25步，重启/失败接续断点。失败最多3次，不重读成功页；只有目录完整后才分批结算缺席。
- 应用内钉钉请求共用 80 万次/月总上限。默认到 40 万次需核对组织余量，填写当月放行配置后可继续。审计、搜索和节点查询按接口统计，默认各自无固定额度。同宿主各角色共享 5 QPS，数据库计数故障时停止外呼，容器重启保留用量。
- 钉钉返回限流时按 Retry-After 暂停请求，明确的组织月额度耗尽延至下月。采集接口的权限或服务异常按接口暂缓，保留事件尝试次数及断点。BI 可继续使用已确认的目录发布本地统计。
- 计数口径是 HTTP 尝试数（含失败和 token 请求），不是平台账单；正文资源下载不计作 OpenAPI 请求。部署前的历史调用不能从新计数表补算。
- 功能开关默认关闭；当前内网开启审计增量、事件定位和统计推送，11月5日已批准一次元数据补采，实际启动状态见 [本轮记录](docs/reviews/2026-11-05-first-full-backfill.md)。AI评审、正文、通知及Stream保持关闭；后台显式启动，普通 `docker compose up -d` 仍只启动API。采集查询与异常修复见 [发布记录](docs/reviews/2026-11-04-collector-bounded-reads.md)。
- 「连接诊断」展示调用计数、限额和暂停状态；`GET /api/v1/diagnostics/api-usage` 提供管理员诊断。超限返回 `dingtalk_budget_exhausted` 并记录无敏感信息的告警。
- 月度校准可能因为预算或永久失败而不完整；任务明确显示 `budget_exhausted` / `completed_with_errors`，不会静默重开同月扫描。
- 手工补采保留每轮校准预算，并从可用月额度中为日常增量保留 1 万次。启用旧总日限时才应用日预留。watcher 绑定已批准的周期，终态或跨月退出；当前全量补采暂停。具体分页优化见 [页面与扫描优化](docs/reviews/2026-11-04-page-and-scan-optimization.md)。

## 已上线能力

- **知识库镜像**：事件确认精确节点后更新元数据；月度校准按 `KG_WATCH_WORKSPACES`（`*` = 服务身份可见的全部知识库）逐库核对，成功库不重复扫描。首轮只建镜像不评审存量，连续两次完整校准缺席才软删除。审计/评审与月度校准分进程运行。
- **AI 评审**：V1.1 规则引擎（7 维度 24 条，参数可配置）+ 可选大模型正文评审（`KG_MODEL_ALLOW_CONTENT_TRANSFER`），按上传人一级部门解析规则（部门覆盖 → 全局 → 内置），实例不可变、逐条留痕 `rule_config_ref`。上传文件通过钉钉存储下载，原生 `.adoc` 在线文档通过官方异步导出接口转为 DOCX 后在内存抽取；拿不到正文一律跳过评审和推送，只记录任务原因。数字员工（机器人）上传不自动参与评审（详情页手动重评为明确人为意图，放行）。
- **评分规则配置页**：全局默认 + 各部门覆盖；全局管理员与部门维护人两级编辑权限，修改留历史可回滚。
- **评审推送**：机器人单聊，通过/低分双文案（低分为说明语气，带分析页链接与试点尾注），按人静默去抖汇总（5 分钟静默/30 分钟兜底），`KG_NOTIFY_DEPARTMENTS` 按上传人部门灰度，`KG_NOTIFY_ON_PASS` 控制合格推送。
- **看板**首页直接展示增量分析，提供趋势、累计、构成和月历。工具栏可选时间、组织范围及知识库等级，也可用中文模糊搜索知识库、人员、部门和业务组，选中匹配项后应用筛选。公司级、部门级、项目级和其他默认计入，个人级可手动纳入。知识库盘点跟随组织与等级筛选，展示当前库数、文件数和已知容量，个人库单列为「个人知识库」，点击部门或个人库分组查看组内排行。两级独立排序，库排行分页。下钻保留当前图表和明细视图，筛选可带到文档检索。检索支持文件与文件夹、目录路径和文档元数据侧栏。评审记录、知识库管理和连接诊断保留独立入口。
- **组织归属**：bi_center 只读契约解析上传人（employeeKey=UnionID）；知识库归属部门来自宜搭「知识库基本信息表」（scripts/backfill_yida_departments.py）。

## 架构与平台约束

- FastAPI（api 容器）+ 实时 worker（审计/评审/通知）+ watcher（定向与全量扫描）；无 Redis，两个后台角色通过 MySQL 队列表协作。审计源按配置周期拉取，已入库事件的有界定位默认每 30 秒重试，二者互不阻塞。前端为 vendored ECharts 的原生 JS 单页（hash 路由）。
- 平台规则：应用栈不含数据库容器，`KG_DATABASE_URL` 指向外部 MySQL；正文只存在于评审进程内存/tmpfs，绝不落库、落盘、进日志。
- 端口 39021，默认只绑定 127.0.0.1（本机 nginx 反代对外）；`KG_PUBLISH_BIND` 可显式放开。
- 部署由代码负责人交付批准的完整 SHA 或镜像 digest，部署人员按指定版本执行，不直接部署浮动分支或在服务器改代码。默认仅启动 API，后台功能另行审批；现有后台容器必须显式停止并核对项目名。首次部署、升级、备份恢复、回滚及付费 API 保护见 [部署与运维交接指引](docs/deployment-guide.md)（以 `6d904e7` 安全修复为基线，凭据通过受控渠道另行交接）。

## 本地开发

```powershell
python scripts/dev_server.py --port 39027   # SQLite 副本预览（runtime/local_ui.db）
python -m pytest tests/ -q                  # 全量测试
```

或 Docker 演示模式：`Copy-Item .env.example .env; docker compose up --build -d` 后打开 http://localhost:39021 。

## 常用运维脚本（容器内执行）

| 脚本 | 用途 |
|------|------|
| `scripts/status_brief.py` | 一屏生产体检：镜像规模、watch 成败、评审量、推送发件箱 |
| `scripts/watch_status.py` | watcher 详情（逐库文档/任务/评审计数） |
| `scripts/content_probe.py <node_id>` | 只输出长度、来源和原因码的正文链路诊断（支持 `.adoc`，不输出正文） |
| `scripts/backfill_yida_departments.py` | 宜搭 → 知识库归属部门回填（dry-run 默认） |
| `scripts/cleanup_robot_reviews.py` | 清理数字员工文档误入的历史评审（dry-run 默认） |
| `scripts/send_notify_samples.py` | 把三种推送样例真实发给指定人 |
| `scripts/migrate_*.py` | 结构迁移（常规列由启动时 `_ensure_columns` 自动补齐） |

## 命名

- 目录 / 服务标识：`dingtalk_knowledge_governance`；中文名：钉钉知识库治理服务。
- 不叫"知识库管理"：本服务边界是采集、评审、统计与治理，不替代钉钉知识库本身的增删改。

## 设计文档

[文档索引与阅读顺序](docs/README.md) · [性能与恢复方案](docs/performance-resilience.md) · [2026-10-10 工程 Review](docs/reviews/2026-10-10-review.md)（原始审查记录，修复状态以发布验收为准）

[可行性与架构](docs/archive/feasibility-and-design.md) · [一期规划](docs/archive/phase-1-plan.md)（历史归档，不作为现行指令） · [评分规则映射](docs/scoring-standard-v1.1-mapping.md) · [增量口径设计](docs/incremental-design.md)
