# 六ヶ条（Tier-C rules）の配布口

設計の正本は chatroom `spirrow-magickit` / `T-tierc-rules-served-by-magickit`
（裁定 msg-2472 D-1〜D-4、設計 rev.2 msg-2476、Einstein の go msg-2477）。
対になるスレッドは `spirrow-mindwire` / `T-tierc-rules-source-in-spirrow-docs`（正本の移設と mindwire 側の読み込み・予備経路）。

> **実インフラ値**（ホスト名 / パス）は [[platform:infra-registry]] が正本。この文書には書かない。

## 1. クライアントへの指針（D-4）

- 条文は**要約も複製もしない**。毎回この口（MCP `get_tierc_rules` / HTTP `GET /api/tierc-rules`）か、判断カードに付いた `rules` から読む。
- 版は `commit_sha` と `sha256` の**組**で書く。
- 条文の変更は spirrow-docs への PR だけで行い、Takahito の merge が承認の扉になる（D-2）。Magickit は条文を保持も編集も解釈もしない。

同じ文が MCP ツールの docstring にも入っている（`magickit.mcp.tools.tierc_rules.CLIENT_GUIDANCE`）。

## 2. 口

| 口 | 形 |
|---|---|
| MCP | `get_tierc_rules(commit: str = "")`。両方の MCP インスタンスに登録（読み取りだけ）。mindwire の readonly proxy には**載せない**（proxy の redaction が `content` を書き換えると `sha256` と合わなくなる。msg-2476 Obj-1-9） |
| HTTP | `GET /api/tierc-rules[?commit=<40桁>]`。既存の web アプリの中だけ。`get_current_user` 必須、`PUBLIC_PATHS` に入れない。新しい port・bind・公開経路は作らない |

応答（両方同じ）:

```
{commit_sha, sha256, path, content, ref, ref_sha, fetch_head_mtime}
```

- `commit_sha`：本文を読んだコミット。`commit=` 指定なしなら `ref_sha` と同じ。
- `sha256`：blob のバイト列の sha256（hex 64 桁）。`content` は strict な UTF-8 で decode したもので、`content.encode("utf-8")` の sha256 が必ずこれに一致する。
- `ref_sha`：この呼び出しで ref が指していたコミット（1 回だけ解決する）。
- `fetch_head_mtime`：checkout の `FETCH_HEAD` の更新時刻。**最後に fetch した時刻の目安**で、対象 ref が更新された時刻ではない。同期方式によっては null になるか、更新されない。照合には使わない。
- `commit=`：40 桁の小文字 16 進数だけ。ref の履歴にあるコミットだけを返す（merge されていない中身を条文として出さない）。

失敗（古い版は返さない。理由はコードだけで、パスや ref の設定値は入らない）:

| HTTP | MCP `error_type` | `error` |
|---|---|---|
| 503 | `TierCRulesUnavailable` | `not_configured` / `git_missing` / `git_timeout` / `git_failed` / `path_missing` / `not_utf8` / `partial_clone` |
| 400 | `TierCRulesCommitRejected` | `malformed_commit` |
| 404 | `TierCRulesCommitRejected` | `commit_not_on_ref` |

## 3. 読み方

`core/tierc_rules_source.py`。Prismind が同期している spirrow-docs の checkout を、git の読み取り専用コマンドでだけ読む。

1. `base = git rev-parse --verify <ref>^{commit}`（1 回だけ）
2. `commit` 指定があれば形を確かめ、`git merge-base --is-ancestor <commit> <base>`（固定した `base` に対して）
3. `git cat-file blob <読むsha>:<path>`

- シェルは通さない。タイムアウトは 1 コマンド 5 s。子の環境はサービスの環境を継がない（`PATH`・`HOME`・locale と `GIT_TERMINAL_PROMPT=0`・`GIT_OPTIONAL_LOCKS=0` だけ）。
- fetch・checkout・書き込みはしない。同期は Prismind の仕事。キャッシュも持たない。
- `refs/replace/*` は無視する（`--no-replace-objects` と `GIT_NO_REPLACE_OBJECTS=1`）。置き換えオブジェクトで、承認済みのコミットに別の本文や別の祖先関係が付くのを防ぐ（PR #174 gate 指摘 1）。
- partial clone（`extensions.partialClone`、または `remote.<name>.promisor=true`）は `partial_clone` で拒否する。足りないオブジェクトを読むと git が promisor から取得して書き込むため（PR #174 gate 指摘 2）。git 2.44 以上なら `GIT_NO_LAZY_FETCH=1` も効くが、版に頼らず構造で拒否する。

設定:

| env | 既定 | 意味 |
|---|---|---|
| `MAGICKIT_TIERC_DOCS_DIR` | （なし） | checkout の場所。空なら `not_configured` |
| `MAGICKIT_TIERC_DOCS_REF` | `origin/main` | 読む ref |
| `MAGICKIT_TIERC_DOCS_PATH` | `docs/platform/tierc_rules.toml` | repo 内のパス（相対・`..` なし） |

- 既定のパスは mindwire 側の既定と同じ（対のスレッド msg-12397 (b)）。config と `core/tierc_rules_source.py` の既定が両方この値であることを `tests/unit/test_tierc_rules_source.py::test_default_path_is_the_canonical_place` で固定している。
- **移行の注意**：`MAGICKIT_TIERC_DOCS_PATH` を設定している環境では、その値が既定より優先される。値が `docs/platform/tierc_rules.toml` でなければ、設定を消すか、この値に直す。

## 3.5 判断材料との版の照合（msg-2476 §3）

- 判断材料の PUT は任意項目 `rules_commit`（40 桁の小文字 16 進数）を受ける。形が違う・`rules_hash` が無いときは 400 で、材料も書かない。
- `rules_commit` があれば、PUT のたびに §3 の手順（`commit=rules_commit`）でそのコミットの blob を読み、sha256 を `rules_hash`（`<hex64>` / `sha256:<hex64>`）と突き合わせて `rules_verified` に書く。

| `rules_verified` | 意味 | 見出しの版表記 |
|---|---|---|
| `match` | 一致 | `commit <7桁> · sha256 <8桁>` |
| `unverifiable` | 読めなかった（未設定・git 失敗・checkout の ref にまだ無いコミット） | `commit <7桁>（未照合）· sha256 <8桁>` |
| `mismatch` | 一致しない（`rules_hash` が sha256 の形でない場合も）。ERROR ログ | commit は出さず警告 1 行と `sha256 <8桁>` |
| NULL | `rules_commit` の無い PUT（前の値は持ち越さない） | 何も足さない（今までどおり） |

- 照合は保存を止めない（fail-open、mindwire D-34 に合わせる）。
- 条文一覧は今までどおり材料の `rules_hash` だけで引く（`tierc_rule_catalogs` のキーは変えない）。版表記は catalog の一覧を出しているときだけ添える。現行 main との比較注記は出さない（Obj-1-4 cut）。
- ラベルの行（`escalation_labels`）は判定時の材料の `rules_commit` も snapshot として持つ（`material_head` 由来の snapshot では NULL）。

## 4. 到達性と権限（msg-2476 Obj-1-1）

- 対象にするのは、MCP unit の**今の**権限（`User=` のサービスユーザー、`ProtectSystem=strict`、`ProtectHome=read-only`）で読める配置だけ。
- 確かめ方：services ホストで `tests/host/test_tierc_rules_in_service_sandbox.py` を、実際に設定する `MAGICKIT_TIERC_DOCS_DIR` / `_REF` で走らせる（`MAGICKIT_HOST_TESTS=1`）。
- 読めなかった場合（dubious ownership を含む）は、sandbox に穴を開ける・マウントを足す・`safe.directory`・グループ変更を**ここではしない**。security の判断として別に出す。

## 5. 同期と鮮度

- checkout を同期するのは Prismind のプロセスではなく、services ホストの `spirrow-docs-sync.timer` → `spirrow-docs-sync.service`（oneshot）で、`git pull --ff-only` を打つ（Fermi の確認 msg-2652、2026-12-14）。
- timer の設定は `OnBootSec=3min`、`OnUnitActiveSec=5min`、`AccuracySec=30s`。つまり**同期を試すのはおよそ 5 分おき**。`AccuracySec=30s` は systemd が起動をまとめる精度の幅の設定で、実際の起動がその幅に収まる保証ではない（負荷や遅延でさらに遅れうる）。
- spirrow-docs の main に入った変更がこの口に出るのは、**読む ref（既定 `origin/main`）が進んだ後**。ref が進むかどうかは同期サービスの成否と一致しない：`git pull --ff-only` は fetch で `origin/main` を進めた後、ローカルブランチが分岐していると統合で失敗しうるので、同期が失敗扱いでも新しい条文が出ることがある。逆に fetch が読む ref を更新できなければ（通信障害など）、次にその ref が更新されるまで持ち越され（fetch の終了状態とも一致しない）、git の実行時間も別にかかる。**反映までの時間に上限の保証はない**（msg-2789 Obj-4-1）。
- 版の鮮度の目安は応答の `fetch_head_mtime`（最後に fetch した時刻の目安。同期した時刻・ref が更新された時刻そのものではない。§2）。
- checkout の場所は `MAGICKIT_TIERC_DOCS_DIR` で設定する。実際の値は [[platform:infra-registry]] を正本とし、ここには書かない。
