# 脚本索引与执行边界

按任务选入口，禁止遍历执行。运行前核对脚本源码中的副作用，`--help` 也可能触发初始化。生产操作按[部署指引](../docs/deployment-guide.md)相关章节和本次授权执行。

| 分类 | 入口 | 风险/前置条件 |
| --- | --- | --- |
| 本地检索预览 | `connector_preview.py` | [预览步骤](../docs/connector-api.md#本地试用)。仅监听 127.0.0.1，写本地独立示例库，不启动采集和业务推送 |
| 发布验收 | `ops_resilience.py` | 本地 HTTP/DB；压测用临时会话；备份含秘密需受控；演练仅专属临时表 |
| 本地预览 | `dev_server.py` | 开发端口 39027，SQLite 演示，不使用生产凭据 |
| 运维状态 | `status_brief.py`、`watch_status.py`、`review_detail.py` | 只读，但可能展示人员/文件元数据，不粘贴原始输出 |
| 组织缓存 | `sync_employee_org_month_cache.py`、`backfill_org.py` | 消费 bi_center，写本地缓存；批准月份，不能用当前组织覆盖历史 |
| 知识库登记 | `sync_workspace_registry.py`、`backfill_yida_departments.py` | 存在外呼及本地写入，先 dry-run 并确认额度 |
| 月度校准 | `run_watch_once.py` | 走持久任务和额度保护，不重复开同月已完成的库 |
| 主动统计发布 | `python -m app.bi_publisher seed/run/retry/rebuild` | seed仅在采集暂停时按主键游标播种；run仅在双端发布准入后启动；retry/rebuild需管理员及原因，不扫描原始大表 |
| 暂停后补采 | `python -m app.scan_recovery --recovery-id <UUID> --reason <原因>` | 一次预算预估、冻结监控范围和旧任务留档；同ID恢复不重置成功任务。仅一次授权时用`python -m app.watcher --cycle-month YYYY-MM`，已有当月周期终态/跨月退出，部署restart=on-failure:3 |
| 采集查询索引 | `migrate_collector_lookup_index.py` | 显式部署前执行；仅增加下载键索引，在线LOCK=NONE且锁等待3秒，失败不强制重建表，不开启补采 |
| 页面与扫描迁移 | `migrate_page_scan.py` | 新增断点/页面身份状态小表；组织缓存列仅INSTANT，身份缓存索引仅INPLACE/LOCK=NONE；一次从日汇总排页面身份任务，不扫描/回写文件大表，不开启全量 |
| 大文件字节迁移 | `migrate_size_bytes.py` | documents/file_audit_events各新增可空BIGINT；MySQL旧size必须signed，仅INSTANT、3秒MDL，不回填/重建大表；先迁移再更新应用，watcher仍不启动 |
| 增量补偿表 | `migrate_metadata_compensation.py` | 只创建补偿批次、明细、节点水位三个小表，不ALTER/回填文档或审计表；水位观察时间DATETIME(6)，先迁移再部署新worker |
| 增量补偿准备 | `python -m app.metadata_compensation --run-id <固定UUID> --since <含时区时间> --until <含时区时间> [--apply]` | 默认预览；apply仅冻结已入库事件范围，worker在共享桥接锁内每片100行推进。范围最多近7天、一事件最多获得一次新3次授权，保留旧尝试。不用于窗口外历史重放或全量校准续采 |
| 失败任务续采预览 | `python -m app.scan_recovery --resume-failed --recovery-id <原ID> --resume-id <新授权ID> --reason <原因> --expected-failed <失败数> --expected-success <成功数>` | 从当月原批次核对两项数量，默认只预览。用户确认后才可加 `--apply` 重开失败任务，保留成功任务、原 run_id、游标、已见标记和调用计数。同授权 ID 幂等，禁止重建整个周期。命令不启动进程，获批后另行开启 `KG_FULL_SCAN_ENABLED`，以 `--cycle-month YYYY-MM` 启动 watcher |
| 遗留全量基线 | `scan_uploader_baseline.py` | 非常规任务；默认拒绝，显式参数 `--approve-paid-baseline` + 全量开关，仍受共享额度限制 |
| 评审与通知 | `python -m app.rd_review_cli preview`、`run_review_once.py`、`notify_pump_once.py`、`send_notify_samples.py` | [研发试评](../docs/rd-document-review-plan.md)与自动评审、通知分别授权。正文读取、模型调用和真实消息需获批，样例不进入生产镜像 |
| 数据维护 | `cleanup_*.py`、`reopen_dead_letters.py`、`switch_primary_baseline.py`、`seed_space_map.py`、`import_historical_snapshot.py`、`migrate_*.py` | 可能删除/改口径/重放/迁移；精确范围、备份、审批先于执行 |
| 能力探测归档 | `*probe*.py`、`bizid_crosstest.py`、`bulk_day_attribution.py` | 历史研究工具，不是现行方案；probe 不进入生产镜像，可能绕过常规额度保护，禁止在生产执行 |

测试统一在 `tests/`，新回归不得写入上述临时探测脚本。运行产物放 `runtime/` 或系统临时目录，不加入 Git/镜像。不无差别删除已有运行数据；只清理本次明确创建的可重建产物。历史脚本保留追溯并分类，后续按引用检查逐项移除，而非未经核对批量删除。
