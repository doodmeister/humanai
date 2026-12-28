"""Versioned settings (named constants) and the storage layout (SPEC 3.1, 3.2).

Values live only in `defaults.toml` plus the user's `<root>/config/settings.toml`;
the models below declare types, never defaults.
"""
from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass
from typing import Literal
from pathlib import Path

from pydantic import BaseModel, ConfigDict

DEFAULTS = Path(__file__).with_name("defaults.toml")
SETTINGS_VERSION = 1
ROOT_ENV = "HUMANAI_HOME"


class _S(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PathsS(_S):
    app_dir_windows: str
    app_dir_linux: str
    ascii_fallback_root: str
    ascii_fallback_dir_linux: str
    log_keep_files: int


class LifecycleS(_S):
    off_timeout_seconds: float
    stop_timeout_seconds: float
    lock_wait_seconds: float
    ctrl_event_timeout_seconds: float
    on_demand_start: bool
    on_demand_wait_seconds: float
    idle_shutdown_minutes: float
    idle_hold_horizon_minutes: float


class AutostartS(_S):
    entry_name: str


class JavaS(_S):
    home: str
    supported_majors: list[int]
    probe_timeout_seconds: float


class Neo4jS(_S):
    mode: str
    version: str
    verified_launch_release: str
    url_windows: str
    sha256_windows: str
    url_linux: str
    sha256_linux: str
    download_timeout_seconds: float
    download_attempts: int
    download_cache: str
    home: str
    data_dir: str
    host: str
    bolt_port: int
    external_uri: str
    user: str
    database: str
    ready_timeout_seconds: float
    ready_poll_seconds: float
    heap_initial: str
    heap_max: str
    pagecache: str
    tx_log_rotation_size: str
    tx_log_retention: str
    checkpoint_interval: str


class GraphS(_S):
    connection_timeout_seconds: float
    max_transaction_retry_seconds: float


class EmbeddingModelS(_S):
    repo: str
    revision: str
    license: str
    dim: int
    pooling: Literal["mean", "cls"]
    query_prefix: str
    files: dict[str, str]  # path in repo -> SHA-256


class EmbeddingS(_S):
    active: str
    hub_url: str
    download_timeout_seconds: float
    download_attempts: int
    max_tokens: int
    batch_size: int
    intra_op_threads: int
    chunk_chars: int
    chunk_overlap_chars: int
    max_chunks: int
    models: dict[str, EmbeddingModelS]


class VectorS(_S):
    ann_min_rows: int
    compact_min_fragments: int
    fragments_warn: int
    ann_rows_per_partition: int
    ann_num_sub_vectors: int
    nprobes: int
    refine_factor: int
    overfetch: int
    keep_generations: int
    purge_drain_seconds: float
    validate_samples: int


class ProjectorS(_S):
    batch_size: int


class RetrievalS(_S):
    dense_k: int
    lexical_k: int
    graph_hops: int
    graph_seeds: int
    graph_max: int
    max_items: int
    max_tokens: int
    rrf_k: int
    weight_dense: float
    weight_lexical: float
    weight_graph: float
    weight_task: float
    weight_question: float
    weight_session: float
    session_k: int
    session_margin: float
    rerank_confidence: float
    rerank_importance: float
    rerank_recency: float
    recency_half_life_days: float
    chars_per_token: float
    commitment_reserve_tokens: int
    max_goals: int
    workers: int
    query_cache_size: int
    packet_cache_size: int
    latency_window: int
    time_prefilter_max_ids: int


class DaemonS(_S):
    host: str
    port: int
    ready_timeout_seconds: float
    drain_timeout_seconds: float
    http_stop_timeout_seconds: float
    tick_seconds: float
    maintain_interval_seconds: float
    client_timeout_seconds: float
    chat_wait_seconds: float
    reindex_timeout_seconds: float
    sse_keepalive_seconds: float
    sse_queue_size: int
    log_repeat_seconds: float


class AuthS(_S):
    default_namespace: str
    user_namespace: str
    token_bytes: int


class McpS(_S):
    server_name: str
    protocol_versions: list[str]
    max_concurrent_calls: int
    handshake_timeout_seconds: float
    client_cli_timeout_seconds: float
    claude_code_exe: str
    codex_exe: str


class SelfIdentityS(_S):
    display_name: str
    values: list[str]
    traits: dict[str, float]


class SelfStateS(_S):
    half_life_minutes: float
    trace_max: int
    policy_version: int
    clarify_uncertainty: float
    repeat_failure_count: int
    defer_background_load: float
    min_relevance_to_interrupt: float
    min_salience: float
    load_tighten: float
    priority_tier_bonus: float
    identity: SelfIdentityS
    score: dict[str, float]
    salience: dict[str, float]
    events: dict[str, dict[str, float]]


class SchedulerS(_S):
    eligibility_check_seconds: float
    max_background_tasks: int
    model_cycle_interval_minutes: float
    lease_seconds: float
    heartbeat_seconds: float
    max_attempts: int
    backoff_base_seconds: float
    backoff_max_seconds: float
    defer_seconds: float
    request_wait_seconds: float
    load_queue_capacity: int
    load_recent_tasks: int


class BudgetS(_S):
    max_model_calls: int
    max_tool_actions: int
    cycle_seconds: float
    cycle_tokens: int
    foreground_cycle_seconds: float
    foreground_cycle_tokens: int
    daily_background_tokens: int
    chars_per_token: float


class EgressS(_S):
    no_egress: bool
    autonomous_model_calls: bool


class CognitionS(_S):
    max_repair_turns: int
    response_max_tokens: int


class ToolsS(_S):
    allowed_roots: list[str]
    allowlist: list[str]
    timeout_seconds: float
    max_output_bytes: int


class GoalsS(_S):
    check_seconds: float
    max_goals_per_pass: int
    max_commitments_per_pass: int


class RetentionS(_S):
    episode_half_life_days: float
    raw_trace_days: float
    diagnostic_log_days: float
    archive_kinds: list[str]
    archive_activation: float
    significant_importance: float
    saved_sources: list[str]
    saved_importance: float
    batch_size: int
    stale_max_depth: int
    interval_minutes: float


class PurgeS(_S):
    check_seconds: float
    settle_seconds: float
    filler_min_mb: int
    filler_max_mb: int
    filler_margin_kb: int
    min_age_seconds: float
    late_after_seconds: float


class BackupS(_S):
    dir: str
    admin_timeout_seconds: float


class ProvidersS(_S):
    enabled: list[str]
    claude_exe: str
    claude_reasoning_model: str
    claude_execution_model: str
    claude_grantable_tools: list[str]
    worker_denied_tools: list[str]
    max_delegation_depth: int
    approval_expiry_minutes: float
    reasoning_max_turns: int
    execution_max_turns: int
    run_timeout_seconds: float
    diagnose_timeout_seconds: float
    cancel_poll_seconds: float
    codex_exe: str
    codex_reasoning_model: str
    codex_reasoning_effort: str
    codex_execution_model: str
    codex_grantable_tools: list[str]
    codex_reasoning_features_off: list[str]
    codex_execution_features_off: list[str]


class LearningS(_S):
    root_markers: list[str]
    repair_window_minutes: float
    validate_after: int
    activate_after: int
    reject_after_failures: int
    deprecate_after_failures: int
    pattern_min_support: int
    chapter_min_episodes: int
    strategy_change_failures: int
    recent_failures_kept: int
    evidence_kept: int
    heldout_fraction: float
    gate_min_cases: int
    min_apply_estimate: float
    trait_min_namespaces: int


class ReflectionS(_S):
    min_failures: int
    min_cited: int
    max_evidence: int
    scan_observations: int
    dream_min_evidence: int
    dream_max_evidence: int


class ExtractionS(_S):
    reconcile_batch: int
    max_input_chars: int
    max_output_tokens: int
    max_candidates: int
    key_vocabulary_max: int
    key_name_max_chars: int


class EntityS(_S):
    suggest_subjects_max: int


class UiS(_S):
    host: str
    port: int
    list_limit: int
    request_timeout_seconds: float


class ImportExportS(_S):
    report_items: int
    demo_namespace: str


class Settings(_S):
    settings_version: int
    paths: PathsS
    lifecycle: LifecycleS
    autostart: AutostartS
    java: JavaS
    neo4j: Neo4jS
    graph: GraphS
    embedding: EmbeddingS
    vector: VectorS
    projector: ProjectorS
    retrieval: RetrievalS
    daemon: DaemonS
    auth: AuthS
    mcp: McpS
    selfstate: SelfStateS
    scheduler: SchedulerS
    budget: BudgetS
    egress: EgressS
    cognition: CognitionS
    tools: ToolsS
    goals: GoalsS
    retention: RetentionS
    purge: PurgeS
    backup: BackupS
    providers: ProvidersS
    learning: LearningS
    reflection: ReflectionS
    ui: UiS
    extraction: ExtractionS
    importexport: ImportExportS
    entity: EntityS


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def linux_data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def default_root() -> Path:
    if env := os.environ.get(ROOT_ENV):
        return Path(env)
    d = tomllib.loads(DEFAULTS.read_text(encoding="utf-8"))["paths"]
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / d["app_dir_windows"]
    return linux_data_home() / d["app_dir_linux"]


@dataclass(frozen=True)
class Layout:
    """Per-install directories. Every persistent path derives from `root`, never from the CWD."""
    root: Path

    config = property(lambda s: s.root / "config")
    settings_file = property(lambda s: s.root / "config" / "settings.toml")
    secrets_file = property(lambda s: s.root / "config" / "secrets.json")
    neo4j_conf_dir = property(lambda s: s.root / "config" / "neo4j")
    data = property(lambda s: s.root / "data")
    vector = property(lambda s: s.root / "data" / "vector")
    ledger = property(lambda s: s.root / "data" / "operations.sqlite3")
    models = property(lambda s: s.root / "models")
    logs = property(lambda s: s.root / "logs")
    run = property(lambda s: s.root / "run")
    cache = property(lambda s: s.root / "cache")
    state_file = property(lambda s: s.root / "run" / "state.json")
    registry_file = property(lambda s: s.root / "run" / "registry.json")
    lock_file = property(lambda s: s.root / "run" / "lifecycle.lock")
    daemon_lock_file = property(lambda s: s.root / "run" / "daemon.lock")
    daemon_file = property(lambda s: s.root / "run" / "daemon.json")
    profiles_file = property(lambda s: s.root / "config" / "profiles.json")
    tokens = property(lambda s: s.root / "config" / "tokens")
    selfstate_file = property(lambda s: s.root / "data" / "selfstate.json")
    notifications_file = property(lambda s: s.root / "data" / "notifications.jsonl")  # WP-11 local notifications
    deletions_file = property(lambda s: s.root / "data" / "deletions.jsonl")  # WP-12 content-free deletion ledger
    purge_file = property(lambda s: s.root / "data" / "purge.json")  # WP-33 when deleted text was last cleared
    retention_file = property(lambda s: s.root / "data" / "retention.json")  # WP-12 durable retention cursor
    learning_db = property(lambda s: s.root / "data" / "learning.sqlite3")  # WP-15 observations, applications, policy

    def ensure(self) -> None:
        for d in (self.config, self.data, self.vector, self.models, self.logs, self.run, self.cache):
            d.mkdir(parents=True, exist_ok=True)


def load(root: Path | None = None) -> tuple[Settings, Layout]:
    layout = Layout(Path(root) if root else default_root())
    data = tomllib.loads(DEFAULTS.read_text(encoding="utf-8"))
    if layout.settings_file.exists():
        data = _merge(data, tomllib.loads(layout.settings_file.read_text(encoding="utf-8")))
    s = Settings.model_validate(data)
    if s.settings_version != SETTINGS_VERSION:
        raise ValueError(f"settings_version {s.settings_version} != supported {SETTINGS_VERSION}: migrate {layout.settings_file}")
    return s, layout
