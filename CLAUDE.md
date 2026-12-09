# Spirrow-Magickit

> **実インフラ値**（ホスト名 / IP / パス）は [[platform:infra-registry]] が正本。この文書は `{{PLACEHOLDER}}` で参照する（規約 §3.1）。

Spirrow Platform のオーケストレーションレイヤー。複数の MCP サーバを束ね、タスク管理・
依存解決・コンテキスト最適化を担う。**「指揮者 — 自分では演奏しない」** が原則で、
実処理は各サービスへの委譲に徹する。

> **このファイルの方針**: コードやツール定義から**再導出できないもの**だけを置く
> — 設計判断・不変条件・罠・運用上の前提。
> ツール一覧・引数・使用例・レスポンス形は [`docs/mcp-tools.md`](docs/mcp-tools.md) にある。
> 引数の正確な定義は MCP のツール docstring が第一の情報源で、食い違ったらそちらが正しい。

## アーキテクチャ

```
Claude Code / Client (開発PC)
        │               │
        │ MCP            │ Phanthand (:7300)
        ▼               ▼
    Magickit (:8113 FastAPI / :8114 MCP, リモートサーバ)
        │
   ┌────┼────┬────┬────┬────┐
   ▼    ▼    ▼    ▼    ▼    ▼
Lexora Cognilens Prismind UnrealWise Phanthand(開発PC) Conclair
```

- **Conclair** (:8115) — AI 間 chatroom (議論 / handoff / decision) の永続化バックエンド。
  裏は PostgreSQL (infra-stack コンテナ)。loopback bind で、外部公開は Magickit 経由。
  [spirrow-conclair](https://github.com/SpirrowGames/spirrow-conclair) / 設計は magickit project の
  `chatroom-archive-tool: System Design v2`
- **github-mcp** — GitHub 公式 MCP を Docker (`127.0.0.1:8116`, toolsets `repos,issues,pull_requests`,
  約35ツール) で動かし、Magickit が**パススルーディスパッチャ** (`github` / `github_operations` の
  2ツール) で中継する。claude.ai コネクタは接続時にツール定義を固定し `tools/list_changed` を
  反映しないため、35ツール個別公開はコンテキストを圧迫する。詳細は「GitHub 連携」節

技術スタック: Python 3.11+ / FastAPI / SQLite (自前の状態管理) / httpx / Pydantic v2。

## プロジェクト構成

```
src/magickit/
├── main.py / mcp_server.py / config.py
├── api/            routes.py, routes_v2.py, websocket.py, models.py
├── core/           task_queue, dependency_graph, state_manager, context_manager,
│                   project_manager, scheduler, lock_manager, event_publisher,
│                   digest_producer (chatroom 要約の producer)
├── mcp/
│   ├── github_dispatch.py      github-mcp パススルーディスパッチャ
│   └── tools/                  MCP ツール群 (下表)
├── adapters/       base(HTTP) / mcp_base(MCP SSE) を継承した各サービスクライアント
│                   lexora, cognilens, prismind, chatroom, unrealwise,
│                   phanthand (開発PC・独立クラス)
├── web/            人間向け HTML。ops(稼働状況) / board(やること) /
│                   stops_view(停止) / nav / ledger(Projects・Tasks) /
│                   decisions(判断ページ) / chatroom_dashboard /
│                   chatroom_proxy / chatroom_writes / chatroom_digest /
│                   mojibake / deps
├── hosts/          ホスト作業の依頼 (手順 1): registry(host→targets) / probes /
│                   fields / fs / execution / limits / secretscan / envfile
├── templates/ static/
└── utils/logging.py
```

**adapter の 2 系統を混同しないこと** — `BaseAdapter` は HTTP (`base_url` を取る。lexora /
chatroom)、`MCPBaseAdapter` は MCP SSE (`sse_url` を取る。cognilens / prismind)。
後者は `__getattr__` で**未知の属性をすべて MCP ツール呼び出しに変換する**ので、
`getattr(adapter, "close", None)` は close を*見つける*のではなく*でっち上げる*。
後片付けは `isinstance(adapter, BaseAdapter)` で判定する。

`ChatroomAdapter` は Conclair の error envelope (`{error_type, error, details}`) を
4xx/5xx でも raise せず dict のまま返す ∴ 呼び出し側は `"error_type" in result` で分岐する
(`success` フラグ形式ではない)。

開発ルール: 型ヒント必須 / docstring (Google style) 必須 / async・await / 外部サービスは
Adapter で抽象化。命名は class=PascalCase, 関数変数=snake_case, 定数=UPPER_SNAKE_CASE。
テストは pytest + pytest-asyncio、`tests/` にミラー構成、Adapter はモック化。

## MCP ツール

`src/magickit/mcp/tools/` に実装。**各ツールの引数・使用例は
[`docs/mcp-tools.md`](docs/mcp-tools.md)。** ここには何がどこにあるかだけ置く。

| モジュール | ツール |
|---|---|
| `session.py` | `begin_task` `resume` `checkpoint` `handoff` `update_progress` `list_context_authors` `upsert_identity` `get_identity` |
| `task.py` | `add_task` `list_tasks` `get_task` `start_task` `complete_task` `block_task` `delete_task` `update_task` `move_task_to_phase` `set_task_priority` `set_task_blockers` |
| `project.py` | `list_projects` `init_project` `get_project_status` `clone_project` `delete_project` `restore_project` |
| `lifecycle.py` | `advance_phase` `set_phase` `get_phase_status` `add_milestone` `update_milestone` `list_milestones` `check_milestone_status` |
| `progress.py` | `get_burndown` `estimate_completion` `track_velocity` `get_risk_indicators` |
| `quality.py` | `define_quality_gate` `check_quality_gate` `list_quality_gates` |
| `reporting.py` | `generate_status_report` `generate_release_notes` `analyze_project_performance` |
| `chatroom.py` | `chatroom_open_thread` `chatroom_post_message` `chatroom_close_thread` `chatroom_list_threads` `chatroom_get_thread` `chatroom_list_events` `chatroom_check_integrity` `chatroom_mark_read` `chatroom_my_unread` |
| `loop_control.py` | `loop_control_get` `loop_control_set` `loop_control_report_observed` |
| `summon.py` | `summon_set` `summon_clear` (人間専用。ループに渡さない) |
| `document.py` | `smart_create_document` `smart_update_document` |
| `document_maintenance.py` | `smart_delete_document` `detect_orphan_documents` `detect_orphan_knowledge` `detect_unused_document_types` `check_document_consistency` `cleanup_documents` |
| `specification.py` | `start_specification` `generate_specification` `prepare_execution` `apply_permissions` |
| `execution.py` | `spec_executor_*` (decompose / next_task / complete_task / status / finalize / report / run) |
| `smart_read.py` | `smart_read` `smart_analyze` (開発PC の Phanthand 経由) |
| `research.py` | `research_and_summarize` `analyze_documents` |
| `generation.py` | `generate_with_context` |
| `orchestration.py` | `intelligent_route` `orchestrate_workflow` |
| `github_dispatch.py` | `github` `github_operations` |
| `health.py` | `service_health` |
| `host.py` | `host_task_targets` `host_probe` (ホストの型付き調査。承認なし・両インスタンス) |

`service_health` は Cognilens / Prismind / Lexora / Conclair / github-mcp を一括チェック。
github-mcp は PAT 未設定時 `status="disabled"` で、表示はするが健全性比率からは除外する。

### UTID / project_uid

`project_uid` は `init_project` が採番する Google Drive フォルダ ID (グローバル一意)。
UTID は `{project_uid}:{phase_slug}:{local_task_id}` (例 `1AbC2dEf3GhI:phase2:T01`) で、
プロジェクトを跨いでタスクを一意に指し、タスクとドキュメントの紐付けに使う。

### コンテキストの author 分割

`checkpoint` / `handoff` / `resume` / `begin_task` / `update_progress` は任意の `author` を取り、
1 つの project+user に対して **author ごとに独立したコンテキスト**を保存・復元する
(保存キー `prismind:session:{project}:{user}:{author}`、空 = レガシーの既定コンテキスト)。
用途は複数ロール (`claude.ai` / `claude-code` など) が同じプロジェクトで別々の引き継ぎを持つこと。

**checkpoint / resume の前に `list_context_authors` を見ること** — 表記揺れによる重複を防ぎ、
自分の author のコンテキスト有無を確認するため。抽出された knowledge には `author:{name}` タグが付く。

### checkpoint の必須フィールド (D2a)

*(chatroom T-checkpoint-silent-partial-write msg-1063 §3 / msg-1065 §1–§2 / msg-1105 §2 / msg-1108 §3)*

`checkpoint` は **`next_action` と `blockers` を毎回必ず渡す**こと (どちらも既定値なし)。
以前は欠落・空値が黙って捨てられ、旧値が残ったまま `success:true` が返っていた (silent partial write)。

| 渡し方 | 意味 |
|---|---|
| `next_action` / `blockers` を省略 | スキーマ `isError` (欠けたフィールド名が出る)。何も書かれない |
| `next_action="..."` | 書き込み |
| `next_action=null` | `next_action` を**クリア** (クリアする唯一の方法) |
| `next_action=""` / 空白のみ | `isError`。何も書かれない |
| `blockers=["..."]` | 書き込み |
| `blockers=[]` | blocker なし (保存済みの blockers をクリア) |
| `blockers` に `""` / 空白のみの要素 | `isError`。何も書かれない |

クリアは応答の `fields_cleared` に、書き込みは `fields_written` に出る。
`current_phase` / `current_task` / `embodiment` は従来どおり任意で、**省略 = 保存値を維持**が契約。

`handoff` の `blockers` も同じく **必須・既定値なし** (D3d-2, msg-1188 §2):

| 渡し方 | 意味 |
|---|---|
| `handoff` の `blockers` を省略 | スキーマ `isError`。何も書かれない |
| `blockers=["..."]` | 書き込み |
| `blockers=[]` | blocker なし (保存済みの blockers をクリア) |
| `blockers` に `""` / 空白のみの要素 | `isError` (`handoff rejected: ... Nothing was written.`)。何も書かれない |

`handoff` も `checkpoint` と同じ受領証を返す (D3d-1): `persisted` (`true` / `false` / `null`) と、
`success = (persisted が true)`。`saved_to` の `"session"` は `persisted: true` のときだけ入る。

#### `checkpoint` / `handoff` が失敗を返したとき — (G2)-NORM-C-REACT

*(規範本文 = chatroom T-checkpoint-silent-partial-write msg-517 §5 の逐語。変えたのは適用範囲の行に `handoff` を足したことだけ (msg-1188 §2)。置き場所 = msg-1108 §3)*

> **(G2)-NORM-C-REACT（checkpoint。エージェント宛・無条件）**
>
> `checkpoint` **および `handoff`** が `success: false` を返した場合、または `persisted: false` を返した場合:
>
> 1. **引き渡しを行わない。** 次ロールを指名しない。
> 2. **再試行しない。** 同一内容の再送を含む。
> 3. **報告する。** 何を書こうとして書けなかったか（`fields_written` / `fields_skipped` / `saved_to`）を人に渡す。
> 4. **stale な状態から作業を継続しない。** 直前の `resume` で得た文脈は、この時点で「次ロールに引き渡せない文脈」である。

**-SEQ の前提 (msg-517 §5 `(G2)-NORM-C-SEQ`)**: -REACT の第 1 項は、checkpoint が引き渡しをまだ取り消せる位置で呼ばれることを前提とする。
G1-static ではコードの caller は無く (msg-1108 §3)、caller は MCP 経由のエージェントで、`NEXT:` 行を checkpoint / handoff の後に書く ∴ 引き渡しはまだ取り消せる位置にあり、前提は成り立つ。

**`isError` の扱い (msg-1190 §2)**: -REACT が発火せず、入力を直して再送してよいのは、**次の 2 つの場合だけ**である。
(a) 欠けたフィールドまたは型違いを名指しするスキーマ検証エラー。
(b) メッセージが `checkpoint rejected:` / `handoff rejected:` で始まり、`Nothing was written.` を含む `isError`。
**それ以外の `isError` (実行時・ネットワーク・想定外の例外を含む) は「何かが書かれたかどうか不明」とみなし、`success: false` と同じく扱う: -REACT の 1–4 に従う。再試行しない。**

## identity と role / embodiment 検証の所在

*(ADR-2026-05-27-09 + ADR-2026-05-29-12 / T-magickit-identity-extension)*

identity (Bohr / Heisenberg / Einstein / human) は `upsert_identity` でクロスプロジェクトに永続化される。
schema は `allowed_roles` / `independence_class` / `persona_description` の 3 軸で、
`independence_class` は upsert 毎に必須・enum 検証 (msg-001 §C-4「書き忘れ不能」)。

**`embodiment` は ADR-2026-05-29-12 で identity レコードから外れ、5 API (`checkpoint` / `resume` /
`chatroom_post_message` / `chatroom_open_thread` / `chatroom_close_thread`) の optional 実行時
パラメータとして自己申告する形に変わった。** 状態遷移を起こす msg type ({handoff, ack, decide} +
close_thread が emit する decide) では非 human 著者は申告必須 (Magickit 側で
`EmbodimentRequiredError` envelope で reject、F-04 enforcement の延長)。enum 初期値は
`web_ai_chat` / `terminal_coding_agent` / `unknown` の 3 値、`browser_ui_automation_gui` は
T15 採用時に拡張 ADR で追加。`upsert_identity` の `embodiment` 引数と Prismind への転送は撤去済み
(T-adr12-step3-embodiment-column-drop の G2'。引数を渡すと FastMCP の引数検証で拒否される)。
Prismind 側のフィールド撤去 (G1) は別 PR で、merge と適用は人が行う。

**Magickit は role × allowed_roles および embodiment mandatory-on-state-transition 検証の唯一の
発火点。Prismind は identity レコードを永続化するのみで role 検証ロジックを持たず、Conclair は
msg/embodiment/role を保存するだけで検証しない。** これは msg-002 §2.2 / msg-003 D-2 +
ADR-2026-05-29-12 §4 で確定した設計判断で、サービス境界 (Prismind = persistence、
Conclair = append-only event log、Magickit = orchestration / enforcement) を尊重するための整理。
代償として「Magickit を経由しない直接呼び出しでは role + embodiment チェックが効かない」ことを
許容する。AI session は必ず Magickit MCP 経由という前提下で「AI 間のドリフト防止」を実現する形
(UI 直叩きへの効力は現時点要件外、msg-003 D-2)。将来 Prismind / Conclair を別 client
(例 Thirdy 経由) から呼ぶ場合は責務配置の再評価が要る。

実装位置はすべて `src/magickit/mcp/tools/chatroom.py`:
`_check_role_allowed` (段 1) / `_check_can_close` (段 2) / embodiment 検証 /
集合定数 `MANDATORY_EMBODIMENT_MSG_TYPES = {handoff, ack, decide}` `HUMAN_IDENTITY_NAMES = {human}`
`CLOSEABLE_ROLES`。`closes_thread` 付き `decide` を `chatroom_post_message` で送る経路も同じ段 2 を
通る (そうでなければ `closes_thread` が段 2 の抜け道になる)。

### role gate 段 1 の発火条件

「唯一の発火点」は enforcement の*所在*の話で、gate が*常時*発火する意味ではない。

| 呼び出し | 挙動 |
|---|---|
| `role` 省略 | 検証しない・`role=null` で記録 (I-3 legacy 互換)。identity lookup も行わない |
| `role` 指定 ∧ identity 未登録 | **msg は通す** (legacy actor を拒否しない)。ただし検証を経ていない `role` は記録せず `role=null` にする |
| `role` 指定 ∧ `allowed_roles` 内 | 通す。`role` を Conclair に記録 |
| `role` 指定 ∧ `allowed_roles` 外 | `RoleNotAllowed` envelope で reject、msg は書かない |
| `role` 指定 ∧ identity lookup 失敗 | `RoleValidationUnavailableError` で reject。**未検証の role を記録しない** |

この表は post / open 経路。**close は最終行だけ挙動が違う** (下の段 2 表)。

**不変条件: 「`messages.role` が非 null ⇔ その値は allowed_roles 検証を通っている」。**
未登録 author を「素通り (role をそのまま記録)」にすると、この不変条件は*未登録の author 名を
選ぶだけで*破れる = gate は協力的な登録済 identity だけを縛ることになる (T-pr-review-11 msg-026)。
∴ 通すのは msg であって role ではない。gate は供給側 opt-in なので caller が `role` を渡さない
限り発火しない (msg-017 §4 I-6)。副次的に、Prismind が別 `user_name` で再起動されて partition が
ずれると全 lookup が「未登録」に落ち、main-chain の `role` が**記録されなくなる** —
未検証 role が検証済と区別不能な形で溜まるのではなく、欠落として可視になる。

**「未登録」は確定回答のときだけ (`_lookup_identity` の契約検査)** — 上表の「identity 未登録」に
落ちるのは lookup が `found=false` と**答えた**ときに限る。`get_identity` の契約は
`{"success": bool, "found": bool, "identity": dict|None, "message": str}` で、permissive 側を
選ぶ条件は `found` が**存在して false** であること ∴ `found` を欠いた (あるいは bool でない)
`200 OK` は「該当なし」ではなく**lookup 失敗**として扱う。ここを truthiness
(`.get("found", False)`) で読むと契約違反の成功応答が outage より*弱い*扱いになり、
`Einstein` (`allowed_roles=["naysayer"]`) が close 段 2 を通過して `close_thread` に到達した
(実測 msg-044 §6.4)。逆向きにも同じ規則 — `found=true` なのに `identity` が無い応答から
`allowed_roles=[]` を捏造して `RoleNotAllowed` を返さない (受け取っていない record について
断定する error になる)。

**`allowed_roles` 自体にも同じ規則**。両 gate が突き合わせる実体はこれで、契約は `list[str]`
(`IdentityInfo.to_dict` が無条件に出す) ∴ **list でなければ lookup 失敗**として扱う。
coercion を許すと 3 通りに壊れた: `True` は `tuple()` で未捕捉 `TypeError`、`"naysayer"` は
`('n','a',...)` に化けて role `"n"` が**通り記録され**る一方 record が実際に与えた `naysayer` は
拒否され、key 欠落は `()` = 上の捏造そのもの。ただし**明示的な `[]` は違反ではない**
(Prismind が「allowed roles 無し」の正当な宣言と定義) ∴ verdict のまま `RoleNotAllowed`。
∴ **契約を満たさない成功応答は verdict ではなく「回答なし」。**

identity の解決は Prismind の `get_identity` (単一レコード・project 横断) を使う。
`list_context_authors` は project スコープで SessionState partition を列挙するため、
**登録済だがその project で checkpoint していない identity は現れない**
(実測 2026-08-02: `spirrow-magickit` の listing は Bohr / Heisenberg / `""` のみで、
登録済の `Einstein` / `human` は不在)。そちらを gate の入力にすると、まさに止めるべき actor が
「未登録」と判定されて素通りする。

### close の段 2 (`closeable_roles`)

`closeable_roles = {implementer, integrator, proposer}` (msg-003 D-3 / msg-005 で確定。
reviewer / dogfooder は除外、Einstein は `allowed_roles=[naysayer]` で構造的除外)。

| close の呼び出し | 挙動 |
|---|---|
| author が `human` | **段 2 免除** (I-8)。human の実レコードは `allowed_roles=["human"]` ∴ 確定形をそのまま適用すると交わりが空になり ADR-2026-06-04-19 D-5 の human Tier-C force-close ごと死ぬ。`closeable_roles` に足すのではなく免除で解く (足すと全 identity の語彙に "human" が入る)。**human の close は identity service に依存しない** — lookup 不能なら `role=null` に落として close 自体は通す (msg-041 Q6)。ただし記録が「不可」と答えた名乗りは outage でなく verdict ∴ `RoleNotAllowed` のまま |
| identity 未登録 | 段 2 skip (I-9 / legacy 互換)。根拠は**未登録 identity 自身が close している**こと — `claude-code` は未登録 (2026-08-02 実測) で spirrow-voxelworld の `T-T183-plan-scope` を close 済 |
| `allowed_roles ∩ closeable_roles ≠ ∅` | 通す |
| `allowed_roles ∩ closeable_roles = ∅` | `RoleNotAllowedToClose` envelope で reject。decide は書かない |
| identity lookup 失敗 | `CloseRoleValidationUnavailableError` で reject (**fail-closed**)。`role` の有無に関わらずこれを返す — **close 経路は段 1 の `RoleValidationUnavailableError` を返さない**。あちらの救済策「`role` を落として再送」は段 2 が確実に拒む ∴ close で返せば「必ず失敗する再試行」を勧める罠になる (msg-041 Q3)。escape hatch が無いのは設計で、identity service を落とせば通る gate は落とせない caller だけを縛るから |

段 2 は **`role` の名乗りでなく identity の常設 `allowed_roles`** を見る ∴ `role` 省略で回避できない。
名乗りベースへの変更 (D-14 / msg-037 §4) は独立検証 (msg-041 Q1) が**確定形の維持を endorse** —
段 1 が既に「名乗り ⊆ 常設」を保証しているので名乗りベースは数学的に等価かつ `role` 省略で
素通りする ∴ 実装変更なし。

**段 2 の性質**: `author` は MCP 層で認証されていない ∴ これは **misconfiguration guard であって
authorization boundary ではない** (msg-041 Q5)。正しく振る舞う actor が役割外の close をするのは
止めるが、詐称する actor は止められない。段 2 は Conclair 接触前 (Magickit 内) に完結する ∴
段 1 = owner チェック (Conclair の `assert_owner_can_close` → 403) とは error_type でも到達順でも
区別できる。

## chatroom の運用ルール

msg type と status 遷移 (Conclair 側で 1 transaction / msg INSERT + thread UPDATE + event INSERT が atomic):

| type | 用途 | status 遷移 |
|---|---|---|
| `propose` | 議論の起点 (thread 開設時のみ) | open_thread が処理 |
| `question` / `answer` / `report` | 確認 / 回答 / 進捗報告 | なし |
| `handoff` | 相手 AI に作業を渡す | active → awaiting_reply |
| `ack` | handoff を受領 | awaiting_reply → active |
| `decide` | 結論 (`closes_thread` と組で close) | closed thread に投げると `ChatroomStateError` |

- msg_id 採番は Conclair 側で `pg_advisory_xact_lock(hashtext(project))` により直列化、衝突なし
- close は thread.owner と一致する author のみ (それ以外は `ChatroomPermissionError`)
- `mode="summary"` の filter 効果は resolved 時のみ (active/awaiting_reply では full と同じ)
- **`chatroom_mark_read` が read cursor を進める唯一の手段**。`get_thread` / `list_threads` は
  read-only で cursor を変えない (誤った auto-mark で「見たことにされる」事故を防ぐ意図的な分離)。
  cursor row が無い thread は**全 msg 未読扱い** (handoff 見落とし防止の安全側 default)
- **session 開始ルーチンに `chatroom_my_unread(project, identity_name=自分)` を組み込む**と
  対応漏れを構造的に減らせる

### フォーム経由の書き込みで日本語を壊さないこと (`web/mojibake.py`)

`/ui` の write は `application/x-www-form-urlencoded`。Starlette のパーサは本文を
**`latin-1` で decode してから** `%XX` を走査し、`unquote_plus` が escape を UTF-8 として
解釈し直す (`formparsers.py`: `field_value.decode("latin-1")`)。ここでの latin-1 は言語指定ではなく
**バイトを失わずに文字列化するための恒等写像**で、これは urlencoded の規格 (percent-encode 済み
ASCII 本文を前提) に従った正しい実装。

∴ **percent-encode されていない生の UTF-8 バイトを本文に入れると `%` を通らず latin-1 のまま残り、
文字化けが archive に焼き付く**。ブラウザは必ず percent-encode するので UI からは起きない。
起きるのは `curl -d "content=日本語"` のような直叩き。**curl なら `--data-urlencode` を使うこと。**
MCP ツール / `/v1` JSON API は JSON なので無関係。

実害: 2026-08-03 の `scratch-ui-write-probe` の 3 件 (archive 3,246 件中これだけ)。
messages は append-only で更新 endpoint が無いため**後から直せない**。修復は直接 SQL になるので
放置と判断 (2026-08-11)。

対策は **警告であって拒否ではない** — 拒否すると「文字化けの実例を chatroom に貼る」ができなくなり、
この種のインシデントを議論する運用と噛み合わない。`_flash` が `title` / `propose_content` /
`content` / `summary_content` を検査し、latin-1 往復で復元できたら復元候補付きの警告を
success flash の下に出す (`alert-error` を使うのは `conclair.js` が `.alert-success` を 6 秒で
自動消去するため。消える警告は警告ではない)。
誤検知は構造的に狭い: `latin-1` に encode できる時点で全文字 U+00FF 以下 (CJK・絵文字・約物が
1 つでも入れば除外)、さらに UTF-8 として decode するにはアクセント文字の直後が継続バイト
0x80–0xBF である必要がある。実欧文は「é」の次が ASCII 英字なので必ず失敗する。
実測: archive 3,243 件の正常メッセージと仏独西北欧葡・通貨記号・ソースコード検体で hit 0。

### probe の仕様と否定報告 (R-spec / R-report)

probe（本番の挙動を合成入力で確かめる 1 回の書き込み + 測定）には、書く側と報告する側に
1 本ずつ規則がある。どちらも **正常なものを異常・到達不能に見せ、受け手を誤った修理へ導く**失敗を防ぐ。

- **R-spec（仕様を書く側）**: pass 条件を書いたら、**その条件に到達できる actor の集合**を
  **probe で許可した actor の集合**と照合する。一致しないと probe は「壊れている」と
  「測っていない」を区別できない。
  実例: pass 条件を出せる identity が 1 つしか無いのに、それより広い identity 集合で撃ってよいと
  書いたため、配線は正常でも fail が出る仕様になっていたケース。
- **R-report（結果を報告する側）**: 否定的な観測（到達できない / capability が無い / 機能しない）は、
  **撃った invocation と返ってきた error を逐語で添えて**初めて報告になる。
  逐語が無いと「対象が無い」と「呼び方を間違えた」を区別できず、受け手は前者と読む。
  実例: HTTP 到達不能の報告が、実際には proxy 設定と失効確認 flag の不足であったケース。

適用範囲: R-spec は probe の仕様に、R-report は capability の自己申告と probe の否定的結果に掛かる。
「実装していない」「読んでいない」のような作為の不在には掛からない（添える invocation が無い）。
R-report が求めるのは「疑え」ではなく「貼れ」である。否定報告を受け手が毎回検証する運用にはしない。

経緯: chatroom `spirrow-magickit` / `T-integrity-flags-sanctioned-force-close`。

## ループ自律制御 (HOLD / RESUME)

プロジェクト単位の 3 値 — `run` (完全自律) / `supervised` (設計ループのみ。human decide と
PR-gate RC だけがコードに到達) / `hold` (停止)。**未設定は `run`**。状態は Conclair の
`project_control` に永続化され、Conclair `/ui` のウィジェットと `loop_control_*` ツールが
**同じレコード**を更新する。

- **`set` と `report_observed` を 1 ツールにまとめない。** ループに setter を渡さない、を後で
  実現するには「引数を落とす」ではなく「ツールを渡さない」が必要で、それは分離されている時に
  しか言えない。同じ理由でこの 3 ツールを `chatroom.py` に同居させていない — backend service が
  同じだけで主題が違い、chatroom ツールを与えた相手にループの停止・再開まで与えたことにはならない
- **取得失敗は `hold`** (呼び出し側 = mindwire の責務)。∴ 本ツールは**既定値を捏造しない**:
  未設定プロジェクトは 200 + `configured:false` + `desired_state:"run"` で返り、error envelope
  (`error_type` あり・`desired_state` なし) または例外は「読めなかった」を意味する。
  この 2 つを取り違えると全プロジェクトが止まる (または止まらない)
- **即時停止ではない。** `set` は「次にループが読んだ時に効く」もので、実行中のターンは完了する。
  反映されたかは `observed_*` が `desired_*` に追いつくかで判断する
- `actor` は**記録であって認証ではない** (tailnet が信頼境界)

UI 経路: `chatroom_proxy` が `POST /ui/projects/{p}/control` を**唯一の POST としてパススルー**する
(chatroom writes は `chatroom_writes` がゲート付きで先取りするが、loop control には掛けるゲートが
無い — role も msg も持たず、tailnet が信頼境界だから)。これが無いと :8443 経由でウィジェットは
描画されるがボタンが 405 になる。

## deploy 実行 (`deploy/`, `mcp/tools/deploy.py`)

merge はどこからでもできるが、live にできるのは systemd と alembic 履歴のあるこのホストだけ。
その渡し場。詳細は [`docs/deploy-runner.md`](docs/deploy-runner.md)。

- **手順は持たない、対象は持つ**。repo ごとの deploy の形は Claude Code エージェントが現物を
  読んで決める。magickit が持つのは allowlist (`deploy/registry.py`)・ref・承認・記録の 4 つ
- **ref は `origin/main` 固定**。`deploy_request` に ref 引数が**無い**（検証ではなく不在）。
  人間は承認時に理由付きで override できる
- **承認は認証済みインスタンスにしか無い**。`deploy_approve` は `MAGICKIT_AUTH_DISABLED=1` の
  tailnet 面には**登録されない** ∴ ループは自分の deploy を承認できない。無認証面から届く能力は
  「要求を 1 行書く」まで
- **MCP サーバ自身は deploy を実行できない**（`NoNewPrivileges` で sudo 不可、repo は read-only。
  実測）。`systemd-run --user` で runner を出し、runner が `sudo systemd-run --system` で
  sandbox 付きのエージェント unit を出す。**`--user` では sandbox 指定が黙って無視される**ので
  エージェントは `--system`
- **restart と health は runner がやる**。エージェントの仕事から特権を外すためで、その結果
  エージェント unit に `NoNewPrivileges=true` を掛けられる
- **migration だけ硬い**: backup を無条件に先に取る / `HEAD == origin/main` でなければ gate を
  閉じる / ref override は migration を自動解禁しない / **revision を前後で読んで検出**する
  (deny 規則は列挙にすぎず境界ではない)
- **migration を走らせるのはエージェントだけではない**。conclair の unit は
  `ExecStartPre=alembic upgrade head` を持つ ∴ **再起動そのものが gate を素通りする**。だから
  gate が閉じているときは**未適用 migration を持つ commit を deploy しない**(`alembic current`
  vs `heads`)。エージェントへの deny だけでは塞げない穴
- **対象は conclair / lexora / cognilens / prismind の 4 つ**。rag-server と ue-investigator も
  当ホストで動くが **git working tree ではない**(実測)ので対象外
- **`spirrow-magickit` 自身は意図的な carve-out**。「runner が restart で死ぬ」は**誤り**だった
  (runner は user transient unit で system サービスの停止を生き残る、実測)。残る理由は
  **失敗を報告する tool 自身が落ちる**こと ∴ magickit だけ「調査にホスト到達が要る」状態になる
- **rollback は承認付きの `deploy_rollback`**。呼び出し側は commit ではなく**過去の deploy** を
  名指しし、sha は magickit の記録から読む。migration を当てた deploy の rollback は拒否
- **health check は本文を読まない**。cognilens/prismind に平の health は無く SSE mount が答える ∴
  `httpx.get` だと健全なサービスで必ずタイムアウトする(実測)。`httpx.stream` でステータス行のみ
- 閲覧用に **`/dashboard/deploys`**。**承認ボタンは条件付きで出る**(下記の扉 3)
- **承認の扉は 3 つ**: 認証済み MCP(claude.ai 経由・`magickit.spirrowgames.dev` → :8114)と、
  ホスト上の `python -m magickit.deploy.approval <id> --by <name>`。**検査は 1 実装を共有**し、
  監査に `approved_via` が残る。後者が新しい権限を与えるわけではない — ホストのシェルは
  `{{USER_SERVICES}}`(NOPASSWD:ALL)で要求 JSON を直接書けるので、**追跡できない迂回を記録された行為に
  変えているだけ**。ループはシェルを持たないので使えない(= ゲートが本物なのはそちら側)
- **3 つ目はダッシュボードのボタン**(`approved_via=tailnet-identity`)。長らく
  「ここにボタンがあってはならない」と書いてあり、その理由(無認証面に restart を渡すな)は
  正しかった。**変わったのは危険許容度ではなく「行為者が分かるようになったこと」** —
  `tailscale serve` は tailnet ユーザの identity を**クライアントが上書きできない形**で
  ヘッダに載せる(実測 2026-08-27: proxy 経由の偽装ヘッダは本物に上書きされ、backend 直叩きでは
  素通りした) ∴ **`server.host` を `127.0.0.1` に変えたことがこの認証の成立条件**。
  0.0.0.0 に戻すと LAN の任意の端末が identity を名乗れて `web/identity.py` の検査が
  全部飾りになる。承認は `deploy.approver_logins`(**既定は空 = 誰も承認できない**)に載る
  **ユーザログイン**に限る ∴ ユーザログインを持たない **tagged device(= 自律ループ)は
  構造的に除外**され、「ループは自分の deploy を承認できない」は保たれる。
  **ref override と migration 解除はこのボタンに無い** — 理由を書かせる必要がある R-1/R-2 の
  逃げ道を、一番押しやすい経路に置かないため。CSRF は別問題なので別に見る(identity は
  「誰のブラウザか」であって「誰の意図か」ではない)
- **4 対象すべて 2 面 + symlink 方式**(2026-08-16、cognilens をパイロットに横展開)。`services/spirrow/spirrow-cognilens`
  自体が symlink ∴ **unit は無改修**。runner は待機面で pin→backup→agent→**切り替え**→restart の順に
  なり、切り替え前は誰もサーブしていない ∴ 失敗しても live は無傷(自動 rollback が要らない理由)。
  in-place 経路もコードとしては残存(新規対象は in-place で始めて後から移せる)。罠 2 つ:
  **待機面で `source venv/bin/activate` すると live 面の venv が有効になる**(焼き込みパスが安定
  symlink 側)/ **`.gitignore` の末尾スラッシュはディレクトリにしか一致しない**ので `data/`
  `backups/` を symlink 化すると ignore が外れて pin が dirty 判定で拒否する(3 repo で修正済み)
- **git は ignore されたファイルを黙って上書きする**(実測)。commit が「ここでは ignore されている
  パス」を追跡し始めると fast-forward merge が警告なしにホストのコピーを置き換え、しかも ignore
  されたファイルは dirty 判定に出ない。**lexora/cognilens/prismind は systemd が実行する
  `start.sh` を ignore している** ∴ pin は blob hash で検出して拒否する
  (`pin.would_silently_overwrite`)。内容同一なら通す

## ホストの調査 (`hosts/`, `mcp/tools/host.py`)

開発環境から ssh なしでサービスホストを調べる口。設計は chatroom `T-host-task-request-with-human-approval`
(msg-1750〜1777、裁定 msg-1770)。**今あるのは手順 1 (調査) だけ**で、設定変更の依頼・承認・適用は無い。
詳細と実測は [`docs/host-tasks.md`](docs/host-tasks.md)。

- **「読み取りだけ」は分類ではなく構造で言う** (R-1)。プローブは `PROBES` の固定関数、引数は registry の名前か
  上限付き整数だけ、実行は固定 argv をシェルなしで。**自由文の調査・grep・パス引数を足さない** —
  足した瞬間に承認なしの口が承認の要る口に変わる。一覧に無い調査はプローブを足す PR の合図
- **出力は通さず組み立て直す** (msg-1772 Obj-2-2)。field 名は中身を保証しない (アプリは `MESSAGE_ID` に
  何でも書ける。注入して実測)。`fields` の検証を通らない値は落として `omitted` に件数。`secretscan` は
  最後の検査であって境界ではない
- **env のキー名は 2 つの読み手の両方が設定する名前だけ** (`hosts/envfile.py`)。systemd と python-dotenv は値の終わりを
  違う位置で読む (`\'`・`export`・行末の `\` など)。規則を「説明」すると読み違えるので (msg-1976 → msg-1979)、
  両方の parser を**移植**し、生成ファイルで本物と突き合わせる (`tests/envfile_corpus.py`)。
  systemd を上げたら記録を取り直す
- **ログ本文は返さない** (裁定 2)。本文を返す口は Takahito が実測 (msg-1778) を見て決めるまで作らない。
  grep も入れない — 本文を伏せたまま一致件数を返すと本文の oracle になる
- **host は論理名 `services`** (実ホスト名ではない)。出力にもパス・アドレスを出さない — プローブの出力は
  エージェント文脈に入り、chatroom / PR 本文へ流れる
- **magickit 自身は target にならない** (R-4)。名前の接頭辞で表より先に拒否 (`deploy` の self carve-out と同じ形)
- **登録ファイルは `/` から 1 要素ずつ `O_NOFOLLOW` で辿る** (`hosts/fs.py`)。1 回の `open(O_NOFOLLOW)` は
  最後の要素しか守らない。pytest の `tmp_path` は world-writable の `/tmp` 配下なので、テストは `base=` を渡す
- **無認証面に載る** ∴ 頻度上限 (`hosts/limits.py`) がある。拒否した呼び出しは上限を消費しない
- ホストでしか回せない試験 (journal 注入・サービスと同じ sandbox) は `tests/host/`、`MAGICKIT_HOST_TESTS=1` で opt-in

## やること (`web/board.py`) と 停止 (`web/stops_view.py`)

2026-12 の再設計 ① で、板 (kanban) を **受信箱** と **停止ページ** に分けた。
全ページ共通のサイドバー・見た目の決まりは `base.html` と `dashboard.css` の `:root` 変数にある。

### やること = 人を待っているものだけ (`/dashboard/decisions`)

左に一覧、右に詳細。種類は 3 つ (`board.inbox_type_of`)。**ループの「動きがない」は載せない**
(人の判断ではない ∴ 停止ページへ):

| 種類 | 何から来るか |
|---|---|
| 判断 | 判断材料 (`head_msg_id` == thread の `last_msg_id`) / parked index の `decision` / deploy 承認待ち |
| 人手タスク | parked index の `operator_work` / `misroute`、Summon |
| merge 待ち | parked index の `merge_wait`、板の merge lane (`board_merge_lane_enabled`) |

- **`HUMAN-TASK:` / `MERGE-WAIT:` を magickit は解析しない。** mindwire が分類して
  `parked_lane` として PUT してくる (`/v1/decisions/{p}/parked`) ∴ 受信箱はそれを読む。
  PR ページの「マージ待ち」(org 検索) は重複するので混ぜていない
- parked 行は材料カードと同じ key (`decision:{p}:{t}`) ∴ 二重に出ない。落とすのは
  「進んだと分かる」とき (head が動いた / closed / 自分の decide) だけ。読めないだけなら残す
- **判断は「材料がある」ではなく「材料の head が thread の末尾のまま」で選ぶ**
  (materials は削除しない ∴ 存在だけで並べると回答済みで埋まる)。判定は判断ページの
  `_classify_judgement_state` と同じ
- タブ `未対応 / 対応中 / 保留` は**僕の状態**で magickit が持つ (`core/board_lanes.py`、
  `new` は行の不在)。`完了` は**世界の状態** (live 集合から落ちた) ∴ 手では移せない
  (`POST /_lane` が `done` を拒否)。`board_seen` を毎描画 UPSERT するのはそのため
- **人の番の判断は、詳細ペインに判断ページと同じものを描く** (2026-12-06、Takahito:
  「右側に出る判断詳細は独立した判断ページと同じ内容にして」)。context は
  `decisions.build_judgement_context`、テンプレートは `partials/decision_judgement.html`、
  見た目は `partials/decision_styles.html` ——— 判断ページと右ペインが**同じ 1 つ**を使う。
  右ペイン用の簡略版を作り直さない (`test_the_detail_draws_the_same_judgement_as_the_decision_page`
  がフォーム全体のバイト一致で固定)。判断ページに無いのは人手タスクの「頼まれている作業」だけで、
  判断 UI の上に別に置く。人の番でない・閉じた・読めないときはフォームを出さず 1 行の案内
- 詳細は PC 幅では sticky のまま**中だけスクロールする箱** (`max-height: calc(100vh - 32px)`)。
  判断ページ相当の中身は画面より高く、sticky のままだと送信ボタンに届かない
- 投稿は判断ページと同じ経路 (`_decision_form=1`)。**判断フォームは常に `_return_to` を持ち、
  成功したら受信箱に戻る** (判断ページから送っても同じ。スレッドには飛ばない)。
  `chatroom_writes._safe_return_to` が `/dashboard/decisions` 以外を拒否する (open redirect 防止)。
  戻り先には `posted_project` / `posted_thread` / `posted_msg` が付き、受信箱が
  「裁定を投稿しました」とスレッドへのリンクを 1 行出す (`board._posted_notice`。リンクは
  id から組み直す ∴ query を細工しても別のページには飛ばない)。inbox.js が URL から外す
- 「人に聞くべき判断だった？」は既存の escalation label (`_esc_label` = should_ask /
  should_not_ask) にそのまま載せている
- **スレッドへのリンクはすべて Magickit のチャットルーム** (`/dashboard/chatroom?project=&thread=`、
  `decisions._thread_page_url`。`#msg-N` を付けると `chatroom.js` がその発言まで送る)。
  Conclair の `/ui` (サイドバーが無く戻れない) を指すのは、チャットルームの「Conclair UI で開く」
  (`decisions._conclair_thread_url`) だけ

#### 「次の担当」の既定 (`web/decision_next.py`, `core/decision_next_hints.py`)

Takahito 2026-12-06:「NEXT は僕の裁定時点で決まっている。デフォルト値を入れておいてほしい。
変更したいときは手動で変更する」。それまでの既定「宛先を送らない」は、選択肢の本文に `NEXT:` 行が
無い ∴ 触らずに送ると I-20 で必ず拒否された。

- **選択肢ごとに推定する**。宛先は「どの選択肢を選んだか」でほぼ決まる (同じスレッドでも
  「設計を直す」なら Bohr、「実装する」なら Heisenberg)。スレッドの形 (駐機 msg の著者・
  `NEXT:` 行・owner) から決める案は過去 92 件で 20〜45% (常に Bohr で 52%)。選択肢と直近 4 発言を
  Lexora **light** に渡す推定は 53 件中 37 件 (70%) 一致 ∴ **初期値にしか使わない**
- 作るのは**材料の PUT の直後に裏で** (`schedule_for_material`。スレッドが材料の head より
  進んでいたら作らない)。画面を開いた時点で無ければ `decisions.next_hint_wait_seconds` (6s) だけ待ち、
  間に合わなければ fallback で描いて推定は続ける。同じ材料の推定は同時に 1 本 (`_INFLIGHT`)。
  結果は `decision_next_hints` table に `head_msg_id` と**材料の指紋** (`material_fingerprint` =
  問いと選択肢の id・label・gain・loss) 付きで 1 スレッド 1 行。**失敗も保存する**
  (同じ材料で Lexora を叩き直さない)。head が同じまま選択肢だけ差し替えられることがある ∴
  head だけをキーにすると、別の案を指す `A` に古い推定が付く (PR #151 gate Obj-1)。進行中の
  推定 (`_INFLIGHT`) も指紋ごとに別。差し替え前の材料の推定が後から終わっても、そのスレッドで
  最後に PUT された材料 (`_LATEST`、プロセス内) と違えば保存しない出力は json_schema で id ごとに候補名の enum に縛り、
  それでも `parse_hints` で照合し直す
- 候補は `decisions.next_roles` (役割の説明。Prismind の persona は使えない) のうち
  `next_participant_choices` にあり `human` でない名前。描画時に select の中身
  (Prismind 登録済み) と突き合わせる (`usable_hints`)。**human / Fermi は既定にしない**
  (止める宛先・決裁者で、触らずに送るとループが止まる)
- 既定の決め方 (`initial_target`): 選んだ選択肢の推定 → 未選択なら推奨の選択肢の推定 →
  `decisions.next_fallback_authors` (Bohr / Heisenberg) のうちスレッドで最後に発言した人 →
  「宛先を送らない」。radio の `data-next` / select の `data-fallback` を `static/js/decision.js` が
  読んで、選択肢を選ぶたびに select を切り替える。**人が select を触ったら (`data-touched`)
  以後は切り替えない**。入力を保った再描画 (400) では最初から touched。**再描画では推定を使わない**:
  送った宛先が検証を通る候補に残っていればそれ、無ければ「宛先を送らない」に落として「選び直して
  ください」を 1 行出す。推定や直前の作業者を代わりに入れると、touched ∴ 選択肢を変えても動かず、
  再送で人が選んでいない相手に回る (PR #151 gate Obj-2)
- **テストは本物の Lexora を叩かない**: `tests/unit/conftest.py` の `isolate_decision_next_hints`
  (autouse) が `infer_hints` を AsyncMock (既定 `{}`) にし、保存先を一時ファイルにし、
  `schedule_for_material` を no-op にする。これが無いと判断ページを描くテストが :8110 を叩き、
  作業ツリーの `data/magickit.db` に書いた (実際に起きた)
- 一覧は `collect_cached` (15s) — サイドバーの件数 (`/dashboard/_nav_counts`) と共有

#### 判例 (`web/precedents.py`, `core/precedents.py`)

設計「判例による一次対応」(2026-12-09) の単位 1。裁定を送るたびに、送信時点の判断材料・人の答え・
経路・ラベルを `precedents` table に 1 行残す (追記式、ラベルと同じ DB ファイル)。Prismind の
`add_knowledge(category="precedent")` に索引を裏で 1 件書くが、**正本は SQLite** (索引は無くても行は残る)。

- **記録するのは判例の欄を描いたフォームからの送信だけ** (`_prec_scope` が届いたとき。
  `_decision_form` と同じ opt-in)。さらにサーバ側で「人の番だった」(`_is_waiting_on_the_human`) を
  確かめる。「判断待ちではありません」の書き足しは判例にしない
- **fail-open**: 記録・索引が失敗しても裁定の送信と 303 は変わらない (`commit_precedent` は例外を投げない)
- **常設 (`standing`) は人が印を付けたときだけ**、原則の一文が必須。**第 1・3・6 条のタグが付いた件は
  常設にできない** (`standing_blockers`)。この検査は**送信の前**で、拒否は 400 で入力を保って描き直す
  (裁定は送らない。印を外せば送れる)。タグを確かめられないときも常設だけ拒否する。store も同じ規則で拒否する
- 判断材料を写すのは材料が新鮮なとき (head == 材料の head) だけ。古い材料の問いを判例に残さない
- `GET /v1/precedents` は件数と一致率を測るための export (無認証・tailnet、ラベルの export と同じ)
- retire / supersede の操作はまだ無い (列だけある)

#### 前例のヒント (`web/decision_precedents.py`, `web/precedent_search.py`)

単位 2。材料の PUT の直後に裏で 1 回作り (`decision_next` と同じ型: 同時に 1 本・head と材料の指紋で
1 スレッド 1 行・失敗も保存)、判断フォームの初期値と「前例どおり送る」の中身にする。

- **投稿はしない。** 送るのは人のボタンだけ。「前例どおり送る」は判断 form の外の別 form
  (`partials/precedent_apply_form.html`、ボタンは `form=` 属性) で、判断 form と同じ action・
  同じ `_decision_form=1` ∴ 同じ検査をすべて通る。宛先も NEXT 行も無ければ I-20 で必ず落ちるので
  ボタンを出さない
- **経路で分ける**: `next_human` だけ前例の照合 (LLM)。仕組みのフォールバックは定型文で LLM を
  呼ばない — R6 (`human_stop=already_reviewed`、merge 待ちを除く) → `NEXT: pr-review <PR>`・宛先なし /
  `absent_next` → 継続の一文・直前の作者 / guard (i) (`human_stop=guard_i_redirect`) で止められた
  投稿の PR がちょうど 1 本 (URL か `owner/repo#n`、mindwire の `parse_pr_ref` と同じ) で merge 済み
  → 読み取り確認の一文・その投稿の `NEXT:`。**R6 と guard (i) は mindwire が送る `human_stop` で
  見分ける** (本文の言い回しから分類しない)
- **照合は `precedent_search.search_precedents` の 1 か所** (MCP の `precedent_search` も同じ関数)。
  Prismind は索引で、状態・範囲は SQLite の行で判定し直す。退役は Lexora にも渡さない。
  `project` は同じ project、`thread` は同じスレッド (スレッドを渡さない呼び手には返さない)、
  `global` はどこでも (索引は project 空で書いてある)。**引用は裁定の文面** (選んだ選択肢・人の
  自由記述・原則の一文のどれか) **に部分一致したものだけ** (ラベルの `basis_quote` と同じ正規化)。
  当時の問いは引用として認めない
- **失敗は「当たりなし」と言わない**: Prismind / store / Lexora の失敗・時間切れは
  `outcome=unavailable` (`stage` と `timed_out` 付き)。既存の `PrismindAdapter.search_knowledge`
  は `success:false` を `[]` にしてしまうので、照合は `search_knowledge_checked` を使う
- 送ったとき、カードに出ていたヒントと「提案どおりか」を判例の行に残す (`hint_kind` /
  `hint_precedent_id` / `hint_followed` / `hint_json`)。一致率はこれで数える
- **テストは本物を叩かない**: conftest の `isolate_decision_precedents` (autouse) が `get_hint` を
  「ヒントなし」、`search_precedents` を「当たりなし」、`pr_merged` を「分からない」にする。
  本物を試すテストは `REAL_*` を戻す
- 設定: `decisions.precedent_match_*` (tier の既定は medium = 設計の仮置き) /
  `precedent_search_timeout_seconds` / `precedent_hint_wait_seconds`

#### まとめて承認 (`web/decision_bulk.py`, `/dashboard/decisions/bulk`)

単位 3。やることの判断のうち「前例どおり送る」を出せるもの (判断ページのボタンと同じ条件) を、
送られる本文 (`post_message` と同じ `_compose_decision_body` → `_maybe_append_next`) つきで並べる。
行は詳細ペインと同じ `board.build_item_detail` から作る ∴ 画面の提案は判断ページの提案と同じ。

- **チェックは既定で付けない。** 送るのは人がチェックして押したものだけ
- **1 件ずつ `chatroom_writes.post_message` (ルート関数そのもの) を呼ぶ。** 検査 (I-20・起動できない宛先・
  role・close の gate・判例の記録) はそこで 1 件ごとに走る。拒否の文言は `_render_decision_error` が
  `request.state.decision_error` に残し、それを結果に 1 行出す。1 件の拒否で残りは止めない
- 送る直前に 1 件ずつ「表示したときから動いていない」を確かめる (`_moved_since_shown`: head・材料の
  指紋 = ヒントの `material_fp`・人の番)。同じ POST の再送は 1 度目の投稿で head が動く ∴ 送らない
- form がおかしければ (範囲外の行・欠けた値・同じスレッド 2 回・上限 30 件超) 何も送らず 400

**読めないものは空欄にしない。** Conclair が読めなければ「0 件」ではなく判定不能と書く。

### 停止 = 止まっている / 止まりかけているもの (`/dashboard/stops`)

ページは 2 つの一覧を出す。止まっているもの (stall ledger から届いた集合) と、
動きのないループ (`ops.classify`)。サイドバーの「停止」の件数はこの 2 つの合計
(`nav.py`)。

#### 受け口 `PUT /v1/stops/{host}` (送り手 = mindwire の stall ledger) — `web/stops.py`, `core/stop_ledger.py`

Thread spirrow-mindwire/T-unified-stop-watchdog。stall ledger (sg-tomtebo-01 の scheduled task、
15 分ごと) がループの唯一の停止 watchdog で、毎 tick に**今開いている停止の集合を丸ごと** PUT する。
人待ちの一覧 (`PUT /v1/decisions/{project}/parked`) と同じ形・同じ扉 (無認証の tailnet) で、
書くのは表示用の一覧だけ (操作は起こさない)。

- **`host`**: `[A-Za-z0-9._-]+` に一致し、`.` / `..` ではないこと
- **body** (schema 1。JSON object):

  | key | 型 | 約束 |
  |---|---|---|
  | `schema` | int | `1` 固定 (`true` は不可) |
  | `generated_at` | str | ISO-8601 UTC、末尾 `Z` |
  | `stale_after_seconds` | int | `1..2**63-1` (SQLite INTEGER の上限。`true` は不可)。この秒数を超えて次の報告が無ければページが赤くする |
  | `stops` | list | 各行 `{unit, since, next, reason, next_action?}` |
  | `stops[].unit` | str | 空でない。kind prefix (`thread:` / `pr:` / `quarantine:` / `conductor:` …) は**検証しない** |
  | `stops[].since` | str | ISO-8601 UTC、末尾 `Z` (最後に動いた時刻) |
  | `stops[].next` | str \| null | **key 必須** (無い = 400)。値は null 可 |
  | `stops[].reason` | str | 必須。空文字可 |
  | `stops[].next_action` | str | 任意 (#137、「誰が何をすれば解消するか」1 行)。null / 欠落は「無し」、あれば str でなければ 400 |
  | `blind` | list | 各行 `{source, outcome, since, next_action?}` (監視の入力を読めていないもの) |
  | `blind[].source` | str | 空でない |
  | `blind[].outcome` | str | 必須 |
  | `blind[].since` | str | ISO-8601 UTC、末尾 `Z` |
  | `blind[].next_action` | str | 任意 (stops と同じ規則) |

- **replace-all per host**。`stops: []` は正しい入力で、その host の集合を空にし受信時刻を更新する
  (= 「報告は届いている」の印)。`stops` / `blind` の key 自体は必須
- **知らないキーは捨てる** (トップレベルも行も)。保存するのは上表の key だけ
- **`unit` の kind を検証しない理由**: 送り手が kind を 1 つ増やした日に tick ごと 400 になると
  watchdog が丸ごと見えなくなる。知らない kind はページが素の文字列で出す
- **400 `InvalidStopsPayload`**: 検証違反が 1 つでもあれば何も保存しない (前の集合が残る)。
  envelope は `{error_type, error, details}` で、`error` は最初の違反 (`stops[3].since must be …` の形)
- **503 `StopsStoreUnavailable`**: store が書けない (rollback 済み、前の集合が残る)。
  `details` は `{host}`
- **200**: `{host, received_at, stop_count, previous_stop_count}`。`received_at` は
  **magickit の時計** (送り手の `generated_at` ではない。途絶の判定はこちらで行う)。
  `previous_stop_count` は初回受信なら `null`
- **GET は無い** (確認用の読み口を置かない。見るのはページ)
- **body の読み方** (#138, `web/json_body.py`): handler が自分で読む ∴ body が無い / JSON の
  `null` / 壊れた JSON (`NaN` 等の非 JSON 定数を含む) / JSON でない Content-Type も、すべて
  400 `InvalidStopsPayload` (FastAPI の 422 は返さない)。JSON として読む Content-Type は
  「ヘッダ無し」か `application/json` / `application/*+json`。人待ちの一覧の PUT も同じ

#### ページ側

- **止まっているもの**: 全 host の行を 1 つの表に出す (対象 / 理由 / 止まってから / 次 / 送り元)。
  `thread:{p}/{t}` は Magickit のチャットルームのスレッドへ、`pr:{owner}/{repo}#{n}` は GitHub へリンク、
  他の kind は素の文字列。経過は 48 時間未満は時間、以上は日。`next_action` があれば「次」の欄に
  それを出す。blind は host ごとに「監視の入力を読めていません」の下に並べる。0 件なら
  「いま止まっているものはありません」
- **送り元カードの赤が要**: ページは別の機械で動くので、sg-tomtebo-01 ごと止まった (または
  ledger が死んだ) ことは「報告が来なくなった」としてしか見えない。
  `now - received_at > stale_after_seconds` (送り手自身の申告値。Discord の
  `stop_ledger_watch.is_stale` と同じ判定) で、カードの点が赤になり、上の件数カードが
  「N / M 受信中」の N を減らし、「{host} からの停止監視の報告が {N} 分途絶えています…」の帯が
  最終受信時刻 (JST) 付きで出る。役割名は `stops.source_roles`
- **一度も受信していない** → 「停止監視の報告をまだ受け取っていません」(件数カードは `—`)。
  **store が読めない** → 「停止の一覧を読めません（理由）」。どちらも 0 件と見せない
- **動きのないループ**: `ops.classify` が `stalled` / `held` のもの。**しきい値は
  `ops.stall_seconds(settings)` = `ops.stall_minutes` (既定 30) の 1 か所だけ** ∴ 稼働状況の
  「停止疑い」と件数が必ず一致する (テストで固定)。`stops.long_stall_hours` (既定 24) 以上は注意色。
  見出しの横に一度だけ「止まったとは限りません。長いターンの途中でも出ます」
- 「確認済み」は lane store の `loop:{project}` に fingerprint (状態+heartbeat) 付きで置く付箋。
  一度動いてまた止まると fingerprint が変わって外れる。ループは動かさない

## Projects と Tasks (`web/ledger.py`)

2026-12 の再設計 ③ で中身を差し替えた。以前は自前 SQLite の workspace / project / 実行キューを
出していたが、そこには初期の「Default Project」と 2026-01〜05 の試験用タスクしか無かった。

- **Projects** (`/dashboard/projects`) = Conclair のプロジェクト ∪ Prismind の台帳を持つプロジェクト。
  状態は `stops_view.read_loops` (= `ops.classify`) ∴ 稼働状況と同じ判定。台帳のバーは
  「ループにつながっている」カードの分だけ読む (1 件 1 往復の MCP なので同時 4 件まで)
- **Tasks** (`/dashboard/tasks`) = `list_tasks_impl` (MCP の `list_tasks` と同じ実装) を
  そのまま呼ぶ。フェーズを選んだときの「次の候補」は同じ `_find_recommended_task` を
  そのフェーズの中で使う。**表示だけで台帳に書かない**
- Tasks を開くプロジェクト: URL の `project` > 最後に開いたもの (cookie `magickit_tasks_project`、
  台帳を開けたときだけ覚える) > 進行中のタスクが一番多いもの (同数は名前順) > 名前順の先頭。
  ブロック中は未着手タブの一番上。凡例「ブロック N」→ `tab=not_started&focus=blocked` で最初の行へ
- **「台帳がある」は Prismind の `list_projects` に載っているかで判定する。** `list_tasks` は
  未登録の project にも `success` で 0 件を返す ∴ 「台帳が無い」と「0 件」を区別できない
- 読めないときは「読めませんでした」と書く。Conclair を読めなければ Projects の両セクションの
  件数は `—` (「ありません」とも「チャットルームなし」とも言わない)。失敗はキャッシュしない
  (台帳 60 秒、プロジェクト一覧 300 秒)。Prismind への 1 回は `LEDGER_TIMEOUT` (20 秒) で打ち切る
- 台帳を読む `user` は MCP と同じ `get_current_user()`。web と MCP のどちらの unit にも
  `SPIRROW_USER` は無く、同じホスト・同じ作業ツリーの git email に落ちるので一致する。
  片方にだけ `SPIRROW_USER` を足すと、Tasks が別の partition (空の台帳) を読む
- **アーカイブ = Projects の一覧から隠すだけ** (`core/project_archive.py`、table `project_archive`)。
  スレッドも台帳も消さない。「一覧に戻す」で行を消せば戻る。消す操作は作っていない。
  Prismind の `status=archived` (台帳側の状態) とは別物で、そちらは書き込みになるので使っていない
- 古い 2 ページと、その部品の HTMX 断片 (`/dashboard/_projects` `_tasks` `_task_stats`
  `_tasks/{id}`) は外した。**自前 SQLite のデータと REST API (`/tasks` 系・`/workspaces` 系・
  `/projects/{id}` 系・`/dashboard/stats`) は残してある**

## PR 一覧 (`web/prs.py`)

`/dashboard/prs` = org の open PR から **マージ待ち (次が merge クリック)** と **停滞 (`prs.stale_hours` 更新なし)** の 2 表。
行はすべて GitHub PR へのリンク。

- **マージ待ちは gate 済だけではない**。draft でもコンフリクトでもなく、次のどれかに当たるもの。
  載っている理由は行ごとに出す (release / 依頼は「gate を通った」ではない ∴ 理由を混ぜて見せない):
  - **gate 済** — 現在の head に naysayer の APPROVE があり、**base が protected
    (`GITHUB_PROTECTED_BASE_BRANCHES`、既定 `main`) か、base が分からない**もの。
    protected の集合は dispatcher の `github_dispatch.protected_base_branches()` を共有する
    (「AI が merge できない base」と「人の merge 作業として出す base」は同じ定義 ∴ 2 つ持たない)。
    base 不明は fail-closed で gate 済側 (dispatcher も base 不明の merge を拒否する ∴ 人の作業)。
    develop 宛ての APPROVE は自走範囲の merge で人の作業ではない
    (実例 2026-10-28: Spirrow-VoxelWorld#359 が人のマージ待ちに載った)
  - **release** — head が `prs.release_heads` (既定 `develop`) で、**base と同じ repo** にある PR。
    develop → main の release PR は gate が付かない (中身は develop に入る時に PR 単位で gate 済) ∴
    gate 済だけを見ていると永久に載らない (実測 2026-09-30: 2026-08-25 以降の release PR 44 本中
    35 本が gate の APPROVE 無しで merge されていた)
  - **依頼** — assignee が `prs.merge_assignees` の login。**gate の無い PR を人に渡すときは
    その人を assignee に付ける** (`gh pr edit <n> --add-assignee <login>` /
    `github(operation="issue_write", arguments={method:"update", issue_number:<n>, assignees:[...]})`)。
    これが「この PR は人の merge 待ち」を GitHub 上に残す唯一の目印
- **依頼の目印に review request を使わない**。`humans` ruleset の repo は PR 作成と同時に team の
  review request が自動で付き、`review-requested:<login>` は team 宛も拾う ∴ 全 PR が一致する
  (実測: gate が REQUEST_CHANGES を返している mindwire#359 が一致した)。
  個人宛の request だけを読む手段も無い — github-mcp の `list_pull_requests` /
  `pull_request_read(get)` は `requested_reviewers` を返さない
- **ループの merge 待ちは alert に一覧で出す**: base が分かっていて protected でない宛先で
  gate 済のまま open の PR (`Overview.loop_merge`) は、マージ待ちに入れず、表の上の alert 1 つに
  1 件ずつリンク付きで出す (承認された直後から、停滞の閾値と無関係に)。見出しの protected の集合は
  `GITHUB_PROTECTED_BASE_BRANCHES` の実際の値を出す (`main` と決め打ちしない)。件数だけの notice にはしない
  (リンクが無いと実体に辿り着けない)。行は view 用の `LoopMergeItem(row, stale)`。
  **stale の閾値を超えたものは「要調査」として出す** (ループが merge できていない)。
  停滞の表にはふつうの行として残し、バッジは付けない (同じ PR に食い違う文言を付けない)。
  `pr_table()` マクロと `PrRow` は変えない

- **board のマージ lane とは範囲が違う**: board は allowlist 6 repo (カードごとに ledger 照合が要る)、
  こちらは **org 全体を search 1 回**で取る。allowlist 外の PR (UeRestartCommand 等) を見落とさないため
- **gate 済の判定は再実装しない**: `pr_watch.collect_pr_snapshots` を search で見つかった repo に対して呼ぶ。
  ただし **`PrWatchState` は board と別**。あの関数は渡された repo 集合へ cache を prune するので、
  共有すると互いの entry を毎周期消し合う
- 除外は `prs.exclude_repos` (既定 `thirdy-sandbox`)。検索クエリの `-repo:` で外し、**ページに除外一覧を出す**
- 結果は `prs.refresh_seconds` (既定 300) キャッシュ。**失敗はキャッシュしない**。検索失敗は「0 件」ではなく「読めませんでした」と描く

## 稼働状況ページ (`web/ops.py`)

`/dashboard` = **稼働状況**。「自律ループが今回っているのか、止まっているのか、何を待っているのか」に
1 画面で答える。従来の Magickit 内部ダッシュボード (自前 SQLite の task queue / locks / events / Chatroom
summary panel) は一時 `/dashboard/system` に移動していたが、
**T-dashboard-system-page-retirement-unfiled msg-741 の Tier-C 判定 (2026-09-17) で退役**した。
`/dashboard/system` は 404、nav の `System` は消えている。同じデータが必要な診断は
`/v1/tasks` API と `state_manager` から直接引く (姉妹 carve-out
`T-task-queue-processing-loop-not-running-on-main` 参照)。

データ源はすべて Conclair (Magickit は集約と判定のみ): `GET /v1/projects` (thread 数・status 内訳・
gate 数・最終メッセージ時刻) / `GET /v1/projects/{p}/control` (`desired` と `observed`=heartbeat) /
`GET /v1/projects/{p}/events?limit=1` (直近に動いた thread と actor = 「稼働中」の根拠)。

**2 軸を潰さない。** 稼働軸 (`running` / `stalled` / `held` / `unmanaged` / `unknown`) は
ループが回っているか、ブロック軸 (`返答待ち` / `gate 待ち`) は何を待っているか。
潰すと「naysayer 待ち」と「naysayer 待ちのまま 2 時間前に死んだ」が同じバッジになる。

判定の優先順位 (`classify()`。この順序自体が仕様):

1. control の**読み取り失敗**は `unknown`。呼び出し側は読み取り失敗を `hold` として扱う契約なので、
   ここで「たぶん動いている」を捏造すると同じ間違いになる (`GET` が 404 を返さない理由と同根)
2. `desired == hold` は `held`。意図的な停止を赤くすると赤が読まれなくなる
3. `observed` の報告が一度も無いものは `unmanaged`。conductor が付いていない古い scratch project を
   `stalled` にすると、対処不能な警告で画面が埋まる
4. それ以外は `max(observed_at, last_activity_at)` からの経過が `ops_stall_minutes` (既定 30) 超で `stalled`

**`stalled` は疑いであって事実ではない。** プロセスは観測していない。長いターンの途中も同じに
見えるので、色ではなく文章でそう書いてある。Conclair 側 control widget の `stale` (15 分) とは
別の問い — あちらは 1 project の `observed_at` だけを見る。こちらは chatroom の活動も畳むので、
報告が疎でも AI が喋っていれば「止まっている」とは言わない。

HOLD / RESUME ボタンは Conclair の `PUT /control` をそのまま叩く。`actor` は `conclair.author` の
localStorage を共有する — proxy 越しで同一 origin だから。記録であって認証ではない点も同じ。

**再設計 ② (2026-12) の並べ方** — データの取り方は変えていない:

- 表に出すのは**ループにつながっているもの**だけ (`ProjectOps.status != unmanaged`)。未接続は
  下の折りたたみに名前だけ ∴ **未接続の project のループ制御はこのページに無い** (Conclair `/ui` の
  ウィジェットで操作する)
- 表の並びは「最後の動きから長い順」(`_slowest_first_key`)。`_sort_key` (重い順) はそのまま残し、
  同じ経過のときの順に効く。`MAX_ROWS` は接続側にだけ掛かる
- 件数カードの絞り込みと操作者のセレクトは `static/js/ops.js` (ページ側の状態 ∴ 20 秒の
  差し替えをまたいで保たれる)。操作者の `<select id="ops-actor" name="actor">` を切り替えが
  `hx-include` で拾う — 送る request は以前と同じ
- バッジの言い方 (動きなし / HOLD …) はテンプレート側の表示だけ。`STATUS_LABELS` (停止ページも使う) は変えていない
- 表は 390px でカードに積まず `.table-wrap` ごと横にスクロールする。枠の中の表には狭い幅用の
  `.table:not(.table-stack)` (表自身をスクロール箱にする) を当てない — 当てると 2 重スクロールになる。
  `.table-wrap` は `position: relative` を持つ (中の `visually-hidden` が枠の外へ出てページを広げるため)

backend ヘルス帯は別 fragment・別 poll (60s)。`PROBE_TIMEOUT` (10s) で頭打ちにしてある:
adapter 側の timeout は実作業向けに 240〜360s あり、それを継ぐと自分の poll 間隔より長生きする。
**Lexora の `/health` は断続的に 20〜40s ブロックする** — 原因は Lexora の
`BackendRouter.health_check()` が 6 バックエンドを直列に回し、その中の `openai_gpt4` が
API キー未設定のまま `api.openai.com` を叩いて遠端で不定期に停止するため (2026-08-11 調査、
素の curl でも再現 ∴ Magickit 起因ではない)。`確認不可` が出るのは概ねこれ。

設定: `ops.stall_minutes` (YAML) / `MAGICKIT_OPS_STALL_MINUTES` (env)。

### チャットルーム要約 (digest) — `core/digest_producer.py`

**Magickit が producer、Conclair が保管庫。** Conclair は他の Spirrow サービスを
呼ばない leaf (`chatroom_proxy.py` の「No circular dependency」) で、要約を作るには
Cognilens → Lexora を呼ぶことになる = orchestration ∴ LLM 呼び出しはこちら側で行い、
結果を `PUT /v1/.../digest` で Conclair に預ける (許された唯一の向き)。
ティアは Lexora の **`light`** — Cognilens の `config.yaml` が既に `model: "light"`
なので配線変更は無い。`light` は capabilities に `summarization` を明記し、
`no_think` なので `<think>` 除去も不要で、ローカル vLLM ∴ 課金ゼロ。

- **freshness は Conclair から導出し、ローカルにキャッシュしない。** digest は
  `source_last_msg_id` を持ち、messages は append-only ∴「msg-N まで対象」は
  永久に真。再起動を跨いで正しく、オンデマンド経路が書いた分も見える
- **失敗の backoff だけ in-memory** (失敗時は何も PUT しない ∴ Conclair は
  覚えられない) ∴ **sweeper を走らせるプロセスは 1 つだけ = `main.py` の
  FastAPI プロセス**。`mcp_server.py` は systemd の **2 unit** で動くので、
  そこに登録すると 1 枚の GPU に sweeper が 3 つ載り failure memory も 3 分裂する
- **`last_msg_id` が変われば failure count はリセット。** 新しい msg は「今なら
  通るかもしれない」新証拠であり、誰かが気にしている証拠。リセットが無いと
  一度の Lexora 障害が永久ブラックリストになる
- **フラグは 2 本** (`sweeper_enabled` 既定 off / `on_demand_enabled` 既定 on)。
  無人の GPU 使用と有人の GPU 使用は別のリスクで、既定を逆にすることで
  「まず評価できる」状態で出せる。sweeper が off であることはログに出す
  (「なぜ要約が無いのか」に答えが要る)
- **律速は Lexora light の 60s ではなく `spirrow-cognilens/config.yaml` の
  `llm.timeout: 30` / `max_retries: 3`。** 長すぎるプロンプトは **~120 秒の GPU を
  食って何も返さない** ∴ `max_input_chars` はそちらから導出する。上げるときは
  先に cognilens の `llm.timeout` を上げること
- **長すぎるスレッドは head+tail 切り出し** (message 境界のみ)。中略マーカーを
  **プロンプトに入れる**のでモデルが「中略あり」と言える。`progressive_compress` /
  `unify_summaries` を使わない理由: 前者は wire 不整合の既往、後者は 4〜6 呼び出しに
  増える上、プロンプトが「同一主題の複数文書」向け (重複除去/矛盾明示) でスレッドの
  逐次チャンクには噛み合わず lossy な連結に退化する
- **PUT 前の受入ゲート** (`accept_digest`): error envelope / 空 / 原文以上の長さ /
  暴走デコードを弾く。**`quality_score` でゲートしない** — `preserve=[]` では
  `preservation_ratio=1.0` 固定 ∴ 出力長のみの関数に退化する。ログには残す
- **`hold` の project も digest する。loop control は読まない。** `hold` は
  「ループが次のターンを取るか」の言明で「誰も読んではいけない」ではなく、人が
  HOLD を打つのは**まさに何が起きたか見に行くつもりのとき**。GPU 論も逆向き
  (held ならループが GPU を使っていない)。「全部止めたい」は `sweeper_enabled` が
  担う。さらに loop control の契約は「読み取り失敗 = hold」∴ それを要約器に
  組み込むと Conclair のしゃっくりで全 digest が静かに止まる
- **`tier` / `model` は「要求値」であって観測ではない。** Cognilens の
  `tools/summarize.py` は `metadata["model"]` を返さないため。`payload.get("model")`
  を読んでいるので、Cognilens が返すようになった日に自動的に本物になる
- **オンデマンド POST は proxy より前に claim する** (`chatroom_writes` と同じ前例)。
  ∴ ボタンは **:8443 経由でしか効かない** — proxy が `X-Spirrow-Via: magickit` を
  注入するので Conclair は効く経路でだけボタンを描ける。偽装可能だが問題ない:
  **何を描くかを決めるだけで、何を許すかは決めない** (`actor` と同じ立場)
- **稼働状況ページの要約は「最後に動いたスレッド」のもの**を「直近の動き」セルの
  サブラインに出す。`awaiting_reply` のものを選ばないのは、それが既にブロック軸の
  バッジで、第 2 の場所に出すと 2 軸を潰すから。**他スレッドの digest で代替しない**
  (thread A と書いてあるセルに thread B の要約が出るのが最悪)。古さは Conclair が
  返した `stale` だけを根拠にする

設定は `config/magickit_config.yaml` の `digest:` ブロック (各値に理由をコメント済)。

### 静的資産は自オリジンから配る (CDN 禁止)

**テンプレートの `src=` / `href=` にオリジン付き URL を書かない。** HTMX も含めて
`static/` に vendoring する (`js/htmx.min.js` = 1.9.10)。
`tests/unit/test_templates_no_external_assets.py` が全テンプレートを走査して拒否する。

理由は「オフラインでも動く」ではなく**壊れ方が見えない**こと。この画面を読む開発 PC は
egress allowlist 付きの proxy 越しにいて、公開 CDN (unpkg / jsdelivr) は 403 で塞がれる。
HTML 自体はこのホストが返すので**ページは 200 で描画される** ∴ 症状は「資産が読めない」ではなく
「全パネルが永久に `確認中...`」— `hx-get` を撃つ HTMX がそもそも居ないため。
`/dashboard/_ops` は 37KB を返し続けており、誰も取りに来ていないだけだった (2026-08-15)。
サーバ側のログもステータスも終始正常に見えるので、遠端からの切り分けが高くつく。

**この mount は chatroom UI の分も配る。** `chatroom_proxy` が転送するのは
`conclair.css` / `conclair.js` の 2 本だけで、それ以外の `/static/*` は Conclair に届かず
**ここにヒットする** ∴ :8443 経由で `/ui/` を読むブラウザに `htmx.min.js` を渡すのは Magickit。
Conclair 側にも同一版・同一 sha256 のコピーがある (直接配信の経路と、単体で検査可能にするため)。

## GitHub 連携 (`github_dispatch.py`)

ローカルの github-mcp コンテナ (`127.0.0.1:8116`) を **2 ツールに集約**して中継する。
PAT がいずれも未設定なら無効 (no-auth tailnet インスタンス・テストは無影響)。

- `github(operation=..., arguments=...)` — 説明文に全35操作のカタログ内蔵
- `github_operations(name_filter=...)` — 各操作の正確な JSON 入力スキーマを返す
- エラーは共通包絡 `{"error": "_UpstreamError: ...", "hint": "..."}`

**identity ルーティング**: review submit 系 (`pull_request_review_write` /
`add_comment_to_pending_review`) は reviewer PAT (`GITHUB_MCP_PAT_REVIEWER`, spirrowgames-ops,
Contents read-only)、それ以外 (commit / push / PR 作成 / merge / 読み取り) は implementer PAT
(`GITHUB_MCP_PAT_IMPLEMENTER`, takahito-spirrowgames, Contents RW)。未設定なら legacy
`GITHUB_MCP_PAT` にフォールバック。これで「PR を立てたアカウントが自分の PR に formal review を
送って 422」(PR #67) を回避する。なお両 PAT は同一プロセスの environ に載るため
**operation 単位の分離**であり、プロセス/ファイル分離ではない。

**merge ガード (「merge to main = 人間GO」)**: この GitHub プランは branch protection 不可、かつ
コネクタの per-tool 権限は 35 ツールを畳んだ `github` 1 つ単位でしか効かず `operation` 単位で
deny できない。そこでディスパッチャ自身が `merge_pull_request` を転送する前に
`pull_request_read(get)` で `base.ref` を引き、保護ブランチ (既定 `main`、
`GITHUB_PROTECTED_BASE_BRANCHES` で可変) 宛なら**転送せず policy block**。develop 等は通る。
base を判定できない (引数欠落 / lookup 失敗) ときは **fail-closed**。人間は本ディスパッチャを
介さず手動で main にマージする。

**設計背景**: 操作・引数の選択は **Claude 自身が行う** (弱いモデルへのルーティング委譲なし) —
GitHub API は事前知識が強く信頼性が高い。上流通信は**ステートレスな per-call httpx JSON-RPC**
(`initialize → notifications/initialized → method`)。FastMCP の StreamableHttp クライアント
(ステートフルな SSE GET ストリームで github-mcp が 405 → 無限 reconnect → 長時間稼働で 400) を
回避した経緯がある。補足: Claude Code (CLI) は `tools/list_changed` を自動反映するので、
CLI 利用に限れば動的 gate 方式も成立する (本構成はコネクタ = モバイル前提)。

### PR 起票後の naysayer gate 自発火

*(T-merged-to-main-without-gate-artifact msg-292 / msg-751 / msg-752 で確定。
根拠: ADR-2026-06-03-16 (naysayer CI-gate) — thread 内引用で D-1 APPROVE⇒CI 緑 /
D-2 failure→RC 短絡・pending→COMMENT / D-5 naysayer は one-shot / N-2 再 fire は
orchestration。ADR 本文は本 repo に無く mindwire 側 ∴ 一次照合は thread quote まで。)*

AI が PR を起票したら、head sha に対する CI が完了するのを待ってから独立 naysayer gate を
発火させる。**artifact (`spirrowgames-ops` の APPROVED review、head sha 紐づき) が GitHub 上に
成立するまで `NEXT: human` を出さない。**

- **check row が現れるまで待つ (pre-queue race)**: PR 作成直後は GitHub Actions が
  check suite を parse するまで数秒〜十数秒あり、この間 `gh pr checks` は **empty
  (0 行) を返す**。これを「completed」と誤判定して gate を撃つと、gate 側の CI 参照が
  pending/unknown を見て D-2 の `COMMENT` を返す (下記の COMMENT 分岐で拾うが、pre-queue で
  無駄撃ちしないのが先)。**empty は completed ではない** — 少なくとも 1 件の check row が
  現れてから状態評価を始める
- CI が **pending** の間は待つ (`gh pr checks` などの決定論的手段で確認)。gate はまだ撃たない
- **polling は sleep 付き until-loop で書く**。canonical パターン (二段構え、pre-queue と
  非終端状態を両方カバー):

  ```bash
  # 1. check row が現れるまで待つ (pre-queue race, 最大 120s で bail out)
  #    stdout・stderr・exit code の 3 つを別々に見て
  #    (a) checks 出現 / (b) 「no checks reported」で benign wait / (c) hard failure で即 escape
  #    を区別する。stderr を捨てると (b) と (c) が判別不能になる (pr-gate-relay msg-770)。
  tries=0
  while true; do
    err_file=$(mktemp)
    out=$(gh pr checks <n> 2>"$err_file"); rc=$?
    err=$(cat "$err_file"); rm -f "$err_file"

    # (a) checks 出現 → 次ステップ (--watch) へ
    if [ -n "$out" ]; then break; fi

    # (b) benign「no checks reported」→ pre-queue か checkless PR、bail-out まで待つ
    if [ $rc -eq 1 ] && echo "$err" | grep -q "no checks reported"; then
      tries=$((tries+1))
      if [ $tries -ge 24 ]; then
        echo "no CI checks for #<n> after 120s — path filter で skip か未設定" >&2
        echo "→ 「撃てなかった」escape に倒し、スレッドに差し戻す" >&2
        exit 1
      fi
      sleep 5
      continue
    fi

    # (c) hard failure (auth 失効 / network / rate limit / 予期しない stderr) → 即 escape
    #     ここで benign と混同すると「path filter で skip」の嘘診断を吐く (msg-770)
    echo "gh pr checks が hard failure: rc=$rc stderr=$err" >&2
    echo "→ 「撃てなかった」escape に倒し、スレッドに差し戻す" >&2
    exit 2
  done
  # 2. 完了 (pass/fail 確定) まで watch
  gh pr checks <n> --watch --interval 10 || true
  ```

  「stderr 捨て + stdout 空チェックだけ」だと、path filter skip (benign) と auth 失効 /
  network 障害 (hard failure) が **区別できず**、後者を 120s 待たされた挙句「path filter
  で skip か未設定」と嘘の診断で escape することになる (pr-gate-relay msg-770 correctness
  objection の実バグ)。`gh pr checks` は「no checks reported」のみ exit code 1 + 特定
  stderr で返し、それ以外の error は別の stderr 文字列を出す ∴ **stderr を捨てずに
  pattern match して分岐する**。120s の bail-out はあくまで「本当に checks が無い PR」
  (path filter / 未設定) のためであって、hard failure を隠すためではない。

  `--watch` は `gh` に built-in で、非終端状態 (`pending` / `in_progress` / `queued` / ...)
  を internally 正規化してから完了で exit する。`|| true` は failure 時の exit code 1 を
  吸収 — 本規則では失敗でも gate を撃つので loop 抜けを止めない。

  **自作 grep で「pending の不在」を判定しない**。`gh pr checks` の text 出力は check の
  種類によって非終端状態が `pending` 以外 (`in_progress` / `queued` 等) で現れる場合があり、
  `grep -q pending` や `grep -c pending` は non-terminal を「terminal」と誤読して loop を
  早抜けさせる。実測されたバグ 2 件:

  - `until [ "$(gh pr checks <n> | grep -c pending)" -eq 0 ]; do ...` — pre-queue で
    empty を返すと `[ 0 -eq 0 ]` が真、初回で抜ける (pr-gate-relay msg-758)
  - `until out=$(gh pr checks <n>); [ -n "$out" ] && ! grep -q pending <<<"$out"; do ...` —
    `in_progress` の check が並んでいるとき `grep -q pending` は miss、`! ...` が真、
    非空 `$out` と AND で真、CI 走行中に loop を抜ける (pr-gate-relay msg-761)

  ∴ **状態判定は `--watch` に任せる。**独自の bucket 判定が必要なら `gh pr checks <n>
  --json bucket -q '[.[].bucket] | unique'` を使い、bucket の enum (`pass` / `fail` /
  `pending` / `skipping` / `cancel`) に対して集合演算する — text 出力の単純 grep は書かない。

  tight-loop で連打すると agent iteration / context を食い尽くして session が crash する
  (Claude Code の run rule: 「Long leading sleep commands are blocked. To poll until a
  condition is met, use Monitor with an until-loop」)。長時間 CI では `run_in_background`
  を使って turn を跨ぐことも許される
- CI が完了したら **SUCCESS でも FAILURE でも** gate を撃つ — FAILURE 時に AI 側で
  fix loop に戻す事前判定はしない。ADR-2026-06-03-16 の gate 側 L1 短絡 (failure 時に
  Lexora を呼ばずに `REQUEST_CHANGES` を返す) と同じ責務を AI 側に実装すると二重管理になる
- **gate の返り値は 3 種** (ADR-2026-06-03-16 D-2 の分岐表: `SUCCESS→内容 review` /
  `FAILURE→REQUEST_CHANGES 短絡` / `PENDING→COMMENT 保留` / `UNKNOWN→fail-closed`):
  - `APPROVE` → artifact 成立 ∴ `NEXT: human`
  - `REQUEST_CHANGES` → fix loop に戻る (判別子不要 — L1 短絡でも内容起因でも AI が返すべき
    action は「直せ」で同じ)
  - `COMMENT` → gate が pending / unknown を見た (local `gh` は既に terminal を見ているのに
    remote gate 側が webhook 伝播遅延で古い state を掴んだ propagation race)。**上の CI 待機
    ロジックに戻ってはならない** — local CLI は既に terminal ∴ `until` も `--watch` も即 exit で
    実質 0 秒 delay になり、rapid infinite retry に化ける (pr-gate-relay msg-764 correctness
    objection の実バグ)。代わりに **短 sleep の反復で 60s 待って 1 度だけ再発火**する:

    ```bash
    for i in 1 2 3 4 5 6 7 8 9 10 11 12; do sleep 5; done  # 12 × 5s = 60s
    # remote gate の webhook 伝播バッファ (local CLI は既に terminal)
    # 再発火 (pr-review 経路への 2 度目のハンドオフ)
    ```

    **`sleep 60` を直書きしない** — Claude Code の run rule (上の polling 節で引用済) が
    「Long leading sleep commands are blocked」を明記しており、bare `sleep 60` は runtime に
    弾かれて retry pathway 全体が壊れる (pr-gate-relay msg-767 correctness objection の実バグ)。
    短 sleep の反復に倒すことで、合計 60s の buffer を確保しつつ blocker を回避する。

    2 度目も COMMENT が返ったら fix loop ではなく **「撃てなかった」escape** に倒し、
    「gate が COMMENT を 2 度返した (remote propagation race 継続) — 自動再試行を諦めて渡す」
    と書いてスレッドに差し戻す。無限再試行は turn 予算を焼き切るだけで、状態を進めない。

    **「pending 由来 RC」という phantom branch を作らない** — ADR D-2 は pending を明確に
    `COMMENT` で返し `REQUEST_CHANGES` に潰さない (T-merged-to-main-without-gate-artifact
    msg-751 §1 の ADR 読了報告)
- head が動いたら CI も artifact もやり直し (新しい head sha に対する CI 完了を再度待って
  gate を撃ち直す)。前 head の APPROVED は無効
- CI 取得や gate 発火が構造的に不能な場合 (token 権限欠如・network・gate エラー等) は
  「撃てなかった」と書いて渡す。「たぶん通る」で渡さない
- **handoff message に artifact の sha を書いても、それは人の確認材料にならない** —
  人は GitHub PR で `spirrowgames-ops` の APPROVED を一次情報として視認する。本規則の目的は
  artifact を **産む** ことであって **報告する** ことではない。chatroom に「gate 通した」旨の
  欄・鏡・サマリーを作らない — 自然言語で書かれた「通した」は LLM の幻覚と区別不能で、
  最も信用ならないものの信用度を継承する (T-merged-to-main-without-gate-artifact msg-287 / msg-288 §1)

**位置付け**: `main` merge の Tier-C 固定は動かさない。本規則が塞ぐのは「AI が撃ち忘れたまま
`NEXT: human` を出し、人が gate 未通過に気付かず merge する」経路であって、branch protection の
代替ではない。branch protection はこの GitHub プランで不可 ∴ 最終強制点は「merge 前に人が
GitHub PR 上で `spirrowgames-ops` の APPROVED を視認する」ままである
(T-merged-to-main-without-gate-artifact msg-288 §2)。

**残る穴 (解決済みではない)**: AI が撃たなかった場合 (幻覚 / 落ち / gate 自体のエラー) を
拾う機構は本規則にない。人の視認統制も measured で不完全 (`spirrow-magickit` の直近 3 merge の
うち 2 本が `spirrowgames-ops` の APPROVED 無しで `main` に載っていた、2026-09-06 実測、
T-merged-to-main-without-gate-artifact §1)。着手条件は ①同型の未 gate merge がもう 1 本出たとき、
②CI check として GitHub 上に出す候補が具体化したとき (branch protection が使えない本 repo で
`required` にできないため advisory 止まり)。

## 設定

`config/magickit_config.yaml`。環境変数で上書き可能 (`MAGICKIT_` prefix)。

```bash
MAGICKIT_LEXORA_URL=http://localhost:8110
MAGICKIT_COGNILENS_URL=http://localhost:8111
MAGICKIT_PRISMIND_URL=http://localhost:8112
MAGICKIT_PORT=8113            # FastAPI HTTP API
MAGICKIT_MCP_PORT=8114        # MCP server (Streamable HTTP)
MAGICKIT_TRANSPORT_MODE=http  # http (default) | sse (legacy)
MAGICKIT_AUTH_DISABLED=0      # 1 to bypass Google OAuth on the MCP endpoint
MAGICKIT_OPS_STALL_MINUTES=30 # 稼働状況ページの「停止疑い」しきい値
MAGICKIT_BOARD_DONE_DAYS=7   # やることの「完了」タブがさかのぼる日数

MAGICKIT_DIGEST_ON_DEMAND_ENABLED=1    # 「要約生成」ボタン (既定 on)
MAGICKIT_DIGEST_SWEEPER_ENABLED=0      # 無人の定期生成 (既定 off)
MAGICKIT_DIGEST_SWEEP_INTERVAL_MINUTES=15
MAGICKIT_DIGEST_MAX_THREADS_PER_CYCLE=5
MAGICKIT_DIGEST_MIN_MSG_COUNT=4        # これ未満は要約しない
MAGICKIT_DIGEST_MIN_REDIGEST_MINUTES=60
MAGICKIT_DIGEST_MAX_INPUT_CHARS=24000  # cognilens の llm.timeout から導出した値

GITHUB_MCP_PAT_IMPLEMENTER=github_pat_...  # Contents/PR/Issues RW
GITHUB_MCP_PAT_REVIEWER=github_pat_...     # PR/Issues RW, Contents read-only
GITHUB_MCP_PAT=github_pat_...              # legacy 単一 PAT。上記 2 つの fallback 兼
                                           # github ツールの有効化ゲート
GITHUB_MCP_URL=http://127.0.0.1:8116/mcp   # 既定値 (通常変更不要)
GITHUB_PROTECTED_BASE_BRANCHES=main        # この base への merge を拒否。カンマ区切り可
```

**秘密は設定ファイルに置かない。** `/etc/spirrow-magickit/github.env` に格納し、
公開インスタンスのみ systemd EnvironmentFile で注入する (no-auth の `-local` には注入しない)。

## 起動方法

本番運用は **systemd 経由のみ** (SSH セッションでの uvicorn 直起動は禁止 — 過去の OOM 事案あり)。
**`services/spirrow/*` は systemd が作業ツリーを直接サーブする ∴ テンプレ/CSS は即反映、
Python は再起動まで反映されない。**

```bash
sudo systemctl restart spirrow-magickit.service            # main.py @ 127.0.0.1:8113
                                                           #   (tailnet へは tailscale serve :8443 が proxy)
sudo systemctl restart spirrow-magickit-mcp.service        # mcp_server.py @ 127.0.0.1:8114
                                                           #   (Cloudflare Tunnel → claude.ai, auth ON)
sudo systemctl restart spirrow-magickit-mcp-local.service  # mcp_server.py @ {{IP_SERVICES}}:8117
                                                           #   (tailnet 内の Claude Code CLI, auth OFF)
sudo systemctl restart github-mcp.service                  # docker start github-mcp
```

github-mcp コンテナの実体:

```bash
docker run -d --name github-mcp --restart unless-stopped -p 127.0.0.1:8116:8082 \
  ghcr.io/github/github-mcp-server:v1.0.3 http --toolsets=repos,issues,pull_requests
```

PAT はコンテナに焼かず、ディスパッチャがリクエストごとに `Authorization: Bearer` で注入する。
開発時の一時起動は `systemd-run --user --property=MemoryMax=2G ...` の transient unit にする
(global CLAUDE.md ルール準拠)。

## スコープ

Phase 1 (完了): タスクキュー / 依存関係管理 / Adapter (Lexora, Cognilens, Prismind) /
基本ルーティング / ヘルスチェック。

Phase 2 以降として掲げていたもの: マルチプロジェクト対応、チームコラボレーション
(ワークスペース・ロック)、WebUI ダッシュボード (→ `/dashboard` で実現済)、Slack/Discord 連携。

## 参照ドキュメント

- [`docs/mcp-tools.md`](docs/mcp-tools.md) — MCP ツールの引数・使用例・レスポンス形
- [`docs/deploy-runner.md`](docs/deploy-runner.md) — deploy 実行の設計・権限の実測値・運用手順
- [`docs/host-tasks.md`](docs/host-tasks.md) — ホストの調査 (手順 1) の設計・上限・ホストでの実測
- [`docs/deploy-hardening.md`](docs/deploy-hardening.md) — deploy エージェントの専用ユーザ分離。**当面やらないと決定済み(2026-08-16)**、受容した内容・受容していない例外(Claude OAuth トークンだけはどのサービスも持たない)・再判断条件を §2.5 に明記
- `docs/DESIGN.md` — 詳細設計
- `docs/PROJECT_WORKFLOW_GUIDE.md` — プロジェクト運用ガイド
