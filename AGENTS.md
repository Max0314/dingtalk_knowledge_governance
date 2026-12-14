# 钉钉知识库治理

从相关代码和测试入手，按需查阅[项目说明](README.md)或[专题索引](docs/README.md)中的相关章节。历史方案、批次和发布记录只供追溯，不能据此判断实时状态或重用一次性授权。

## 服务边界

- 仅从钉钉读取知识库和文档，采集使用服务数字员工的 UnionID（`DINGTALK_SYNC_OPERATOR_ID`），不得换成自然人账号。
- 只改本仓库。扩展 `bi_center` 契约前说明接口、影响与人工同步点。
- 普通看板查询只读本地数据。采集和 BI 推送保留限流、断点与幂等性，按变化分批处理，避免反复扫大表和无变化写入。

## 数据与安全

- 正文、附件和导出文件仅在评审期间置于内存或独立 `tmpfs`，结束即清理。业务库只保留元数据、指纹、评分、结构化问题、审计状态及必要统计，默认不保存正文片段。
- 正文、附件、凭据、Cookie、手机号和用户原始资料不得进入日志、错误响应、测试夹具或 Git。禁止提交 `.env`、数据卷、缓存、日志和临时文件。
- 模型 API Key 可经页面存入数据库，接口只返回掩码，保留环境变量回退。

## 员工与组织

- 员工、部门、业务组、负责人、身份策略与月度归属以 `bi_center` 内部 API 为唯一来源。禁止直连 `bi_center_sync_db` 或复制七部门、分部过滤、字段反转和身份推断规则。
- 正式主键为 `employeeKey=UnionID`，UserID、工号、邮箱、姓名只作批量解析输入。仅 `matched` 且 `includeInOfficialStats=true` 计入正式员工和部门统计，其他结果进诊断。
- 人员归属用事实月组织快照，不能用当前部门回写历史。区分库所属部门与上传人部门。

## 技术与部署

- Python 3.11、FastAPI、外部 MySQL（`KG_DATABASE_URL`）。评审队列用数据库轮询，不引入 Redis。
- 原生 HTML/CSS/JS 和 ECharts。沿用 `bi_center`、`ai_code_review_web` 风格的蓝灰工作台、顶栏、侧栏、白底卡片、筛选表格、评分徽标及窄屏布局。
- 应用服务器禁止运行数据库容器，Docker Compose 不得包含 MySQL 或 Redis。端口限 39020–39029（当前 39021），API 和 worker 各用独立 `tmpfs`，禁止挂载持久化文档目录。
- [部署](docs/deployment-guide.md)只用获批的完整 SHA 或镜像摘要。保持已批准的后台运行范围，补采、正文试评、自动评审和通知分别按授权执行。

## 评审与审计

- 每次评审新增不可变的 `review_instance_id`，保留规则版本、模型配置版本、范围、维度分、理由和内容指纹。重评次数按同文档实例数减一计算。
- 无正文时任务记为 `skipped`，只记原因，不生成实例、不发消息。历史元数据合规分仅供追溯，不补评、不重推。
- AI 评分与人工结论分存，审核员保留最终决定权。

## 验证

- 按改动风险选用相关测试、`compileall`、`node --check`、界面交互或 Compose 配置检查。纯文档核对 UTF-8、敏感信息、引用、差异与 Git 状态。
- 部署后核对 `docker compose ps`、`/api/health`、`/api/ready`、worker、同步批次、评审队列、最近错误日志及受影响功能。

<!-- fribench-shared-policy:start -->
## Fribench 公共规范引用

本节仅适用于 Fribench 的接入、公共契约、共享组件和发布。其他任务沿用项目规范。

按 `FRIBENCH_OPS_ROOT`（默认 `D:/code_CPL/fribench_ops`）定位私有 `Max0314/fribench_ops`，不用相对路径。运行 `python <ops>/scripts/read_shared_policy.py` 或经核源后 fetch + git show，实际读取 GitHub main 最新同一 SHA 的 `AGENTS.md`、`docs/workflow.md`、`docs/contracts.md`，不切换、重置或覆盖 ops 工作树。

按 ops `docs/shared-policy.md` 记录 SHA、时间和受影响组件。改公共接口、接入组件及发布前复核。未核实最新或本地未发布须标明，不能据缓存批准公共契约或发布。依赖锁定明确版本。列明冲突及适用环境。保持 work 各服务与私人主页的业务、运行依赖和部署不变。
<!-- fribench-shared-policy:end -->
