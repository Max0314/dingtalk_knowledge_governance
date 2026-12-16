from functools import lru_cache
import re

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", env_prefix="KG_", extra="ignore")
    database_url: str = "sqlite:///./runtime/knowledge_governance.db"
    demo_mode: bool = False
    # Only local metadata GETs are cached; no DingTalk/BI calls on refresh.
    read_cache_enabled: bool = True
    read_cache_ttl_seconds: int = Field(default=600, ge=30, le=600)
    read_cache_max_age_seconds: int = Field(default=900, ge=60, le=900)
    live_browse_enabled: bool = False
    search_index_enabled: bool = False
    search_repair_spare_enabled: bool = False
    open_search_enabled: bool = False
    search_index_batch: int = Field(default=150, ge=10, le=250)
    search_index_interval: int = Field(default=5, ge=2, le=300)
    default_actor: str = "knowledge-governance-admin"
    public_base_url: str = "http://localhost:39021"
    # Explicit outbound HTTPS exceptions for legacy enterprise gateways.
    # These exact hosts skip certificate verification; empty keeps defaults.
    tls_insecure_hosts: str = ""

    @field_validator("tls_insecure_hosts")
    @classmethod
    def validate_tls_insecure_hosts(cls, value: str) -> str:
        hosts = []
        label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        for item in value.split(","):
            host = item.strip().lower()
            if not host:
                continue
            if len(host) > 253 or not re.fullmatch(rf"{label}(?:\.{label})+", host):
                raise ValueError("TLS exceptions must be exact DNS names, without URLs, ports or wildcards")
            if host not in hosts:
                hosts.append(host)
        return ",".join(hosts)

    dingtalk_app_key: str = Field(default="", validation_alias="DINGTALK_APP_KEY")
    dingtalk_app_secret: str = Field(default="", validation_alias="DINGTALK_APP_SECRET")
    dingtalk_sync_operator_id: str = Field(default="", validation_alias="DINGTALK_SYNC_OPERATOR_ID")
    dingtalk_doc_content_url_template: str = Field(default="", validation_alias="DINGTALK_DOC_CONTENT_URL_TEMPLATE")
    bi_center_base_url: str = Field(default="", validation_alias="BI_CENTER_BASE_URL")
    bi_center_internal_token: str = Field(default="", validation_alias="BI_CENTER_INTERNAL_TOKEN")
    # Read-only export consumed by bi_center.  It is deliberately independent
    # from BI_CENTER_INTERNAL_TOKEN, which authenticates the opposite
    # direction (this service -> bi_center employee-directory contract).
    bi_export_enabled: bool = False
    bi_export_api_keys: str = ""
    bi_export_max_page_size: int = 200
    metadata_only: bool = False
    bi_push_enabled: bool = False
    bi_push_rd_metrics_enabled: bool = False
    bi_push_base_url: str = ""
    bi_push_token: str = ""
    bi_push_source_id: str = "kg-internal-production"
    bi_push_interval_seconds: int = Field(default=300, ge=60, le=3600)
    model_api_key: str = ""
    model_allow_content_transfer: bool = False
    # Push stays off until the robot permission is granted and a test send passes.
    notify_enabled: bool = False
    # Also push pass verdicts (positive feedback). Off by default: passes are
    # the common case and would dominate the robot quota once watch widens.
    notify_on_pass: bool = False
    robot_code: str = ""  # defaults to the app key at call time when empty
    # Stream-mode event consumer (file-change events land in stream_events).
    # 2026-08-07: storage events verifiably do NOT fire for knowledge-base
    # uploads, so this stays a diagnostic channel only — detection lives in the
    # targeted watcher below.
    stream_enabled: bool = False
    # Targeted workspace watcher: comma-separated workspace ids, exact names or
    # name fragments (resolved against the operator's workspace list). The
    # first complete walk of a workspace only seeds the mirror; later targeted
    # walks enqueue genuinely new native adoc nodes by authoritative nodeId.
    # Uploaded files still wait for the audit trail's numeric download key.
    watch_workspaces: str = ""
    # Comma-separated workspace-name prefixes excluded from collection. An
    # excluded workspace is not seeded, watched, bridged or included in the
    # current governance view; its historical rows remain auditable.
    ignored_workspace_prefixes: str = ""
    watch_interval_seconds: int = 300
    # Workspaces walked per worker slice; between slices the loop drains
    # review jobs / notifications / audit pull, so a 140-workspace cycle
    # cannot starve them (2026-08-13 finding). One at a time: a single big
    # library can already take tens of minutes.
    watch_slice_size: int = 1
    # Monthly calibration day (Asia/Shanghai). Legacy comma lists use the
    # earliest day only; persistent scan tasks prevent repeating good spaces.
    scan_days: str = "10"
    # Starting containers must not implicitly resume paid background work.
    full_scan_enabled: bool = False
    review_enabled: bool = False
    review_queue_limit: int = Field(default=1000, ge=1, le=10000)
    scan_max_attempts: int = Field(default=3, ge=1, le=3)
    scan_retry_seconds: int = Field(default=900, ge=60)
    scan_max_api_calls: int = Field(default=100000, ge=1)
    scan_slice_pages: int = Field(default=25, ge=1, le=100)
    scan_daily_reserve: int = Field(default=5000, ge=0)
    scan_monthly_reserve: int = Field(default=10000, ge=0)
    # HTTP attempts, shared by all processes/restarts; not billing receipts.
    dingtalk_daily_limit: int = Field(default=0, ge=0)
    dingtalk_monthly_limit: int = Field(default=800000, ge=1)
    dingtalk_nodes_monthly_limit: int = Field(default=0, ge=0)
    dingtalk_search_daily_limit: int = Field(default=0, ge=0)
    dingtalk_search_monthly_limit: int = Field(default=0, ge=0)
    dingtalk_audit_daily_limit: int = Field(default=0, ge=0)
    dingtalk_org_review_at: int = Field(default=400000, ge=1)
    dingtalk_org_review_required: bool = False
    dingtalk_org_approved_month: str = Field(default="", pattern=r"^(?:\d{4}-(?:0[1-9]|1[0-2]))?$")
    dingtalk_qps: int = Field(default=5, ge=1, le=10)
    dingtalk_rate_dir: str = ''
    bridge_walks_enabled: bool = False
    bridge_locator_max_attempts: int = Field(default=3, ge=1, le=3)
    bridge_locator_retry_seconds: int = Field(default=600, ge=60)
    # Go-live cutoff, ISO time with timezone (e.g. 2026-08-13T18:30+08:00; a
    # bare date = that day 00:00 UTC). Seed walks absorb stock silently EXCEPT
    # files created OR updated at/after this moment: an upload into a
    # not-yet-seeded workspace must still get its review — the audit bridge
    # consumes such events without walking ungoverned spaces.
    review_since: str = ""
    # Audit-only no-backfill cutover. Events before this instant are retained
    # as terminal audit records but never located, queued, or reviewed. It is
    # deliberately separate from review_since, whose job is stock exemption.
    audit_review_since: str = ""
    # A document is soft-deleted after this many consecutive complete walks
    # without seeing it (recycle-bin restores clear the flag again).
    watch_delete_misses: int = 2
    # Pillar B: log-based CDC over the exclusive file-audit trail.
    audit_pull_enabled: bool = False
    audit_pull_interval_seconds: int = 600
    # Recipient of the audit-silence alarm (workday hours, 30min of no events).
    audit_alert_user_id: str = ""
    # Audit-event -> single-node locator. Production never falls back to a tree walk.
    bridge_enabled: bool = False
    # Audit ingestion can stay at a conservative 10-minute cadence, but rows
    # already in the database must not wait another 10 minutes for each fair
    # locator turn. The bridge is bounded (20 metadata lookups, no tree walk
    # in the realtime worker), so retry it independently and frequently.
    bridge_interval_seconds: int = 30
    bridge_debounce_seconds: int = 900
    # Unlocated events sweep ALL governed workspaces only below this count;
    # at org scale the regular watcher rotation is the discovery fallback.
    bridge_sweep_max_governed: int = 5
    # "watched" walks only workspaces the mirror already governs (pilot-safe);
    # "mapped" walks any workspace with a learned space mapping (org rollout).
    bridge_scope: str = "watched"
    # Comma list of file classes (app.fileclass) that auto-enter the review
    # queue. Empty falls back to the module default.
    review_classes: str = ""
    # Composite score = rule_weight * rule-compliance + (1-rule_weight) * model
    # content score, when a model review is available.
    score_rule_weight: float = 0.4
    # Comma list of workspace ids allowed to receive review push messages.
    # Empty = no restriction (pilot behavior). Set before org-wide rollout.
    notify_workspaces: str = ""
    # Comma list of uploader departments (bi_center 一级部门名) allowed to
    # receive pushes; empty = everyone. Go-live 2026-08-13 starts with
    # 数字化转型部,AI应用研发部 — reviews still run and are recorded for all.
    notify_departments: str = ""
    # Pilot observation mode: when set, every review push is redirected to
    # this userId (with the original recipient named in the body) instead of
    # messaging uploaders directly.
    notify_override_user_id: str = ""
    # Burst-friendly digests: hold pushes until the recipient has been quiet
    # for this many seconds (sliding window; 0 = send immediately), but never
    # hold longer than the max delay even during continuous uploading.
    notify_digest_window_seconds: int = 300
    notify_digest_max_delay_seconds: int = 1800
    # Ephemeral body extraction for reviews. The wiki storage space id is the
    # org-wide pool behind knowledge bases (learned from an upload response);
    # empty disables uploaded-file downloads. Native .adoc uses the export API
    # and does not depend on this id. No body means skip, not metadata scoring.
    content_extract_enabled: bool = True
    wiki_storage_space_id: str = ""
    content_max_bytes: int = 20_000_000
    # DingTalk native .adoc documents are exported to DOCX asynchronously,
    # downloaded into worker memory, extracted, then released.  The signed
    # download URL is accepted only from these DingTalk/Alibaba OSS suffixes.
    adoc_export_timeout_seconds: float = 45.0
    adoc_export_poll_interval_seconds: float = 1.0
    adoc_export_download_host_suffixes: str = ".aliyuncs.com,.dingtalk.com"
    # Bridge locator: resolve wiki write events to workspaces via node search
    # before falling back to the governed-set sweep.
    bridge_locator_enabled: bool = True
    # Machine accounts (comma-separated userIds AND unionIds) excluded from
    # person rankings and from automatic reviews. bi_center currently
    # classifies the digital employee as an official employee, so the service
    # marks its own operator account explicitly (both id forms).
    robot_user_ids: str = ""
    # 机器人姓名前缀兜底：bi_center 把数字员工解析成正式员工身份（employeeKey
    # 替换原始 id），仅靠 id 名单拦不住其文档进评审（2026-08-13 生产实测）。
    robot_name_prefixes: str = "数字员工"
    # 个人知识库不参与自动评审（2026-08-18 用户拍板）：等级取自库名前缀，
    # 与「知识库管理」页的 C/D/P/I 分类同一口径。留空则不排除任何等级。
    review_excluded_workspace_levels: str = "I"
    # A bounded, isolated run uses its own flag. General review remains paused.
    rd_pilot_execute: bool = False
    rd_sample_execute: bool = False
    rd_managed_enabled: bool = False
    rd_managed_hour: int = Field(default=2, ge=0, le=23)
    rd_managed_daily_tokens: int = Field(default=120000, ge=25000, le=500000)
    rd_managed_directory_calls: int = Field(default=20, ge=0, le=100)
    rd_sample_expand_20: int = Field(default=100, ge=20)
    rd_sample_expand_30: int = Field(default=300, ge=30)
    rd_pilot_monthly_token_cap: int = Field(default=600000, ge=7000, le=2_000_000)
    # Union ids allowed to operate model configs and diagnostics when auth is
    # on. Empty denies everyone (fail closed); local dev with auth off is open.
    admin_union_ids: str = ""
    # DingTalk login guard for /api/*. Off by default so local dev and tests
    # run open; the server .env turns it on with a real secret.
    auth_enabled: bool = False
    auth_secret: str = "dev-only-not-secret"
    dingtalk_corp_id: str = Field(default="", validation_alias="DINGTALK_CORP_ID")

    @model_validator(mode="after")
    def validate_metadata_mode(self):
        if self.rd_sample_expand_30 <= self.rd_sample_expand_20:
            raise ValueError("rd_sample_expand_30 must exceed rd_sample_expand_20")
        if self.metadata_only and any((self.review_enabled, self.notify_enabled, self.stream_enabled,
                                       self.model_allow_content_transfer, self.content_extract_enabled)):
            raise ValueError("metadata-only mode requires review, notification, stream and content processing disabled")
        if self.bi_push_enabled:
            from urllib.parse import urlsplit
            u = urlsplit(self.bi_push_base_url)
            if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment:
                raise ValueError("BI push requires an HTTPS service base URL")
            if not self.bi_push_token or self.bi_push_source_id != "kg-internal-production":
                raise ValueError("BI push requires a dedicated credential and the production source")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
