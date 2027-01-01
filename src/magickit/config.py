"""Configuration management for Magickit using Pydantic Settings."""

import functools
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from magickit.core.tierc_rules_source import DEFAULT_PATH as TIERC_DEFAULT_PATH

if TYPE_CHECKING:
    from magickit.adapters.prismind_transport import PrismindEndpoint

_config_logger = logging.getLogger(__name__)


class ServiceConfig(BaseSettings):
    """Configuration for an external service."""

    url: str
    timeout: float = 60.0


class DatabaseConfig(BaseSettings):
    """Database configuration."""

    path: str = "data/magickit.db"


class LoggingConfig(BaseSettings):
    """Logging configuration."""

    level: str = "INFO"
    format: str = "json"


class TaskQueueConfig(BaseSettings):
    """Task queue configuration."""

    max_concurrent: int = 5
    default_priority: int = 5
    max_retries: int = 3


class Settings(BaseSettings):
    """Main application settings."""

    model_config = SettingsConfigDict(
        env_prefix="MAGICKIT_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    # Server settings
    host: str = "0.0.0.0"
    port: int = 8004
    debug: bool = False

    # Service URLs (can be overridden via env vars)
    # Service timeouts cover the worst-case latency for each backend.
    # Light reads (list_tasks, get_project_status) finish in <3s; the
    # higher ceilings exist for heavy paths like smart_create_document
    # where Drive API + BGE-M3 embedding + Qdrant write run serially.
    lexora_url: str = Field(default="http://localhost:8001")
    lexora_timeout: float = Field(default=240.0)
    # 人の作業の仕分け (T-todo-board-by-remaining-human-work-llm-triage, msg-3857 の 2)。
    # 応答の model がこのどれでもなければ仕分けを止める。初期値は spirrow-lexora 57727e2 の
    # config/lexora_config.yaml で light ティアの backend `light` (118 行) と heavy ティアの
    # backend `deep` (139 行) が名乗る名前 (2026-12-25 に読んだ)。
    human_work_local_models: list[str] = Field(default_factory=lambda: ["Qwen3.8-27B"])

    cognilens_url: str = Field(default="http://localhost:8003")
    cognilens_timeout: float = Field(default=240.0)

    prismind_url: str = Field(default="http://localhost:8002")
    prismind_timeout: float = Field(default=360.0)
    # T-magickit-asserts-prismind-principal Q-1 (r1 §3-1/§3-4, r2 Obj-1-6).
    # ``tcp:<url>`` or ``uds:<path>``; empty means ``tcp:<prismind_url>``.
    # Resolved only by ``prismind_endpoint_resolved()``; in UDS mode
    # ``prismind_url`` is not read anywhere.
    prismind_endpoint: str = Field(default="")
    # The uid Prismind's socket must answer with (SO_PEERCRED). Required in
    # UDS mode; neither 0 nor this process's own uid.
    prismind_peer_uid: int | None = Field(default=None)
    # Authenticated principal (``google:<email>``) -> Prismind user. Exact
    # match only; an unmapped principal carries no principal at all.
    prismind_principal_users: dict[str, str] = Field(default_factory=dict)

    @field_validator("prismind_peer_uid", mode="before")
    @classmethod
    def _peer_uid_not_bool(cls, v: Any) -> Any:
        """Refuse ``true``/``false``: lax int coercion would make ``true`` uid 1.

        Numeric strings (from the environment) still validate as ints.
        Pinned by tests/unit/test_prismind_settings.py::test_peer_uid_bool_refused.
        """
        if isinstance(v, bool):
            raise ValueError("prismind_peer_uid must be an integer uid, not a boolean")
        return v

    unrealwise_url: str = Field(default="http://localhost:8005")
    unrealwise_timeout: float = Field(default=120.0)

    conclair_url: str = Field(default="http://localhost:8115")
    conclair_timeout: float = Field(default=30.0)
    # T-chatroom-relay-authenticated-post v3 §1: Conclair's Unix-socket app,
    # the only surface that accepts ``authenticated_principal`` and the relay
    # route. Empty: this instance writes no principal, and a write that
    # would carry one fails instead of dropping it.
    conclair_principal_socket: str = Field(default="")
    # The one principal (``google:<verified email>``) allowed to call
    # ``chatroom_relay_post``, and confined to it (M-4). Empty: every relay
    # is refused (fail-closed).
    chatroom_relay_principal: str = Field(default="")
    # T-oauth-principal-allowlist (design v6 msg-3064): path of the host file
    # listing the ``google:<email>`` principals the OAuth instance accepts,
    # one per line, read on every MCP request (magickit.mcp.principal_allowlist).
    # Empty: the eight allowlist-protected MCP methods are refused for every
    # principal (fail-closed); token issuance and the other MCP methods are
    # outside the allowlist's guarantee. Production
    # points it at /etc/magickit/oauth-principals
    # (docs/runbooks/principal-offboarding.md).
    oauth_principals_file: str = Field(default="")

    # T-chatroom-ops-pass-identity PR-A1: the registry sender
    # (core/identity_registry_sender.py). Off by default. This comment is the
    # one place the enable conditions are written (design v2.1 msg-3927;
    # Takahito's ruling msg-3875 withdrew D-3 / PR-A3, so Conclair's requests
    # 1/2 and PR-A3 are no longer prerequisites). Turning it on is a
    # production config change made on ONE instance only, once all four hold:
    #   (1) b0ae02e (``list_identities``, prismind#73) is an ancestor of, or
    #       equal to, production Prismind's deployed_sha
    #       (``git merge-base --is-ancestor b0ae02e <deployed_sha>``);
    #   (2) production Magickit contains this sender (PR-A1);
    #   (3) Conclair's ``PUT /v1/identities`` (conclair#44) is in production;
    #   (4) Takahito's instruction for the production enable -- and for any
    #       extra deploy it needs -- has been confirmed (ADR-24); msg-3875
    #       sets the work scope and is not that instruction.
    conclair_identity_sync_enabled: bool = Field(default=False)
    # Persisted ``{generation, sha256}``; the OS lock file is ``<path>.lock``.
    conclair_identity_sync_state_path: str = Field(
        default="data/conclair_identity_sync.json"
    )
    # Change-detection interval (not a sync-completion guarantee) and the
    # periodic resend interval of Conclair #44's sender contract.
    conclair_identity_sync_poll_seconds: float = Field(default=30.0, gt=0)
    conclair_identity_sync_resend_seconds: float = Field(default=600.0, gt=0)

    # spirrow-codepyxis T-codepyxis-v1 stage 3: CodePyxis's Unix socket
    # (``magickit.mcp.tools.codepyxis``). Empty: the seven codepyxis_* tools
    # answer CodePyxisNotConfigured and service_health reports it disabled.
    # Production sets ``codepyxis.socket`` in config/magickit_config.yaml.
    codepyxis_socket: str = Field(default="")
    codepyxis_timeout: float = Field(default=30.0, gt=0)

    # Quota observation, stage 1 (core/quota_codex_collector.py, thread
    # T-quota-samples-codex-collector msg-2950). ``off`` (the default) or no
    # sessions dir = INV-0: nothing starts, nothing is scanned or written.
    # ``once`` = one run at startup inside the service (the first manual run
    # after deploy); ``scheduled`` = every interval, plus the daily report.
    # Turning ``scheduled`` on is a human step after that first run.
    quota_observe_codex_mode: Literal["off", "once", "scheduled"] = Field(default="off")
    quota_observe_codex_sessions_dir: str = Field(default="")
    # Provisional until check 6 (msg-2950): which account's quota this is.
    quota_observe_codex_quota_target: str = Field(default="codex-pro-main")
    quota_observe_codex_target_provisional: bool = Field(default=True)
    quota_observe_claude_quota_target: str = Field(default="claude-max-main")
    # Label strings are checked at collector start (a bad one disables only
    # the collector); a non-string value fails Settings validation here.
    quota_observe_host: str = Field(default="services")
    quota_observe_interval_minutes: int = Field(default=15, gt=0)
    # One run's limit. Not to be loosened to let a slow scan pass: past it,
    # the 8-day scan range goes back to the parent thread (msg-2950).
    quota_observe_run_timeout_seconds: int = Field(default=300, gt=0)

    # Tier-C rules (六ヶ条) source: the spirrow-docs checkout Prismind syncs
    # (T-tierc-rules-served-by-magickit rev.2 msg-2476 §1). Empty dir = not
    # configured: every read answers TierCRulesUnavailable(not_configured).
    # Read only with rev-parse / merge-base / cat-file; see
    # core/tierc_rules_source.py.
    tierc_docs_dir: str = Field(default="")
    tierc_docs_ref: str = Field(default="origin/main")
    tierc_docs_path: str = Field(default=TIERC_DEFAULT_PATH)

    # Database
    db_path: str = Field(default="data/magickit.db")

    # Logging
    log_level: str = Field(default="INFO")
    log_format: str = Field(default="json")

    # Task Queue
    task_max_concurrent: int = Field(default=5)
    task_default_priority: int = Field(default=5)
    task_max_retries: int = Field(default=3)

    # Phase 2: Authentication
    jwt_secret: str = Field(default="change-me-in-production-use-strong-secret")
    jwt_algorithm: str = Field(default="HS256")
    jwt_expire_minutes: int = Field(default=60)
    jwt_refresh_expire_days: int = Field(default=7)
    auth_enabled: bool = Field(default=True)

    # Phase 2: Webhook settings
    webhook_timeout: float = Field(default=20.0)
    webhook_max_retries: int = Field(default=3)

    # Phase 2: WebSocket settings
    ws_heartbeat_interval: int = Field(default=30)

    # MCP Server settings
    mcp_port: int = Field(default=8114)

    # Project archive settings
    archive_path: str = Field(default="data/archives")

    # Chatroom "design-decide naysayer gate" (binding design threads tagged
    # with `naysayer_gate_tag` may only be closed when a fresh independent
    # naysayer review approves, or a human override is supplied). See
    # src/magickit/mcp/tools/chatroom.py for the enforcement.
    naysayer_gate_enabled: bool = Field(default=True)
    naysayer_gate_tag: str = Field(default="gate:naysayer")
    # v1 identification of the independent naysayer is a configurable
    # allowlist (no Prismind independence_class read path exists yet; migrate
    # to `independence_class == "independent"` when one lands). Authors in
    # this list are treated as the independent naysayer whose review the gate
    # requires.
    naysayer_identities: list[str] = Field(default_factory=lambda: ["Einstein"])

    # Close carve-out (4) ``settled_disposition`` (mindwire
    # T-done-disposition-auto-close msg-8185 / msg-8218 §3; see
    # src/magickit/mcp/settled_disposition.py).
    #
    # ``settled_close_closers`` is the only switch, and it ships empty: with no
    # closer named, every request for the carve-out is refused, whoever asks.
    # It is not enough to leave the closer unregistered in Prismind -- the
    # closeable_roles stage exempts unregistered authors for legacy traffic,
    # so "nobody registered" would not have meant "nobody can". Naming a closer
    # here is the Tier-C enablement decision (closes are not reopenable), and
    # the carve-out additionally requires that closer to be a registered
    # closeable_roles identity.
    settled_close_closers: list[str] = Field(default_factory=list)
    # How long a proposer's done must stand unanswered before it may be closed.
    settled_close_grace_seconds: int = Field(default=24 * 60 * 60, gt=0)

    @field_validator("settled_close_closers")
    @classmethod
    def _closers_are_exact_names(cls, value: list[str]) -> list[str]:
        # The allowlist is matched by exact equality against the caller's
        # author. A blank or space-padded entry can never match anyone, so it
        # would leave the named closer silently unable to close: refuse it at
        # load time instead.
        for name in value:
            if not name or name != name.strip():
                raise ValueError(
                    f"settled_close.closers entry {name!r} is blank or has "
                    "surrounding whitespace; it would never match an author."
                )
        return value

    # System-alert self-close carve-out (SpirrowGames/spirrow-magickit#180,
    # design T-system-alert-self-close-carve-out v0.3; see
    # src/magickit/mcp/system_alert_self_close.py). Ships disabled.
    #
    # ``enabled`` is honoured only as the bool ``True``. Any other value
    # (``"true"``, ``1``, null) is read as False with a warning instead of
    # failing the whole load (#180 condition 1: a non-bool value means the
    # carve-out does not apply). Pinned by
    # tests/unit/test_system_alert_self_close.py::test_a_non_bool_enabled_loads_as_false.
    #
    # ``closers`` and ``kinds`` are the approved allow-lists. Widening either
    # is outside the approval (mindwire msg-11860) and goes back to a human.
    # Their shapes are checked at every level at load time, so a scalar such
    # as ``refs: origin/main`` can never reach a substring ``in`` (design v0.2
    # Obj-1-2); pinned by
    # tests/unit/test_system_alert_self_close.py::test_a_malformed_kinds_block_is_refused.
    system_alert_self_close_enabled: bool = False
    system_alert_self_close_closers: list[str] = Field(
        default_factory=lambda: ["orchestrator"]
    )
    system_alert_self_close_kinds: dict[str, dict[str, list[str]]] = Field(
        default_factory=lambda: {
            "gate-bootstrap": {
                "verdicts": ["declared", "stale_worktree"],
                "refs": ["worktree", "origin/HEAD", "origin/main", "origin/develop"],
            }
        }
    )

    # ``principals`` binds each closer to the verified caller principal
    # (``google:<verified email>``) that alone may use the carve-out under
    # that name (PR-gate #188 round 2). Empty by default, so nothing is
    # admitted until a person configures it. Pinned by
    # tests/unit/test_system_alert_self_close.py::test_a_malformed_principals_block_is_refused.
    system_alert_self_close_principals: dict[str, str] = Field(default_factory=dict)

    # ``confined_principals`` (design T-system-alert-self-close-carve-out v0.4
    # Obj-2-1, v0.5 Obj-3-1): verified principals that are confined, always,
    # to the self-close carve-out. Their credential may call
    # ``chatroom_close_thread`` and nothing else (no other tool, resource or
    # prompt: ``magickit.mcp.confined_principal``), and inside that tool only
    # a close the carve-out admitted goes through. The confinement does not
    # depend on ``enabled`` or on ``principals``, so disabling the carve-out
    # or dropping a principal from ``principals`` never turns its credential
    # back into an ordinary one. Empty by default: nobody is confined and
    # nothing changes. Two combinations are load errors (``_self_close_
    # principals_are_confined`` below): a ``principals`` value that is not
    # listed here, and an entry equal to ``chatroom_relay_principal``.
    # Pinned by
    # tests/unit/test_confined_principal.py::test_a_bound_principal_that_is_not_confined_is_a_load_error
    # and ::test_a_confined_relay_principal_is_a_load_error.
    #
    # What load errors cannot guard: restoring a config without this entry,
    # or a binary older than this field, while the principal can still
    # authenticate. The runbook forbids both
    # (docs/runbooks/system-alert-self-close-confinement.md).
    system_alert_self_close_confined_principals: list[str] = Field(default_factory=list)

    @field_validator("system_alert_self_close_confined_principals", mode="before")
    @classmethod
    def _self_close_confined_are_well_formed(cls, value: Any) -> Any:
        if type(value) is not list:
            raise ValueError(
                "system_alert_self_close.confined_principals must be a list of "
                f"verified principals, not {type(value).__name__}."
            )
        for item in value:
            if type(item) is not str or not item or any(c.isspace() for c in item):
                raise ValueError(
                    f"system_alert_self_close.confined_principals entry {item!r} "
                    "must be a non-empty principal without whitespace."
                )
        return value

    @model_validator(mode="after")
    def _self_close_principals_are_confined(self) -> "Settings":
        confined = set(self.system_alert_self_close_confined_principals)
        unconfined = sorted(
            closer
            for closer, principal in self.system_alert_self_close_principals.items()
            if principal not in confined
        )
        if unconfined:
            raise ValueError(
                "system_alert_self_close.principals binds "
                f"{unconfined} to a principal that is not in "
                "system_alert_self_close.confined_principals; a principal that "
                "may use the carve-out must be confined to it."
            )
        relay = self.chatroom_relay_principal
        if relay and relay in confined:
            raise ValueError(
                "system_alert_self_close.confined_principals may not contain "
                "chatroom_relay_principal; the relay credential and the "
                "sweeper credential must be different principals."
            )
        return self

    @field_validator("system_alert_self_close_principals", mode="before")
    @classmethod
    def _self_close_principals_are_well_formed(cls, value: Any) -> Any:
        def token(item: Any) -> bool:
            return type(item) is str and item != "" and not any(c.isspace() for c in item)

        if type(value) is not dict:
            raise ValueError(
                "system_alert_self_close.principals must be a mapping of closer -> "
                f"verified principal, not {type(value).__name__}."
            )
        for closer, principal in value.items():
            if not token(closer) or not token(principal):
                raise ValueError(
                    f"system_alert_self_close.principals entry {closer!r}: {principal!r} "
                    "must map a non-empty name to a non-empty principal, both "
                    "without whitespace."
                )
        return value

    @field_validator("system_alert_self_close_enabled", mode="before")
    @classmethod
    def _self_close_enabled_is_a_real_bool(cls, value: Any) -> bool:
        if type(value) is bool:
            return value
        _config_logger.warning(
            "system_alert_self_close.enabled is not a bool (%r); "
            "the carve-out stays disabled.",
            value,
        )
        return False

    @field_validator("system_alert_self_close_closers", mode="before")
    @classmethod
    def _self_close_closers_are_exact_names(cls, value: Any) -> Any:
        if type(value) is not list:
            raise ValueError(
                "system_alert_self_close.closers must be a list of names, "
                f"not {type(value).__name__}."
            )
        for name in value:
            # Any whitespace, not only surrounding: the trailer's author is a
            # non-whitespace token, so a spaced name could never match it
            # (PR-gate #188 round 1 objection 4).
            if type(name) is not str or not name or any(c.isspace() for c in name):
                raise ValueError(
                    f"system_alert_self_close.closers entry {name!r} is not a "
                    "non-empty name without whitespace; the trailer could never "
                    "carry it, so it would never match an author."
                )
        return value

    @field_validator("system_alert_self_close_kinds", mode="before")
    @classmethod
    def _self_close_kinds_are_well_formed(cls, value: Any) -> Any:
        def token(item: Any) -> bool:
            return type(item) is str and item != "" and not any(c.isspace() for c in item)

        if type(value) is not dict:
            raise ValueError(
                "system_alert_self_close.kinds must be a mapping of kind -> "
                f"{{verdicts, refs}}, not {type(value).__name__}."
            )
        for kind, spec in value.items():
            if not token(kind):
                raise ValueError(
                    f"system_alert_self_close.kinds key {kind!r} must be a "
                    "non-empty str without whitespace."
                )
            if kind == "system-alert":
                raise ValueError(
                    "system_alert_self_close.kinds may not use 'system-alert' as a kind."
                )
            if type(spec) is not dict or set(spec) != {"verdicts", "refs"}:
                raise ValueError(
                    f"system_alert_self_close.kinds.{kind} must be a mapping with "
                    "exactly the keys verdicts and refs."
                )
            for field in ("verdicts", "refs"):
                items = spec[field]
                if type(items) is not list or not items or not all(token(i) for i in items):
                    raise ValueError(
                        f"system_alert_self_close.kinds.{kind}.{field} must be a "
                        "non-empty list of non-empty str without whitespace, "
                        f"not {items!r}."
                    )
        return value

    # Authors whose chatroom writes must carry both ``role`` and
    # ``embodiment`` (spirrow-magickit T-reject-fermi-posts-without-role-
    # embodiment D1; design spirrow-mindwire T-fermi-declares-role).
    # Matched against the caller's ``author`` after strip + casefold on both
    # sides; no identity lookup is involved. YAML key:
    # ``role_embodiment_required_authors``.
    role_embodiment_required_authors: list[str] = Field(
        default_factory=lambda: ["Fermi"]
    )

    @field_validator("role_embodiment_required_authors")
    @classmethod
    def _required_authors_not_blank(cls, value: list[str]) -> list[str]:
        # A blank entry would match a blank author and nothing else, which is
        # never what the operator meant: refuse it at load time.
        for name in value:
            if not name.strip():
                raise ValueError(
                    "role_embodiment_required_authors has a blank entry; "
                    "it would never match a real author."
                )
        return value

    @field_validator("settled_close_grace_seconds", mode="before")
    @classmethod
    def _grace_is_not_a_bool(cls, value: Any) -> Any:
        # Pydantic's lax int accepts a bool (True -> 1), so
        # ``grace_seconds: true`` would load as a one-second grace.
        if isinstance(value, bool):
            raise ValueError("settled_close.grace_seconds must be an integer, not a bool.")
        return value

    # 判断ページの「次の担当」に出す identity。**スレッドの発言者ではなく、
    # Takahito が誰にタスクを回してよいかのリスト。** カードが彼に回った時点で
    # 彼は誰にでも回せる ∴ 出どころはスレッドの状態ではなく設定。
    #
    # 発言者から作っていた頃は、材料付きスレッド 20 本の実測で `pr-gate-relay`
    # (129 発言) / `orchestrator` / `operator-lane` が候補に混ざっていた —
    # 機械側の役に人の判断を手渡せる形だった。逆に `Fermi` はどのスレッドでも
    # 発言していないので、設定に書かない限り永久に選べなかった。
    #
    # ここに書いても Prismind に未登録の名前は `_participant_choices_registered`
    # (D-36 / D-38 fail-closed) が落とす。このリストは候補の**出どころ**であって
    # 認可ではない。
    decision_next_participant_choices: list[str] = Field(
        default_factory=lambda: ["Bohr", "Heisenberg", "Einstein", "Fermi", "human"]
    )

    # 「次の担当」の既定値 (web/decision_next.py)。選択肢ごとに「選んだら次に
    # 動くのは誰か」を Lexora light で推定し、選んだ選択肢に合わせて select を
    # 切り替える。Takahito の要求 (2026-12-06):「NEXT は僕の裁定時点で決まって
    # いる。デフォルト値を入れて、変えたいときは手で変える」。
    #
    # 推定であって決定ではない: 送る前に人が見て変えられる select の初期値に
    # しか使わない。実測 (過去の裁定 53 件、選んだ選択肢と実際の宛先の一致):
    # 全期間 70%、2026-10-15 以降の 15 件で 73%。スレッドの形 (駐機者 / owner /
    # 直前に作業していた人) だけからの推定は 45% だった ∴ 選択肢の中身を読む。
    decision_next_hint_enabled: bool = Field(default=True)
    # Lexora 1 回の上限。実測は 1 件 3 秒前後。材料が届いた時点で裏で作るので、
    # 人を待たせるのは下の wait_seconds だけ。
    decision_next_hint_timeout_seconds: float = Field(default=30.0, gt=0)
    # 推定がまだ無い材料を画面で開いたとき、推定を待つ上限。超えたら推定は裏で
    # 続け、今回は下の fallback で描く (次に開いたときには入っている)。
    decision_next_hint_wait_seconds: float = Field(default=6.0, ge=0)
    # 判例のヒント (web/decision_precedent_hints.py、T-precedent-hints-on-
    # decision-cards)。Lexora light で判例を照合する。**既定は false**: 設計
    # v2〜v4 の「light の評価」に通った PR で true にする。定型文 (R6 /
    # absent_next) は LLM を使わないので、この設定に関係なく出る。
    decision_precedent_hint_enabled: bool = Field(default=False)
    decision_precedent_hint_timeout_seconds: float = Field(default=30.0, gt=0)
    decision_precedent_hint_wait_seconds: float = Field(default=6.0, ge=0)
    # 推定の候補と、モデルに渡す役割の説明。**Prismind の persona_description は
    # 使えない** (Heisenberg は "Heisenberg persona" としか書いていない)。
    # Fermi と human を入れないのは、`NEXT: Fermi` / `NEXT: human` はループを
    # 止める宛先で、既定値にすると触らずに送ったときに止まるから (実測でも
    # 過去の裁定で人が Fermi に回したことは無い)。
    # ここに書いても `decision_next_participant_choices` に無い名前・Prismind に
    # 未登録の名前は候補にならない (select に無い値を既定にしない)。
    decision_next_roles: dict[str, str] = Field(
        default_factory=lambda: {
            "Bohr": (
                "designer and owner of the plan. Revises specs, designs and ADRs, "
                "records decisions, files follow-up threads or issues, confirms the "
                "result after someone else acted (for example after a person merged "
                "a pull request or changed a setting) and closes the thread, and "
                "decides what comes next."
            ),
            "Heisenberg": (
                "implementer. Changes code or configuration in a repository: writes "
                "and edits code, opens or updates pull requests, fixes review "
                "findings, runs builds and tests, and investigates by running "
                "things on a host."
            ),
            "Einstein": (
                "independent reviewer. Acts next only when the option asks for a "
                "new review or gate verdict on a specific pull request or plan."
            ),
        }
    )
    # 推定が無いとき (材料が無い / 古い / 推定に失敗した / 自由記述だけで送る)
    # の既定: このうちスレッドで**最後に発言した人** (= 直前に作業していた人)。
    # naysayer を入れないのは、作業者ではなく作業を止めて人に回した側だから。
    decision_next_fallback_authors: list[str] = Field(
        default_factory=lambda: ["Bohr", "Heisenberg"]
    )

    # 判断ページでラベルを付ける対象になる、エスカレーションの author
    # (T-decision-page-escalation-feedback-label msg-1451)。
    #
    # **3 役の identity を増やしたら、ここにも足す。** 足し忘れると、その
    # identity のエスカレーションにはラベル欄が出ない (欄が出ないだけで、
    # データは汚れない — relay を拾う逆向きの外れより安全なので許容する)。
    #
    # Conclair には participant 一覧が無い (msg-1450 P-L5) ∴ relay / bot
    # (`pr-gate-relay` / `conductor-relay` / `ci-window-state` …) と 3 役を
    # 分けるのはこのリストだけ。``decision_next_participant_choices`` と
    # 中身が今たまたま近くても共有しない: あちらは「回答で handoff できる
    # 相手」で ``human`` を含む。共有すると handoff 先を変えただけでラベルの
    # 母集団が黙って変わる。
    escalation_label_authors: list[str] = Field(
        default_factory=lambda: ["Bohr", "Einstein", "Heisenberg", "Fermi"]
    )

    # 判断ページの「簡潔版」ボタン。人がボタンを押したときだけ走る ∴ 既定は
    # 有効 (digest の sweeper が既定 off なのは、誰も頼んでいないのに GPU を
    # 使い始める唯一のものだったから。こちらは押されるまで何もしない)。
    decision_summary_enabled: bool = Field(default=True)
    # `lexora_timeout` の 240s は重い文書処理向けの天井。要約は人が押して
    # 待っている ∴ 継承しない。実測 (Qwen3.8-27B / 12.5k tokens 入力) は
    # 7 秒台で、材料だけを渡す本用途はさらに小さい。
    decision_summary_timeout_seconds: float = Field(default=90.0)
    # 要約なので入力より短くなるのが前提。詰まったときに長文を吐いて時間を
    # 使い切るのを防ぐ上限でもある。
    decision_summary_max_tokens: int = Field(default=1200)

    # Ops view: how long a project may go without any chatroom activity or
    # loop heartbeat before the page calls it stalled. Long enough to sit
    # through an implementation turn (minutes) plus a slow review, short
    # enough that "it died overnight" is not discovered the next morning.
    # This is a *suspicion* threshold, not a fact -- see web/ops.py.
    ops_stall_minutes: int = Field(default=30)

    # 停止ページ (`/dashboard/stops`)。「動きなし」の判定そのものは上の
    # ``ops_stall_minutes`` を使う (全ページで 1 つ)。ここにあるのは表示だけ:
    # 動きなしがこの時間を超えた行を注意の色にする。
    stops_long_stall_hours: int = Field(default=24, ge=1)
    # 送り元 (stall ledger の報告元 host) の役割の表示名。host 名 → 説明。
    # 無い host は「停止監視の報告元」と出す (推測で埋めない)。
    stops_source_roles: dict[str, str] = Field(default_factory=dict)

    # Board (`/dashboard/decisions`): how far back the 完了 column looks.
    # The column is not a log -- it exists so that acting on a card gives
    # visible feedback that it left the board, and so a card that vanished
    # because *someone else* moved it is still findable for a while. A week
    # covers "what happened while I was away" without turning the board
    # into an archive nobody scrolls.
    board_done_days: int = Field(default=7)

    # Board (`/dashboard/decisions`) — マージ (merge) lane.
    # ----------------------------------------------------
    #
    # T-merged-to-main-without-gate-artifact (Bohr msg-829 §5) closes the
    # prospective side of the failure: a merge into `main` never fired the
    # independent naysayer because the ledger stream that would carry it
    # was never opened. The board's マージ lane makes 「未依頼」 (un-
    # requested) visible per open PR, so no live PR can escape it.
    #
    # `board_pr_repo_allowlist` is a hard-coded list (owner, repo) rather
    # than repo discovery for one reason: 「測ってから足す」 -- we count
    # the API cost only for repos we're sure carry PRs that merit the
    # naysayer, and voxelworld / playproof / phanthand are explicitly
    # excluded until measured (msg-829 §4). The value is `list[str]` with
    # `owner/repo` grammar because YAML doesn't cleanly express tuples.
    #
    # Default is the six-repo production allowlist below; empty list
    # (via `board.pr_repo_allowlist: []` in YAML) disables the lane
    # entirely (skips all GitHub calls). Dev hosts without the implementer
    # PAT should override to the empty list in their YAML to avoid the
    # 401-driven outage notices the production default would otherwise
    # produce. The default was set at the six-repo list rather than the
    # empty list because production is the primary consumer and asking
    # every deployment YAML to enumerate the same six entries would move
    # the drift risk (dual-management) into every operator's config.
    board_pr_repo_allowlist: list[str] = Field(
        default_factory=lambda: [
            "SpirrowGames/spirrow-magickit",
            "SpirrowGames/spirrow-conclair",
            "SpirrowGames/spirrow-lexora",
            "SpirrowGames/spirrow-cognilens",
            "SpirrowGames/spirrow-prismind",
            "SpirrowGames/spirrow-mindwire",
        ]
    )

    # UI poll interval (seconds) and data refresh interval (seconds) — the
    # (a) branch of Bohr msg-823 §5. The UI polls fast so drag/drop stays
    # snappy; the underlying data (which costs GitHub API calls) refreshes
    # far less often. The two are unlinked on purpose: coupling them would
    # blow through the rate-limit budget on the first user who opened the
    # board on a second monitor.
    # ``ge=1``: the value lands in the board's ``hx-trigger="every Ns"``,
    # and 0 would have every open tab re-render back to back.
    board_ui_poll_seconds: int = Field(default=20, ge=1)
    board_pr_refresh_seconds: int = Field(default=300)
    # マージ lane on the board. Off by default (Takahito 2026-10-04): a merge into a protected
    # branch is requested by opening the PR and is carried by the PR list (`/dashboard/prs`),
    # so it is not a to-do item. Same rule as mindwire msg-4361 ("main へのマージは判断点から
    # 外す"). The lane code stays; ``board.merge_lane: true`` turns it back on.
    board_merge_lane_enabled: bool = Field(default=False)
    # verimend の status API (``GET /attention``) の base URL。board は描くたびに
    # 1 回読み、開いている区間をカードに、閉じた区間を完了列に写す
    # (``magickit.web.board_verimend``)。空文字なら読まない (verimend のカードも
    # notice も出ない)。既定を空にしているのは、``Settings()`` を直に作る
    # テストや開発機が、無いサービスを毎回叩いて「読めない」notice を出さない
    # ため。本番は ``config/magickit_config.yaml`` の ``board.verimend_url`` で入れる。
    # 同じ値を ``service_health`` の verimend 項目 (``GET /health``) と
    # ``get_reconciliation_status`` (``GET /runs/latest``) も使う
    # (``magickit.mcp.tools.verimend``)。空なら health は ``disabled``、
    # status は ``not_configured``。名前の ``board_`` は設定互換のため残す。
    board_verimend_url: str = Field(default="")
    board_verimend_timeout: float = Field(default=5.0, gt=0)

    # Chatroom ページ (`/dashboard/chatroom`) の一覧の NEXT。Conclair のスレッド
    # 一覧は次の担当を持たない ∴ open のスレッドの最後の発言を読むしかない
    # (``get_thread`` 1 本 = 全発言)。キャッシュ (``last_msg_id`` が変わるまで) が
    # 空のときに Conclair へ一度に押し寄せないよう、3 つで抑える:
    # - next_concurrency: 同時に読む本数
    # - next_initial: 一覧を出す前に読む本数 (最近動いた順の先頭から)。
    #   残りは「NEXT 未取得」で出し、行が見えたとき (スクロール) に 1 本ずつ読む。
    #   「自分宛て」の絞り込みは全部が要るので、こちらは上限なしで読む
    # - next_budget_seconds: 一覧を出す前に待つ上限。超えた分も「未取得」になる
    chatroom_view_next_concurrency: int = Field(default=6, ge=1)
    chatroom_view_next_initial: int = Field(default=40, ge=0)
    chatroom_view_next_budget_seconds: float = Field(default=8.0, gt=0)

    # PR 一覧 (`/dashboard/prs`) — every open PR in the org, not the
    # board's allowlist. Two tables: gate 済 (the next click is merge) and
    # 停滞 (no update for `prs_stale_hours`). The board asks "what is
    # waiting for me right now"; this page asks "what is sitting open",
    # which is a question about the whole org by nature -- a PR in a repo
    # nobody put on a list is exactly the one that gets forgotten.
    #
    # `prs_exclude_repos` names repos (bare names inside `prs_org`, or
    # `owner/repo`) that the search skips. It exists for repos whose open
    # PRs are known dead weight (thirdy-sandbox: 143 PRs untouched since
    # 2026-03) and would otherwise bury every live row. The page prints the
    # list, so a hidden repo stays visible as hidden.
    prs_org: str = Field(default="SpirrowGames")
    prs_stale_hours: float = Field(default=24)
    prs_exclude_repos: list[str] = Field(default_factory=lambda: ["thirdy-sandbox"])
    # マージ待ち is not only gate 済: some PRs wait for a human merge and no
    # gate will ever speak on them (web/prs.py, "PRs the gate does not
    # cover"). Two ways a PR says so:
    #
    # `prs_release_heads` -- head branches whose PRs are releases (the
    # integration branch being promoted, `develop` -> `main`). Matched
    # exactly, and only when the head lives in the base repository.
    #
    # `prs_merge_assignees` -- GitHub logins; a PR assigned to one of them
    # is asking that person to merge it. Empty by default: whose request
    # queue this page is belongs to the deployment, not to the code.
    prs_release_heads: list[str] = Field(default_factory=lambda: ["develop"])
    prs_merge_assignees: list[str] = Field(default_factory=list)
    # Who owns an open PR into an unprotected base (web/develop_prs.py).
    # `prs_ownership_command` is the argv of mindwire's `pr-ownership`
    # (no shell; `--pr` / `--projects` are appended), `prs_ownership_projects`
    # the chatroom projects it searches. Either empty -> every such PR reads
    # as 読み取り失敗 (fail-closed), never as "nobody owns it".
    prs_ownership_command: list[str] = Field(default_factory=list)
    prs_ownership_projects: list[str] = Field(default_factory=list)

    # knowledge_add / knowledge_delete (mcp/tools/knowledge.py) may touch
    # only these Prismind categories. The rest are records that Magickit's
    # own tools write in a fixed shape and read back by category
    # (decision / velocity / milestone / quality_gate / task / precedent ...);
    # a hand-written row there would be read as a real record. Chatroom
    # spirrow-magickit T-knowledge-category-voxel-mesh-inspection msg-2417.
    # An explicit empty list (YAML ``knowledge.writable_categories: []``)
    # turns writing and deleting off.
    knowledge_writable_categories: list[str] = Field(
        default_factory=lambda: [
            "問題解決",
            "技術Tips",
            "ベストプラクティス",
            "落とし穴",
            "設計パターン",
            "その他",
            "voxel-mesh-inspection",
        ]
    )
    # Opt-in categories: a knowledge search returns rows of these only when
    # the caller names that category. Every search that leaves the category
    # empty (knowledge_search, research_and_summarize, generate_with_context,
    # resume / begin_task, ...) leaves them out. They stop pushing other
    # knowledge out of the results only where Prismind takes
    # ``exclude_categories`` (status ``server``); with an older Prismind they
    # are dropped after Prismind's own cut to ``limit``, so a result can be
    # short (status ``post_filter``). The rule lives in
    # PrismindAdapter (adapters/prismind.py). Separate from
    # writable_categories: one says who may write, this says who is searched
    # by default. Chatroom spirrow-magickit
    # T-knowledge-category-voxel-mesh-inspection-opt-in. An explicit empty
    # list (YAML ``knowledge.opt_in_categories: []``) turns it off.
    knowledge_opt_in_categories: list[str] = Field(
        default_factory=lambda: ["voxel-mesh-inspection"]
    )

    @field_validator("knowledge_opt_in_categories", mode="before")
    @classmethod
    def _opt_in_is_a_list_of_names(cls, value: Any) -> Any:
        # A bare string would otherwise be refused only by pydantic's list
        # check; a blank entry can never match a category. Both refused at
        # load time (tests/unit/test_knowledge_opt_in.py::
        # test_yaml_opt_in_refuses_malformed_values).
        if not isinstance(value, (list, tuple)):
            raise ValueError(
                "knowledge.opt_in_categories must be a list of category names"
            )
        for name in value:
            if not isinstance(name, str) or not name.strip() or name != name.strip():
                raise ValueError(
                    f"knowledge.opt_in_categories entry {name!r} is not a "
                    "non-blank category name without surrounding whitespace"
                )
        return list(value)
    # How long one GitHub read is reused. The page polls far more often
    # than this; each poll re-renders the cached result so the relative
    # ages keep moving without spending API calls.
    prs_refresh_seconds: int = Field(default=300)

    # Chatroom thread digests. Magickit is the producer (Cognilens -> Lexora
    # `light`); Conclair stores and renders. See core/digest_producer.py.
    #
    # Two enable flags, not one, because they are two different risks:
    # unattended GPU use (the sweeper) and attended GPU use (the button).
    # Shipping the sweeper off and the button on is what makes the feature
    # evaluable before it is trusted.
    # --- deploy approval from the dashboard ------------------------------
    #
    # Tailnet logins allowed to approve a deploy from `/dashboard/deploys`
    # (`web/identity.py` explains why a header is evidence at all). Empty
    # by default and empty is a real answer: a deployment that has not
    # named anyone gets the page it had before, read-only, rather than one
    # that anybody on the tailnet can press. A tagged device such as the
    # development loop has no user login and so can never appear here.
    deploy_approver_logins: list[str] = Field(default_factory=list)

    # T-human-work-labels-and-discretion-precedents B-2: the most discretion
    # precedents that may be active at once. Only a transition that raises
    # the active count (candidate -> active) is refused at this limit.
    precedents_max_active: int = Field(default=30, ge=0)

    # T-human-work-labels-and-discretion-precedents B-4: tailnet logins
    # allowed to approve / reject / withdraw / promote a discretion precedent
    # from `/dashboard/precedents`. A key of its own, not shared with
    # `deploy_approver_logins`, so adding a deploy approver does not widen who
    # may approve precedents (design v1 B-4, msg-2312). Empty by default, and
    # empty means the page is read-only.
    precedents_approver_logins: list[str] = Field(default_factory=list)

    # ADR-2026-10-09-23 unit 4, Magickit side (D10 tag path, D12 switch
    # reports, D13 reservations). One switch for all of it. OFF by default,
    # and OFF means INV-0: the executor tools are *not registered* (not
    # registered-and-refusing), so the MCP tool list is exactly what it was
    # before this unit existed. See magickit/mcp/tools/executor.py.
    executor_pool_enabled: bool = Field(default=False)
    # The repository whose `executor/vX.Y.Z` tags the executors follow
    # (D10/D11). Read only when executor_pool_enabled is true.
    executor_tag_repo: str = Field(default="SpirrowGames/spirrow-mindwire")
    # Name of the environment variable holding the token that creates the
    # tags. That identity must be the bypass actor of
    # config/github/executor-tags-create.ruleset.json, or GitHub refuses
    # the ref. Read only when executor_pool_enabled is true.
    executor_tag_pat_env: str = Field(default="GITHUB_MCP_PAT_IMPLEMENTER")

    # T48 stage 1 (spirrow-magickit/T-T48-stage1-identity-exclusive-claim):
    # identity exclusive claim. OFF by default, and OFF means the claim tools
    # are *not registered* (same shape as executor_pool_enabled's INV-0).
    # Pin: tests/unit/test_identity_claim.py::test_tools_absent_when_disabled.
    identity_claim_enabled: bool = Field(default=False)
    # Read-time liveness: a claim whose last heartbeat (or claim time) is
    # older than this is reported ``unknown``. Display only -- nothing is
    # released or changed because of it.
    identity_claim_stale_seconds: int = Field(default=300, gt=0)

    # 停止監視 (stall ledger) の途絶を Discord に知らせる watcher
    # (core/stop_ledger_watch.py)。URL は秘密なので YAML (repo に入る) ではなく
    # env ``MAGICKIT_STOP_LEDGER_DISCORD_WEBHOOK_URL`` で渡すのが本筋
    # (YAML の ``stop_ledger.discord_webhook_url`` も読む)。未設定なら watcher は
    # 回るが何も送らない。
    stop_ledger_discord_webhook_url: str | None = Field(default=None)
    # 正の値に限る: 0 以下だと ``watch_forever`` の sleep / wait_for が即座に
    # 終わり、失敗ログを出し続ける空回りになる。bool も拒否する (lax int だと
    # ``true`` が 1 秒になる)。Pinned by
    # ``tests/unit/test_stop_ledger_watch_interval_config.py``.
    stop_ledger_watch_interval_seconds: int = Field(default=300, gt=0)

    @field_validator("stop_ledger_watch_interval_seconds", mode="before")
    @classmethod
    def _watch_interval_is_not_a_bool(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError(
                "stop_ledger.watch_interval_seconds must be an integer, not a bool."
            )
        return value

    digest_on_demand_enabled: bool = Field(default=True)
    # The only thing in Magickit that would start consuming the local GPU
    # with nobody asking, on the same card as the loop that writes code.
    digest_sweeper_enabled: bool = Field(default=False)
    digest_sweep_interval_minutes: int = Field(default=15)

    # Whether the sweeper must find the GPU quiet before each cycle, and what
    # "quiet" means. See core/gpu_gate.py for why the signal is vLLM's own
    # request gauges rather than nvidia-smi, and why an unreadable probe
    # counts as busy.
    #
    # Defaults to True, so turning the sweeper on does not also mean opting
    # into unconditional GPU use -- the two questions ("may it run at all",
    # "may it run now") stay separately answerable, the same split as
    # on_demand_enabled vs sweeper_enabled one field above.
    digest_sweeper_gpu_idle_only: bool = Field(default=True)
    digest_gpu_metrics_url: str = Field(default="http://localhost:8000/metrics")
    # Sustained quiet, not an instant. The sample right after the coding loop
    # finishes a turn reads idle and is precisely when the next request is
    # coming, so 3 samples 10s apart ask for 20 seconds of silence before we
    # believe it. Costs 20s of wall clock per cycle, outside the cycle's own
    # timeout because it is not part of the cycle.
    digest_gpu_idle_samples: int = Field(default=3)
    digest_gpu_sample_interval_seconds: float = Field(default=10.0)
    # Short: an unreachable metrics endpoint must be *concluded* quickly, not
    # waited on. The conclusion is "busy", so a slow probe only delays a
    # decision already made.
    digest_gpu_probe_timeout_seconds: float = Field(default=5.0)
    # Thresholds, in requests. 0/0 means "nothing at all in flight". Raising
    # max_running to 1 would let a digest ride along with one in-flight
    # request, which is a real position to take once the skip rate is known --
    # it is a config field for exactly that reason.
    digest_gpu_max_running: int = Field(default=0)
    digest_gpu_max_waiting: int = Field(default=0)

    # Per-cycle budget. 5 threads run sequentially, so worst case is a few
    # minutes out of every 15 -- the GPU is free the rest of the time. The
    # per-project cap stops one busy project from spending the whole budget
    # and starving the others (paired with a round-robin cursor).
    digest_max_threads_per_cycle: int = Field(default=5)
    digest_max_threads_per_project_per_cycle: int = Field(default=2)
    # One GPU, one vLLM instance: concurrency buys no throughput and only
    # makes the coding loop's own requests queue behind these.
    digest_max_concurrency: int = Field(default=1)

    # Floors below which a digest is worse than the original. A propose plus
    # one reply already *is* the shortest accurate account of itself.
    # Message count alone lies (six one-line acks vs two 8KB essays), so
    # both apply.
    digest_min_msg_count: int = Field(default=4)
    digest_min_input_chars: int = Field(default=1200)
    # Floor on the *output*. A completion this short is a collapsed decode,
    # not a terse summary: measured 2026-08-27, a Cognilens whose
    # `llm.context_window` understated the backend clamped the completion
    # budget to 1 token and returned the single character `遠`, which
    # `accept_digest` stored as a successful digest because every other
    # rule (empty / error-envelope / longer-than-source / runaway /
    # truncated-at-the-ceiling) is about the *upper* end. The upstream bug
    # is fixed; this floor is what makes it unable to reach a human again,
    # whatever the next cause turns out to be. Real `concise` summaries
    # measured 126-796 chars, so this sits an order of magnitude below the
    # shortest genuine one.
    digest_min_output_chars: int = Field(default=40)
    # A single new msg makes a digest stale, so without a floor one busy
    # thread would take the whole budget every cycle.
    digest_min_redigest_minutes: int = Field(default=60)

    # Input ceiling, derived from a *timeout* rather than a context length.
    # The binding limit is not Lexora's light tier (60s) but Cognilens's own
    # `llm.timeout: 30` with `max_retries: 3` -- an over-long prompt spends
    # ~120s of GPU and returns nothing.
    #
    # Context length is NOT the constraint, and it is worth saying so because
    # the intuition runs the other way. Measured against the live backend
    # (2026-08-27): mixed Japanese prose + identifiers + code costs ~0.40
    # tokens/char, so 24k chars is ~9.6k prompt tokens against a 32768
    # context -- roughly a third of it. Raise spirrow-cognilens/config.yaml's
    # llm.timeout before raising this; the context has room, the clock does
    # not.
    digest_max_input_chars: int = Field(default=24000)
    # Where the elision goes when a thread does not fit: keep the propose
    # (why the thread exists) and the latest exchange (where it is stuck).
    digest_head_chars_ratio: float = Field(default=0.6)
    # Per-message cap, so one pasted log cannot eat the head budget.
    digest_max_msg_chars: int = Field(default=4000)

    # Cognilens summarize arguments. `bullet` does not fit the dashboard's
    # one-line slot and `detailed` loses the point at this compression.
    digest_style: str = Field(default="concise")
    # Raised from 400 after measuring. Cognilens states the budget in its
    # prompt (`最大{max_tokens}トークン程度`) and `concise` asks for 1-3
    # sentences, but the four-item `digest_preserve` list below competes with
    # both: across 14 real-thread samples completions ran 85-379 tokens, and
    # one asked-for-everything thread produced a multi-section 796-char
    # answer at 379/400. A ceiling that binding truncates mid-sentence, and
    # Cognilens does not forward `finish_reason`, so the fragment would
    # arrive looking like a finished summary. 600 leaves the observed
    # maximum room; it is a cap, not a target, and costs nothing unused.
    # `accept_digest` still refuses anything that looks cut off.
    digest_max_tokens: int = Field(default=600)
    # Cut-off for one summarize call: Cognilens's own worst case (30s x 4
    # attempts) plus slack. Deliberately *not* `cognilens_timeout` (240s),
    # which is sized for real document work and would outlive the sweep
    # interval -- the same mistake ops.PROBE_TIMEOUT documents.
    digest_summarize_timeout_seconds: float = Field(default=150.0)

    # Which threads the sweeper considers. `resolved` is excluded by default:
    # those digests would never go stale (nothing more can be posted), but
    # turning them on means the first sweep grinds through a 3,000+ message
    # archive nobody asked about. A backfill is a script, not a default.
    digest_include_statuses: list[str] = Field(
        default_factory=lambda: ["active", "awaiting_reply"]
    )

    # Per-thread failure backoff. The only thing stopping one structurally
    # undigestable thread from burning the budget every cycle forever.
    digest_failure_backoff_minutes: int = Field(default=30)
    digest_failure_backoff_max_minutes: int = Field(default=720)
    digest_max_consecutive_failures: int = Field(default=5)

    # Outer bound on the on-demand path (read + summarize + PUT), so the
    # person who pressed the button is not left waiting forever. Must stay
    # longer than digest_summarize_timeout_seconds.
    digest_on_demand_timeout_seconds: float = Field(default=180.0)

    # How much of a digest the ops dashboard shows inline (full text in the
    # title attribute). 20 rows x 5 lines stops being scannable in one
    # screen, which is that page's entire claim.
    digest_dashboard_chars: int = Field(default=160)

    # What the summary must keep. Cognilens renders this into its prompt as
    # `- 以下の要素は必ず保持: ...`, so it is the one lever we have over the
    # output without changing a prompt that other Cognilens consumers share.
    #
    # Measured against the live backend (2026-08-27), and every clause below
    # is there because the measurement put it there:
    #
    # - Without a preserve list the model cites NO msg ids at all -- 0 across
    #   4 prompt variants on 2 real threads, including two English-instructed
    #   ones. Citation is not something the model does unasked, and the whole
    #   point of feeding it msg ids is that the digest can say "msg-1870 で
    #   決定" and be followed back into the log.
    # - The first clause names the subject on purpose. Asking for citations
    #   alone dragged both tested variants away from what the thread was
    #   *about* and into who-said-what-where; on a thread whose substance was
    #   "PR #184 wired next_participant", the cited versions opened on the
    #   procedural merge argument instead and never said what was built.
    # - "記録されている場合のみ" is not politeness. Asked for "発言者名と
    #   その role", the model wrote `msg-1802 (human, role: human)` for a
    #   message whose stored `role` is NULL -- inventing a field value the
    #   record does not have. `_render_message` deliberately omits a null
    #   role; this keeps the prompt from putting it back.
    digest_preserve: list[str] = Field(
        default_factory=lambda: [
            "このスレッドで決まったこと・作られたもの (主題)",
            "決定を下した msg の id (msg-NNNN 形式)",
            "発言者名。role は記録されている場合のみ併記し、無い場合は補わない",
            "引き渡し先の thread id",
        ]
    )

    def prismind_endpoint_resolved(self) -> "PrismindEndpoint":
        """The one Prismind endpoint in force (raises ``PrismindConfigError``).

        ``prismind_url`` counts as set when it came from YAML, the environment
        or a constructor argument -- not when it is the default. Pinned by
        tests/unit/test_prismind_settings.py.
        """
        from magickit.adapters.prismind_transport import resolve_prismind_endpoint

        return resolve_prismind_endpoint(
            prismind_endpoint=self.prismind_endpoint,
            prismind_url=self.prismind_url,
            prismind_url_explicit="prismind_url" in self.model_fields_set,
            prismind_peer_uid=self.prismind_peer_uid,
        )

    @classmethod
    def from_yaml(cls, config_path: str | Path) -> "Settings":
        """Load settings from a YAML config file.

        Args:
            config_path: Path to the YAML configuration file.

        Returns:
            Settings instance with values from the YAML file.
        """
        config_path = Path(config_path)
        if not config_path.exists():
            return cls()

        # encoding is explicit because open()'s default is locale-dependent, and
        # the config carries non-ASCII. CI never sees this (ubuntu defaults to
        # UTF-8) but any host whose locale says otherwise -- a Windows-JP box
        # (cp932), or a minimal Linux container with LC_ALL=C (ASCII) -- raises
        # UnicodeDecodeError here before a single setting is read.
        with open(config_path, encoding="utf-8") as f:
            yaml_config = yaml.safe_load(f) or {}

        # Flatten the nested YAML structure
        flat_config: dict[str, Any] = {}

        # Server settings
        if server := yaml_config.get("server"):
            flat_config["host"] = server.get("host", "0.0.0.0")
            flat_config["port"] = server.get("port", 8004)
            flat_config["debug"] = server.get("debug", False)

        # Service settings
        if services := yaml_config.get("services"):
            for name, cfg in services.items():
                if cfg:
                    flat_config[f"{name}_url"] = cfg.get("url")
                    flat_config[f"{name}_timeout"] = cfg.get("timeout")
            # Prismind's principal socket (Q-1); absent keys keep the defaults.
            if prismind_cfg := services.get("prismind"):
                flat_config["prismind_endpoint"] = prismind_cfg.get("endpoint")
                flat_config["prismind_peer_uid"] = prismind_cfg.get("peer_uid")
                flat_config["prismind_principal_users"] = prismind_cfg.get(
                    "principal_users"
                )

        # Database settings
        if database := yaml_config.get("database"):
            flat_config["db_path"] = database.get("path")

        # Logging settings
        if logging_cfg := yaml_config.get("logging"):
            flat_config["log_level"] = logging_cfg.get("level")
            flat_config["log_format"] = logging_cfg.get("format")

        # Task queue settings
        if task_queue := yaml_config.get("task_queue"):
            flat_config["task_max_concurrent"] = task_queue.get("max_concurrent")
            flat_config["task_default_priority"] = task_queue.get("default_priority")
            flat_config["task_max_retries"] = task_queue.get("max_retries")

        # Phase 2: Authentication settings
        if auth := yaml_config.get("auth"):
            flat_config["jwt_secret"] = auth.get("jwt_secret")
            flat_config["jwt_algorithm"] = auth.get("jwt_algorithm")
            flat_config["jwt_expire_minutes"] = auth.get("jwt_expire_minutes")
            flat_config["jwt_refresh_expire_days"] = auth.get("jwt_refresh_expire_days")
            # Support both "enabled" (YAML style) and "auth_enabled" (flat style)
            if "enabled" in auth:
                flat_config["auth_enabled"] = auth.get("enabled")
            elif "auth_enabled" in auth:
                flat_config["auth_enabled"] = auth.get("auth_enabled")

        # Phase 2: Webhook settings
        if webhook := yaml_config.get("webhook"):
            flat_config["webhook_timeout"] = webhook.get("timeout")
            flat_config["webhook_max_retries"] = webhook.get("max_retries")

        # Phase 2: WebSocket settings
        if websocket := yaml_config.get("websocket"):
            flat_config["ws_heartbeat_interval"] = websocket.get("heartbeat_interval")

        # MCP Server settings
        if mcp := yaml_config.get("mcp"):
            flat_config["mcp_port"] = mcp.get("port")

        # Archive settings
        if archive := yaml_config.get("archive"):
            flat_config["archive_path"] = archive.get("path")

        # Chatroom naysayer-gate settings
        if naysayer_gate := yaml_config.get("naysayer_gate"):
            if "enabled" in naysayer_gate:
                flat_config["naysayer_gate_enabled"] = naysayer_gate.get("enabled")
            flat_config["naysayer_gate_tag"] = naysayer_gate.get("tag")
            flat_config["naysayer_identities"] = naysayer_gate.get("identities")

        # Close carve-out (4). Keys are copied only when present, so an absent
        # block keeps the closed-by-default field values above.
        if (settled_close := yaml_config.get("settled_close")) is not None:
            if not isinstance(settled_close, dict):
                # ``settled_close: [Fermi]`` or ``settled_close: Fermi`` would
                # otherwise be skipped (or substring-matched by ``in``) and
                # the carve-out would load closed with no sign of why.
                raise ValueError(
                    "settled_close must be a mapping with closers / grace_seconds, "
                    f"not {type(settled_close).__name__}."
                )
            if "closers" in settled_close:
                raw = settled_close.get("closers")
                # ``closers:`` with no value is the explicit empty list. Anything
                # else goes to Pydantic as is, so a scalar is refused there
                # (``list("Fermi")`` would have split it into characters, the
                # same trap as board.pr_repo_allowlist -- PR-gate at 5762255 §1).
                flat_config["settled_close_closers"] = [] if raw is None else raw
            if "grace_seconds" in settled_close:
                flat_config["settled_close_grace_seconds"] = settled_close.get("grace_seconds")

        # System-alert self-close carve-out. Keys are copied only when present,
        # so an absent key keeps the code default (#180's initial values); a
        # present key with a bad value is a load error, never a silent fallback
        # to the default. Values are passed as they are, so a scalar reaches
        # the validators and is refused there rather than split into characters.
        # Presence is tested on the key, not on the value: a present
        # ``system_alert_self_close: null`` (or an empty block) is a bad value
        # and is refused, not read as absent (PR-gate #188 round 1 obj. 3).
        if "system_alert_self_close" in yaml_config:
            self_close = yaml_config.get("system_alert_self_close")
            if not isinstance(self_close, dict):
                raise ValueError(
                    "system_alert_self_close must be a mapping with enabled / "
                    f"closers / kinds / principals, not {type(self_close).__name__}."
                )
            # A null value has to be handled here: the None-filter at the end
            # of this method would otherwise drop it and quietly restore the
            # default. ``enabled:`` (null) is a non-bool, so it is False with a
            # warning like any other; ``closers:`` / ``kinds:`` are refused.
            if "enabled" in self_close:
                enabled = self_close.get("enabled")
                flat_config["system_alert_self_close_enabled"] = (
                    cls._self_close_enabled_is_a_real_bool(enabled)
                    if enabled is None
                    else enabled
                )
            for yaml_key, field in (
                ("closers", "system_alert_self_close_closers"),
                ("kinds", "system_alert_self_close_kinds"),
                ("principals", "system_alert_self_close_principals"),
                ("confined_principals", "system_alert_self_close_confined_principals"),
            ):
                if yaml_key in self_close:
                    if self_close.get(yaml_key) is None:
                        raise ValueError(
                            f"system_alert_self_close.{yaml_key} is present but empty; "
                            "remove the key to keep the default, or give a value."
                        )
                    flat_config[field] = self_close.get(yaml_key)

        # role / embodiment required authors. Copied only when present, so an
        # absent key keeps the ["Fermi"] default. Not wrapped in ``list(...)``:
        # a scalar must reach Pydantic and be refused there rather than split
        # into characters (same trap as settled_close.closers above).
        if "role_embodiment_required_authors" in yaml_config:
            raw = yaml_config.get("role_embodiment_required_authors")
            flat_config["role_embodiment_required_authors"] = [] if raw is None else raw

        # 判断ページ。`is not None` で見るのは deploy.approver_logins と同じ理由
        # ——— 「書いていない」と「空リストを明示した」を区別する。空を明示したら
        # 候補は sentinel だけになる、が意図どおり効くようにする。
        if (decisions_cfg := yaml_config.get("decisions")) is not None:
            # 値は ``list(...)`` で包まずに Pydantic へ渡す。``list("Bohr")`` は
            # ``["B", "o", "h", "r"]`` に化けて list[str] の検証を素通りする
            # (board.pr_repo_allowlist と同じ罠 — PR-gate at d1bae13 advisory)。
            # 値の無いキー (YAML の None) だけは「空リストを明示した」として [] にする。
            for yaml_key, field in (
                ("next_participant_choices", "decision_next_participant_choices"),
                ("escalation_label_authors", "escalation_label_authors"),
                ("next_fallback_authors", "decision_next_fallback_authors"),
            ):
                if yaml_key in decisions_cfg:
                    raw = decisions_cfg.get(yaml_key)
                    flat_config[field] = [] if raw is None else raw
            if "next_roles" in decisions_cfg:
                raw = decisions_cfg.get("next_roles")
                flat_config["decision_next_roles"] = {} if raw is None else raw
            for yaml_key, field in (
                ("summary_enabled", "decision_summary_enabled"),
                ("summary_timeout_seconds", "decision_summary_timeout_seconds"),
                ("summary_max_tokens", "decision_summary_max_tokens"),
                ("next_hint_enabled", "decision_next_hint_enabled"),
                ("next_hint_timeout_seconds", "decision_next_hint_timeout_seconds"),
                ("next_hint_wait_seconds", "decision_next_hint_wait_seconds"),
                ("precedent_hint_enabled", "decision_precedent_hint_enabled"),
                ("precedent_hint_timeout_seconds", "decision_precedent_hint_timeout_seconds"),
                ("precedent_hint_wait_seconds", "decision_precedent_hint_wait_seconds"),
            ):
                if yaml_key in decisions_cfg:
                    flat_config[field] = decisions_cfg.get(yaml_key)

        # Ops view settings
        if ops := yaml_config.get("ops"):
            flat_config["ops_stall_minutes"] = ops.get("stall_minutes")

        # Stops page settings
        if stops := yaml_config.get("stops"):
            if "long_stall_hours" in stops:
                flat_config["stops_long_stall_hours"] = stops.get("long_stall_hours")
            if "source_roles" in stops:
                flat_config["stops_source_roles"] = stops.get("source_roles") or {}

        # Board view settings
        #
        # ``if board:`` (not ``is not None``) guards this block so that
        # malformed YAML like ``board: []`` or ``board: ~`` is silently
        # skipped rather than crashing on ``board.get(...)``. The
        # "disable the merge lane" semantic lives at the inner
        # ``pr_repo_allowlist`` key (``pr_repo_allowlist: []`` inside a
        # non-empty ``board`` dict is truthy at this level and enters
        # the block), so this outer check does not need to distinguish
        # None from an empty list (PR-gate objection at c659102 §1 —
        # earlier ``is not None`` change conflated the two levels).
        if board := yaml_config.get("board"):
            flat_config["board_done_days"] = board.get("done_days")
            if "pr_repo_allowlist" in board:
                raw = board.get("pr_repo_allowlist")
                # ``pr_repo_allowlist:`` with no rhs (None) is the
                # explicit empty-list case; substitute [] to preserve
                # the "disable the lane" semantics. Anything else is
                # forwarded verbatim so Pydantic's ``list[str]``
                # validator can reject a mistaken string input
                # (``list("owner/repo")`` would silently split it into
                # single-character entries — PR-gate objection at
                # e7d20da §2).
                flat_config["board_pr_repo_allowlist"] = (
                    [] if raw is None else raw
                )
            if "ui_poll_seconds" in board:
                flat_config["board_ui_poll_seconds"] = board.get("ui_poll_seconds")
            if "pr_refresh_seconds" in board:
                flat_config["board_pr_refresh_seconds"] = board.get(
                    "pr_refresh_seconds"
                )
            if "merge_lane" in board:
                flat_config["board_merge_lane_enabled"] = board.get("merge_lane")
            if "verimend_url" in board:
                flat_config["board_verimend_url"] = board.get("verimend_url") or ""
            if "verimend_timeout" in board:
                flat_config["board_verimend_timeout"] = board.get("verimend_timeout")

        if (quota_cfg := yaml_config.get("quota_observe")) is not None:
            for yaml_key, fld in (
                ("codex_mode", "quota_observe_codex_mode"),
                ("codex_sessions_dir", "quota_observe_codex_sessions_dir"),
                ("codex_quota_target", "quota_observe_codex_quota_target"),
                ("codex_target_provisional", "quota_observe_codex_target_provisional"),
                ("claude_quota_target", "quota_observe_claude_quota_target"),
                ("host", "quota_observe_host"),
                ("interval_minutes", "quota_observe_interval_minutes"),
                ("run_timeout_seconds", "quota_observe_run_timeout_seconds"),
            ):
                if yaml_key in quota_cfg:
                    flat_config[fld] = quota_cfg.get(yaml_key)

        if codepyxis_cfg := yaml_config.get("codepyxis"):
            if "socket" in codepyxis_cfg:
                flat_config["codepyxis_socket"] = codepyxis_cfg.get("socket") or ""
            if "timeout" in codepyxis_cfg:
                flat_config["codepyxis_timeout"] = codepyxis_cfg.get("timeout")

        # Registry sender (T-chatroom-ops-pass-identity PR-A1). Keys are
        # copied only when present; ``enabled: false`` survives the None-strip.
        if (sync_cfg := yaml_config.get("identity_sync")) is not None:
            for yaml_key, fld in (
                ("enabled", "conclair_identity_sync_enabled"),
                ("state_path", "conclair_identity_sync_state_path"),
                ("poll_seconds", "conclair_identity_sync_poll_seconds"),
                ("resend_seconds", "conclair_identity_sync_resend_seconds"),
            ):
                if yaml_key in sync_cfg:
                    flat_config[fld] = sync_cfg.get(yaml_key)

        # Chatroom ページ。キーがあるときだけ写す (無ければ上の既定値)。
        if (chat_view := yaml_config.get("chatroom_view")) is not None:
            for yaml_key, field in (
                ("next_concurrency", "chatroom_view_next_concurrency"),
                ("next_initial", "chatroom_view_next_initial"),
                ("next_budget_seconds", "chatroom_view_next_budget_seconds"),
            ):
                if yaml_key in chat_view:
                    flat_config[field] = chat_view.get(yaml_key)

        # PR 一覧 settings. ``exclude_repos: []`` is a real answer (hide
        # nothing), so read the key rather than truth-testing the value.
        if prs := yaml_config.get("prs"):
            flat_config["prs_org"] = prs.get("org")
            flat_config["prs_stale_hours"] = prs.get("stale_hours")
            flat_config["prs_refresh_seconds"] = prs.get("refresh_seconds")
            # Same for the two lists below: `[]` turns the signal off.
            for yaml_key, field in (
                ("exclude_repos", "prs_exclude_repos"),
                ("release_heads", "prs_release_heads"),
                ("merge_assignees", "prs_merge_assignees"),
                ("ownership_command", "prs_ownership_command"),
                ("ownership_projects", "prs_ownership_projects"),
            ):
                if yaml_key in prs:
                    raw = prs.get(yaml_key)
                    flat_config[field] = [] if raw is None else raw

        # Reads the key rather than truth-testing it: `[]` means nothing
        # is writable.
        if (knowledge := yaml_config.get("knowledge")) is not None:
            if "writable_categories" in knowledge:
                flat_config["knowledge_writable_categories"] = list(
                    knowledge.get("writable_categories") or []
                )
            if "opt_in_categories" in knowledge:
                # The raw value goes to the field validator: a scalar or a
                # null must not turn into "something else" quietly (a
                # string became a list of characters before; gate objection
                # round 1 #1 on PR #178). Null is refused here because
                # None values are dropped below and would fall back to the
                # default. Pinned by tests/unit/test_knowledge_opt_in.py::
                # test_yaml_opt_in_refuses_malformed_values.
                raw_opt_in = knowledge.get("opt_in_categories")
                if raw_opt_in is None:
                    raise ValueError(
                        "knowledge.opt_in_categories is null; write a list, "
                        "or [] to turn opt-in categories off"
                    )
                flat_config["knowledge_opt_in_categories"] = raw_opt_in

        # Who may approve a deploy from the dashboard. An explicit empty
        # list is meaningful (nobody), so this reads the key rather than
        # truth-testing the section.
        if (deploy := yaml_config.get("deploy")) is not None:
            if "approver_logins" in deploy:
                flat_config["deploy_approver_logins"] = list(
                    deploy.get("approver_logins") or []
                )

        # Discretion precedents (B-2): the active limit, only when present.
        if (precedents := yaml_config.get("precedents")) is not None:
            if "max_active" in precedents:
                flat_config["precedents_max_active"] = int(precedents.get("max_active"))
            # B-4: read the key rather than truth-testing it; an explicit
            # empty list (nobody) is meaningful, as for deploy.approver_logins.
            if "approver_logins" in precedents:
                flat_config["precedents_approver_logins"] = list(
                    precedents.get("approver_logins") or []
                )

        # Stall-ledger stale notice. Each key only when present, so an env
        # var still wins when the YAML leaves it out.
        if stop_ledger := yaml_config.get("stop_ledger"):
            for yaml_key, field in (
                ("discord_webhook_url", "stop_ledger_discord_webhook_url"),
                ("watch_interval_seconds", "stop_ledger_watch_interval_seconds"),
            ):
                flat_config[field] = stop_ledger.get(yaml_key)

        # Chatroom thread digests. `False` survives the None-strip below, so
        # `sweeper_enabled: false` in YAML does take effect.
        if digest := yaml_config.get("digest"):
            for yaml_key, field in (
                ("on_demand_enabled", "digest_on_demand_enabled"),
                ("sweeper_enabled", "digest_sweeper_enabled"),
                ("sweeper_gpu_idle_only", "digest_sweeper_gpu_idle_only"),
                ("sweep_interval_minutes", "digest_sweep_interval_minutes"),
                ("gpu_metrics_url", "digest_gpu_metrics_url"),
                ("gpu_idle_samples", "digest_gpu_idle_samples"),
                ("gpu_sample_interval_seconds", "digest_gpu_sample_interval_seconds"),
                ("gpu_probe_timeout_seconds", "digest_gpu_probe_timeout_seconds"),
                ("gpu_max_running", "digest_gpu_max_running"),
                ("gpu_max_waiting", "digest_gpu_max_waiting"),
                ("max_threads_per_cycle", "digest_max_threads_per_cycle"),
                (
                    "max_threads_per_project_per_cycle",
                    "digest_max_threads_per_project_per_cycle",
                ),
                ("max_concurrency", "digest_max_concurrency"),
                ("min_msg_count", "digest_min_msg_count"),
                ("min_input_chars", "digest_min_input_chars"),
                ("min_output_chars", "digest_min_output_chars"),
                ("min_redigest_minutes", "digest_min_redigest_minutes"),
                ("max_input_chars", "digest_max_input_chars"),
                ("head_chars_ratio", "digest_head_chars_ratio"),
                ("max_msg_chars", "digest_max_msg_chars"),
                ("style", "digest_style"),
                ("max_tokens", "digest_max_tokens"),
                ("summarize_timeout_seconds", "digest_summarize_timeout_seconds"),
                ("include_statuses", "digest_include_statuses"),
                ("failure_backoff_minutes", "digest_failure_backoff_minutes"),
                ("failure_backoff_max_minutes", "digest_failure_backoff_max_minutes"),
                ("max_consecutive_failures", "digest_max_consecutive_failures"),
                ("on_demand_timeout_seconds", "digest_on_demand_timeout_seconds"),
                ("dashboard_chars", "digest_dashboard_chars"),
                ("preserve", "digest_preserve"),
            ):
                flat_config[field] = digest.get(yaml_key)

        # Remove None values
        flat_config = {k: v for k, v in flat_config.items() if v is not None}

        return cls(**flat_config)


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Get application settings.

    Loads from config file if available, with environment variable overrides.

    **Process-lifetime cache** (``functools.lru_cache(maxsize=1)``,
    T-get-settings-uncached-on-live-request-paths / msg-491). Without the
    cache each async request handler that touches this function (``board``
    fragment poll every 20s per open dashboard, ``chatroom_digest``,
    ``chatroom_proxy``, ``deploys``, ``ops``, plus the material store
    ``get_settings().db_path`` lookup) does a synchronous ``stat`` and, when
    the file is present, a YAML read + parse on the event loop. The frequency
    is not itself a defect (Einstein naysayer, same thread: 20s poll is
    operationally invisible), but "range-out" residuals from an earlier PR
    (T-material-store-per-request-sync-io / msg-255 §4, which deliberately
    limited its scope to the material-store call site) landed nobody's, and
    caching here retires them at the source with the same shape already in
    use for ``_get_material_store`` (a nullary singleton with no explicit
    invalidation).

    **No cache invalidation** (Einstein's YAGNI concern, same thread): this
    module never re-reads the config after startup, no code path in the
    tree signals a config change (grep ``reload``/``SIGHUP`` finds only
    ``systemctl daemon-reload`` and uvicorn's ``--reload`` source-watch,
    which restarts the whole process), and no test writes the YAML at
    runtime. Adding TTL / file-watcher / teardown machinery to preserve a
    behaviour nothing observes would be exactly the OverScope the objection
    warned against, so this docstring is the whole of the invalidation
    story: **the process re-reads the config by restarting**.

    **Test isolation** (measured, not assumed): every consumer imports the
    symbol locally (``from magickit.config import get_settings``) and every
    test patches at that local reference (``patch.object(board_module,
    "get_settings", ...)`` / ``monkeypatch.setattr(deploys_module,
    "get_settings", ...)``). No test in the tree patches
    ``magickit.config.get_settings`` directly, so the cache on the module-
    level function is inert while tests run. If a future test does call
    the real function, ``get_settings.cache_clear()`` is available.

    **Not the API-side ``get_settings``** (msg-491 §2): ``api/routes.py``
    defines a same-named function that returns a startup-bound module
    global and raises ``RuntimeError`` when unset — it does not read the
    YAML and it is not on the request path this cache covers. This cache
    lives on ``magickit.config.get_settings`` alone.

    Returns:
        Settings instance (same instance across the process; call
        ``get_settings.cache_clear()`` to force a re-read).
    """
    config_path = Path("config/magickit_config.yaml")
    if config_path.exists():
        return Settings.from_yaml(config_path)
    return Settings()
