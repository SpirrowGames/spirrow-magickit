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
| 503 | `TierCRulesUnavailable` | `not_configured` / `git_missing` / `git_timeout` / `git_failed` / `path_missing` / `not_utf8` |
| 400 | `TierCRulesCommitRejected` | `malformed_commit` |
| 404 | `TierCRulesCommitRejected` | `commit_not_on_ref` |

## 3. 読み方

`core/tierc_rules_source.py`。Prismind が同期している spirrow-docs の checkout を、git の読み取り専用コマンドでだけ読む。

1. `base = git rev-parse --verify <ref>^{commit}`（1 回だけ）
2. `commit` 指定があれば形を確かめ、`git merge-base --is-ancestor <commit> <base>`（固定した `base` に対して）
3. `git cat-file blob <読むsha>:<path>`

- シェルは通さない。タイムアウトは 1 コマンド 5 s。子の環境はサービスの環境を継がない（`PATH`・`HOME`・locale と `GIT_TERMINAL_PROMPT=0`・`GIT_OPTIONAL_LOCKS=0` だけ）。
- fetch・checkout・書き込みはしない。同期は Prismind の仕事。キャッシュも持たない。

設定:

| env | 既定 | 意味 |
|---|---|---|
| `MAGICKIT_TIERC_DOCS_DIR` | （なし） | checkout の場所。空なら `not_configured` |
| `MAGICKIT_TIERC_DOCS_REF` | `origin/main` | 読む ref |
| `MAGICKIT_TIERC_DOCS_PATH` | `spirrow-mindwire/spec/tierc_rules.toml` | repo 内のパス（相対・`..` なし） |

## 4. 到達性と権限（msg-2476 Obj-1-1）

- 対象にするのは、MCP unit の**今の**権限（`User=` のサービスユーザー、`ProtectSystem=strict`、`ProtectHome=read-only`）で読める配置だけ。
- 確かめ方：services ホストで `tests/host/test_tierc_rules_in_service_sandbox.py` を、実際に設定する `MAGICKIT_TIERC_DOCS_DIR` / `_REF` で走らせる（`MAGICKIT_HOST_TESTS=1`）。
- 読めなかった場合（dubious ownership を含む）は、sandbox に穴を開ける・マウントを足す・`safe.directory`・グループ変更を**ここではしない**。security の判断として別に出す。

## 5. 未記録

- Prismind の spirrow-docs 同期間隔（mindwire rev.2 Obj-1-6 の反映時間の記述に要る）は、この repo からは読めない。services ホストで Prismind の設定を確かめて追記する。
