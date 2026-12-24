# Runbook: Magickit / Prismind / Conclair principal を専用アカウントで動かす

出典スレッド：`spirrow-magickit/T-magickit-runs-as-dedicated-service-user`。
採用した設計は r1（msg-3144）から r9（msg-3292）までです。各版は、後の版が変えていない部分だけ有効です。
Einstein は msg-3293 で実装に進むことを支持しました（指摘 0 件）。
受け入れ条件は msg-3265 の「Acceptance replaced」です（出典は spirrow-prismind msg-863）。資格情報の扱いは msg-3269 の裁定に従います。

各段階は ADR-2026-10-22-24 に従い、Takahito さんの指示で行います。ホスト上の作業はすべて人が行います。

`{{USER_SERVICES}}` などの表記は、実際の値の代わりに置いた placeholder です（[[platform:infra-registry]]）。§10 の逐語部分も、この置き換えだけを加えています。

## 0. この runbook が使うファイル

| ファイル | 役割 | 設計 |
|---|---|---|
| `ops/service_user/inventory.py` | P1 の inventory（読み取りだけ） | r2 §A/§C/§D, r5 §D''' |
| `ops/service_user/install_slot.py` | slot の設置（`install`）、drop-in の切り替え（`switch`）、確認（`verify`） | r5 §E''', r6 §E4, r7 §E5/§F5, r8 §E6 |
| `ops/service_user/gen_manifest.py`・`manifest.json`・`target.json` | 対象ホスト向けの wheel 一覧 | r8 §E6, r9 §E7 |
| `ops/service_user/units/sysusers-spirrow-service-users.conf` | 3 つの account と 2 つの group | r1 §1 |
| `ops/service_user/units/tmpfiles-spirrow-prismind-principal.conf` | `/run/spirrow-prismind`（2750） | msg-3265 受入 2 |
| `ops/service_user/units/spirrow-prismind.service.d/10-service-user.conf` | Prismind の `User=`／`Group=` | msg-3265 受入 2 |
| `src/magickit/subprocess_allowlist.py` | Magickit が子プロセスを起動する箇所の一覧 | r3 Obj-2-11 |

**`target.json` の値はまだ確かめていません。** 置いてある値は CPython 3.12.3、cp312、x86_64、glibc 2.39 です。これは実装時の仮定で、ホストでは確かめていません。
P1 で base python の版と glibc を記録し、違っていれば `target.json` を直す PR を先に出します。installer は、一致しない限り止まります。

**glibc は「以上」ではなく「完全一致」です（PR #207 の指摘 18）。** `install_slot.py` は、`target.json` の各項目（実装、python の版、ABI、machine、platform、glibc）が、実行している python の値と同じでなければ止まります。glibc が新しいホストでも止まります。`manifest.json` の wheel は `target.json` の glibc を前提に選んでいるので、違うホストでは、選び直していない wheel が入ることになるからです。違っていたら installer を直すのではなく、`target.json` を直して `manifest.json` を作り直す PR を出します。

## 1. アカウントと group（r1 §1）

- `spirrow-magickit`、`spirrow-prismind`、`spirrow-conclair-principal` の 3 つを作ります。いずれも system account で、nologin、パスワードなし、home なしです。primary group は同名の個別 group です。
- `prismind-principal` と `conclair-principal` のメンバーは `spirrow-magickit` だけです。この 2 つの gid を primary group にする user は置きません。
- **Magickit 以外をどちらかの group に入れることは Tier-C `security` です。**

## 2. root が実行するもの（r6 §E4 1、Obj-6-6）

r6 §E4 1 の「root が実行するのは installer と base python（`-I -S`）だけ」という限定が対象にしているのは、**Python の実行環境と依存パッケージの扱い**です。root はこの限定とは別に、次の管理コマンドも実行します。

- `git`（bare mirror からの archive、ls-tree、merge-base）
- `systemd-sysusers`
- `systemd-tmpfiles --create`
- `systemctl daemon-reload` と service の再起動

root は slot の python を起動しません。依存パッケージ由来の `.pth` は、Magickit が起動したとき、専用 uid の権限で初めて処理されます（Einstein の DECIDED [security-tighten]、msg-3287）。

## 3. installer の設置（r2 §E、r4 §E'' 1）

- レビュー済みの merge commit から `install_slot.py` を取り出し、`/usr/local/sbin/magickit-install-slot`（`root:root` 0755）に置きます。PR に載った sha256 と一致することを確かめます。
- `{{USER_SERVICES}}` の checkout から sudo で直接実行することはしません。
- 実行は必ず root 所有の base python から行います：`/usr/bin/python3.12 -I -S /usr/local/sbin/magickit-install-slot ...`。`-I -S` が付いていなければ installer は止まります。
- cwd は slots ディレクトリの外にします。

## 4. P1：inventory（r1 §3、r2 §A/§C/§D、r5 §D'''）

**inventory の設置（§3 と同じ条件、PR #221 の round 1 指摘 1）。** `{{USER_SERVICES}}` の checkout にある `inventory.py` と `inventory.json` を、sudo でそのまま実行したり読ませたりはしません。`{{USER_SERVICES}}` の権限で動くプロセスがその checkout を書き換えられるなら、sudo の直前に `inventory.py` を差し替えて root で任意の Python を動かせるからです。`-I -S` は、実行する script が本物かどうかを確かめません。実行した後に commit を記録しても、実際に動いた中身の証拠にはなりません。

1. Takahito さんが、inventory を取り出す merge commit の sha（`develop` に入っている、レビュー済みのもの）を指定します。
2. root が、§6 と同じ bare mirror から取り出します。checkout の作業ツリーは使いません。bare mirror そのものも、root 以外が書き込めないものを使います。**特権で何かを書く前に**、次の順で置き場所を確かめます（PR #221 の round 2 指摘 1）。
   1. 既にある親（`/`、`/usr`、`/usr/local`、`/usr/local/lib`、あれば `/usr/local/lib/magickit-inventory`）を `stat` で確かめます。どれも symlink でない実在のディレクトリで、root 所有で、group と other が書き込めないこと。1 つでも満たさなければ止めます。
   2. `/usr/local/lib/magickit-inventory` が無ければ `sudo mkdir -m 0755 /usr/local/lib/magickit-inventory` で作ります。
   3. `/usr/local/lib/magickit-inventory/<sha>` が既にあれば、中身が何であっても使わずに止めます（同じ sha のディレクトリは使い回しません）。無ければ `sudo mkdir -m 0700 /usr/local/lib/magickit-inventory/<sha>` で新しく作ります。`mkdir` は、既にあるものがあれば失敗するので、作れたときだけ先に進みます。このディレクトリは root だけが書き込めるので、ほかの uid が中に symlink などを置くことはできません。
   4. その中に、ファイルを新しく作ります。既にあるファイルは上書きしません（`noclobber`）。
      ```
      sudo sh -c 'umask 022; set -C; git --git-dir=<bare mirror> show <sha>:ops/service_user/inventory.py > /usr/local/lib/magickit-inventory/<sha>/inventory.py'
      ```
      置いたファイルが `root:root` 0644 の通常のファイルであることを `stat` で確かめます。
3. 実行の直前に、置いたファイルが指定した commit の blob と一致することを確かめます。`sudo git hash-object /usr/local/lib/magickit-inventory/<sha>/inventory.py` が `sudo git --git-dir=<bare mirror> rev-parse <sha>:ops/service_user/inventory.py` と一致しなければ実行しません。
4. `inventory.json` は root が、手順 2 の 4 と同じ形（`set -C`、`umask 022`）で `/usr/local/lib/magickit-inventory/<sha>/inventory.json` に新しく作ります（`root:root` 0644）。中身はこの節の下の項目だけで、P1 を貼るときに一緒に貼ります。
5. 出力の置き場所は、作業する人が所有し、`{{USER_SERVICES}}` が書き込めないディレクトリにします（PR #221 の round 2 指摘 2）。checkout の中や `/` には書きません。**既にあるディレクトリは使い回さず、毎回新しく作ります**（PR #221 の round 3 指摘 1）。既にあるディレクトリには、前に書き込めた uid が `p1.json` などを symlink として置いているかもしれないからです。
   1. 親にするディレクトリ（たとえば `$HOME/magickit-p1`。無ければ `mkdir -m 0700` で作ります）と、その上のすべての親を `stat` で確かめます。どれも symlink でない実在のディレクトリで、作業する人か root の所有で、`{{USER_SERVICES}}` が書き込めないこと（group と other が書き込めないこと）。1 つでも満たさなければ止めます。
   2. その中に、`mktemp -d` で新しい private なディレクトリを作ります。`mktemp -d` は既にある名前を使わず、mode 0700 で作ります。作れたときだけ先に進みます。
      ```
      OUT="$(mktemp -d "$HOME/magickit-p1/<sha>.XXXXXXXX")" || exit 1
      ```
   3. 実行は、絶対パスで、cwd を `$OUT` にして行います。出力の 2 つのファイルは、その新しいディレクトリの中に、上書きしない形（`set -C`）で作ります。inventory の終了コードを変数に取って記録し、その値をそのまま返します。inventory の呼び出しは `if` の条件に置きます。シェルで `set -e`（errexit）が有効でも、終了コード 3 でシェルが止まらず、`exit-code` が必ず記録されるようにするためです（PR #221 の round 4 advisory）。
      ```
      cd "$OUT" && set -C && if sudo /usr/bin/python3 -I -S /usr/local/lib/magickit-inventory/<sha>/inventory.py --config /usr/local/lib/magickit-inventory/<sha>/inventory.json > "$OUT/p1.json"; then rc=0; else rc=$?; fi; echo "exit=$rc" > "$OUT/exit-code" && (exit "$rc")
      ```
   4. 先に進むかどうかは、`$OUT/exit-code` に記録した値で決めます（下の、終了コード 3 で手順 2 に進まない、という規則）。シェルが返す値も同じ値ですが、判断の根拠は記録した値です。
6. P1 を貼るときは、指定した sha、手順 3 の blob の値、手順 2 と手順 5 の `stat` の結果、`$OUT` の名前も書きます。

- `inventory.json` には次を書きます。
  - `users`：対象の uid（`{{USER_SERVICES}}` を含む）
  - `paths`：各 service のコード、venv、設定、それぞれの親ディレクトリ
  - `groups`：対象の group
  - `access`：判定する（unit か pid、path）の組。`boundary` は既定で true です。
- 出力は許可リストに限られます。値、コマンドライン、sudoers の生の行は出ません（`tests/unit/test_service_user_inventory.py::test_dummy_secret_never_reaches_stdout_or_stderr`）。
- 終了コード 3 は、信頼の境界にかかわる `unknown` が残っていることを意味します。**手順 2 には進みません。**通常のプロセスでないものを手で判定し直すことはしません。該当するプロセスの構成をどう変えるかは、P1 の結果を見て別に決めます（r5 §D'''）。
- 判定の実装は、`setpriv` コマンドではなく fork した子プロセスで行います。子プロセスは対象の gid、groups、uid を `setgroups`／`setresgid`／`setresuid` でそのまま引き受けます。資格情報の取り方は r4 §D'' と同じで、子プロセス自身の `/proc/self/status` を対象と照合します。
- 資格情報の表（r2 §A、r3 §A'）は手で作ります。値は書かず、項目名と読み手だけを書きます。既存の値は専用 uid に移してよく、ローテーションはしません（msg-3269 の裁定）。**新しく secret を作る場合は Tier-C `security` です。**
- **P1 の値の出所（PR #207 の指摘 6）。** P1 として貼る値は、次の 1 つの経路で集めたものだけです。
  - `develop` に入っている `ops/service_user/inventory.py`（PR #218 で merge）を、上のコマンドで root として実行した出力（`p1.json`）。実行するのは Takahito さん（または Takahito さんが指示した人）で、ホスト上の作業はエージェントは行いません（ADR-2026-10-22-24）。
  - 貼るときは、実行した commit、実行日時、実行した人、終了コードを書きます。
  - この経路で集めていない値（記憶、別のコマンドの出力、設計時の仮定。`target.json` の値もここに入ります）は `unknown` です。合格の根拠にはしません（r3 §D'）。手で作る表（下の資格情報の表、「受入 1 の証拠」欄）は、手で作ったことと作った人を書き、inventory の出力と区別します。
- P1 の出力には、次も記録します。
  - 名前解決の前提（受入 1）。`nsswitch` の 3 行と group の判定結果です。source ごとの情報がそろっていることの証拠は、「受入 1 の証拠」欄に手で書きます（r5 Obj-4-9）。
  - 各 service が今使っている sudoers の項目。
  - Magickit の uid で動くプロセスの木が `src/magickit/subprocess_allowlist.py` の範囲に収まるか。inventory はプロセスの行（pid、ppid、unit、exe）を出すだけで、一覧との照合はしません。照合は人が出力を見て行い、照合したことと照合した人を書きます。
    - deploy runner（`deploy/launcher.py`、`deploy/runner.py`、`deploy/agent.py`）は、sudo を使い、登録された script を `/bin/bash` で実行します。r2 §C の「移さないもの」に当たるかどうかは、P1 で確かめます。runner を専用 unit に移すために sudoers が要る場合は Tier-C `security` です。
- 次の 2 つの更新経路を区別して記録します（r6 §I4）。
  - **移行前から使っている更新経路**（deploy-sync など）。P1 で特定します。
  - **新しい drop-in installer**（§6）。

## 5. 配備の順番（r1 §4 を r2〜r9 で更新したもの）

| 手順 | 内容 | 失敗したら |
|---|---|---|
| 0 | P1 をこのスレッドに貼る | 2 に進まない |
| 1 | Conclair 手順 1 の証拠を受け取る（§9 の (a)/(b)/(c) をここで決める） | Conclair の手順 5 に進まない |
| 2 | sysusers、tmpfiles、置き場所、設定、unit を用意する。前の unit と設定は残す | — |
| 3a | Prismind を単独で `User=spirrow-prismind` に切り替える | 前の unit に戻す |
| 3b | Conclair principal と Magickit をまとめて切り替える（§10 の §2-3）。開始条件は §9 | uid 境界の違反（旧 uid からの接続が拒否されない、など）なら §8 の「uid 境界の違反」だけ。それ以外は §10 の §3（§10.0 の条件つき） |
| 4 | 記録をとる（§7）、受入 3 | 3b を戻す（§9 の条件を満たしてから） |
| 5–6 | **今回の配備では行いません（§10.0、msg-3454）。** grants は空のままです。Conclair 手順 5・6（§10 の §2-5〜6、§4、§5）は中継の段階 2 を有効にするときの条件に移ります | — |
| 6.5 | 2a の前の静的 preflight：受入 1・2 と spirrow-prismind#67 の CI。一時 unit は使わない | 2a に進まない |
| 7 | Prismind 2a の後に ACC-2a（受入 4） | §8 |

受け入れ条件と手順の対応は r3 §H' のとおりです。gate と受け入れ条件は msg-3265 のままです。

## 6. Magickit の slot（r5 §E'''、r6 §E4、r7 §E5、r8 §E6）

1. Takahito さんが merge commit の sha を指定します。wheel を `/var/cache/magickit-wheels/<sha>/` に取得します。URL は `manifest.json` の `url` です。installer が sha256 を確かめます。
2. `sudo /usr/bin/python3.12 -I -S /usr/local/sbin/magickit-install-slot install --sha <sha> --mirror <bare mirror> --slots /opt/spirrow-magickit/slots --wheels <dir>`
   - sha が mirror の `main` の祖先でなければ止まります。
   - `git archive` で取り出したものを、tree と blob 単位で完全に照合します。
   - `REVISION` を書きます。
   - venv は `pyvenv.cfg`、`bin/python` の symlink、空の site-packages の 3 つだけで作ります。
   - manifest と lockfile を照合し、base python と target を照合し、wheel の tag を確かめます。
   - wheel の受け入れ条件と RECORD を照合します。
   - 展開する前に衝突を拒否し、展開した後に site-packages 全体を照合し直します。
   - 最終的な slot を検査し、`<sha>.install-record.json` を書きます。依存パッケージ由来の `.pth` の一覧も、ここに残ります。
   - slot は書き換えません。同じ sha の slot がすでにあれば止まります。
3. `sudo /usr/bin/python3.12 -I -S /usr/local/sbin/magickit-install-slot switch --sha <sha> --slots ... --dropin /etc/systemd/system/spirrow-magickit.service.d/20-slot.conf`
   - drop-in には `User=spirrow-magickit`、`WorkingDirectory=<slot>`、`ExecStart=<slot>/venv/bin/python -I -m magickit.main` を書きます。今の slot を示すのは drop-in だけで、active symlink は使いません（r5 Obj-4-10）。
4. `sudo /usr/bin/python3.12 -I -S /usr/local/sbin/magickit-install-slot verify --sha <sha> --dropin ...`：§F5 の 4 条件を確かめます。
   1. health の pid が MainPID と一致し、starttime が問い合わせの前後で変わらないこと。
   2. health の revision、drop-in が指す slot の `REVISION`、指定した sha の 3 つが一致すること。
   3. revision が `sys.prefix` の親から読まれていること（`src/magickit/runtime_identity.py`）。
   4. `module_path` が import root（`<slot>/src/src`）の下にあること。

   1 つでも成り立たなければ、切り替えは失敗です。

`spirrow-magickit-mcp.service` も同じ uid で動かすかどうかは、P1 で決めます。動かす場合も、同じ slot を使う drop-in を手で書き、§F5 と同じ確認をします。

## 7. 手順 4 の記録

- 次の owner、group、mode を記録します。
  - socket、ディレクトリ、コード、venv、設定と、その親ディレクトリ
  - unit と drop-in
- 両方の group のメンバーと、その gid を primary group にしている user を記録します。
- 稼働中の全プロセスの `/proc/<pid>/status`（Uid／Gid／Groups）を記録します。受入 3 として、Magickit には `prismind-principal` があり、Prismind にはないことを確かめます。
- Prismind のデータディレクトリと保存ファイルの group が `prismind-principal` でないことを確かめます。Magickit の uid で `test -r` と `test -w` がどちらも失敗することも確かめます。
- uid が `spirrow-magickit` のプロセスの木を、`subprocess_allowlist.py` の範囲と照合します。一致しなければ uid 境界の違反として §8 に従います（3b を戻すのは、§8 の 6 の別に承認された復旧の手順に従う場合だけです）。
- 3b の後にもう一度、Magickit から Prismind への既存の呼び出しと、MindWire の host から Magickit に届くこと（ADR-2026-06-04-18）を確かめます。
- 戻すための準備（前の unit と設定）が残っていることを書きます。

## 8. 失敗したとき（r5 §G'''、r6 §G4）

- **戻し先**は、msg-3265 の Recovery 表だけで決めます。switch の request を始めた後に、復旧の中で再検査して失敗した場合は、deploy の失敗として扱い、forward-fix の規則に従います。
- **最初の ACC-2a が失敗した場合**（失敗の種類は問いません）：
  1. switch と 2b を止めます。
  2. Prismind を PR-1b の floor に戻します。
  3. socket が ENOENT になったことと、TCP legacy の経路が動くことを確かめます。
  4. 戻せなかった場合は、`spirrow-prismind.service` を止めます。
- **uid 境界の違反が見つかった場合**（どの状態でも）：
  - **この処理は、ほかのどの戻し方よりも優先します**（PR #221 の round 1 指摘 2）。§5 の表の「失敗したら」、§7 のプロセスの木が一致しないときの戻し方、§10 の §3（旧 uid に戻して `principal_peer_uid` を未設定で再起動する）、§9 の (c) の再起動は、uid 境界の違反があるあいだは使いません。旧 uid に戻すと、違反を起こしたかもしれない旧 uid のプロセスに principal の経路を開き直すことになるからです。grants が空でも、peer の分離ができていることにはなりません。
  - uid 境界の違反に当たるものの例：旧 uid（`{{USER_SERVICES}}`）からの接続が拒否されない、peer uid が Magickit の uid と一致しない、受入 3 が成り立たない、Magickit の uid のプロセスの木が許可した一覧に収まらない（§7）。
  1. 後続の作業を止めます。
  2. Prismind と Conclair principal を、それぞれ独立に止めます。
  3. 両方が止まったことを確かめたところで、P の処理は終わりです。
  4. どちらかが止まったことを確かめられない場合は、どの復旧も始めず、このスレッドに報告します。
  5. **この手順書の uid 境界の違反の処理は、ここ（止めたことの確認と、このスレッドへの報告）で終わります**（PR #221 の round 2 指摘 3）。Prismind を止めた後は、受入 3 を確かめるためのプロセスが無いので、この手順書の中では再開の条件を確かめられません。
  6. principal の経路の再開と、通常の戻し方（§10 の §3 など）への復帰は、この手順書では行いません。Takahito さんが別に承認した復旧の手順で行います。その手順には、少なくとも次を入れます。
     - 違反の原因を取り除いたこと。
     - Magickit の uid のプロセスの木を P1 と同じ方法で採取し直し、許可した一覧と一致したこと。
     - principal の経路を閉じたまま Prismind を起動し、受入 3 を新しく確かめること。確かめられなければ、もう一度止めること。
     - Conclair を再起動する前に、§9 の「再起動の前の条件」を満たすこと。
- **手順 4 で問題があった場合**：§9 の条件を確かめてから 3b を戻します。

## 9. 3b を始める条件・戻す前の条件（r6 §G4、r7 §G5、r8 §G6）

どれを使えるかは手順 1 で決め、ここに記録します：（　）

- **(a)** 同じプロセスの中で grants が変わらないことを、Conclair 側が保証している場合。保証の出典を記録します。MainPID と starttime が一致していれば、証拠は有効です。
- **(b)** 読み込まれた grants の件数をその場で問い合わせられる場合。3b を始める直前と、戻す直前に件数を取得し直し、件数が 0 で、MainPID と starttime も一致することを確かめます。
- **(c)** (a)・(b) がない場合、**またはその場で使えない場合**。Conclair principal を止め、止まったことを確かめた状態でだけ、3b を始めたり戻したりします。

**再起動の前の条件（(a)・(b)・(c) のどれでも）**（PR #221 の round 1 指摘 3、round 2 指摘 4）：(a)・(b)・(c) は今動いているプロセスについての証拠です。3b でも §10 の §3 でも、Conclair は別のプロセスとして起動し直し、起動時に読む設定から grants を読みます。そのため、どの分岐を使う場合も、3b の切り替えで再起動する前と、戻すために再起動する前のそれぞれで、起動時に読む設定（3b なら §10 の §1 の専用の設定ファイル、戻す場合は前の unit が読む設定）の grants が空であることを、ファイルの中身で確かめて記録します。空であることを確かめられなければ、再起動はしません（(c) なら Conclair principal は止めたままです）。このスレッドに報告します。

(a) か (b) を選んだ後でも、次のどれかが起きたら、その場で (c) に移ります。

- 件数の問い合わせに失敗した。
- MainPID か starttime が一致しなかった。
- (a) の保証の出典を確かめられなくなった。

**取得した件数が 0 でなかった場合は、(c) には移りません。** 証拠が無いのではなく、grants が空でない証拠があるからです。grants は今回の配備のあいだずっと空のはずなので（§10.0）、これは食い違いです。3b を始めることも戻すことも、Conclair を再起動することもせず、配備を止めてこのスレッドに報告します。食い違いの原因を取り除き、起動時に読む設定の grants が空であることを確かめるまで、再起動はしません。

## 10. Conclair 部分（msg-3078 より逐語）

### §10.0 msg-3454 による変更（今回の配備で有効な手順）

**この節が §10 の逐語部分より優先します。** 逐語部分は出典の記録として残しますが、下の「今回は行わない」と書いた箇所は、今回の配備では実行する手順ではありません。

出典：msg-3454（Fermi の代行投稿、2026-12-20）の §2。spirrow-magickit/T-magickit-session-operator-end-relay msg-3378 §1 の逐語です。operator_end の中継は段階 1（内部関数だけ、SpirrowGames/spirrow-magickit#206）で、外から呼べる入口はありません。外部への公開は段階 2 で、Takahito さんの裁定（msg-3268）の 4 条件がそろってからです。

| §10 の箇所 | 今回の配備 |
|---|---|
| §2 の手順 1〜4 | そのまま行います。手順 3 の確認は 2 つです。(1) peer uid：Magickit の専用 uid は通り、旧 uid（`{{USER_SERVICES}}`）は拒否されること。(2) relay の自動既読（今すでに動いている既存の機能）が切り替えの後も動くこと。どちらも今回の配備の確認で、段階 2 に移す operator_end の確認（手順 6、§4、§5）とは別です。(1) が失敗したら uid 境界の違反として §8 に従い、§3 は使いません。(2) だけが失敗したら §3 で戻します |
| §2 の手順 5（grants を設定して再起動） | **今回は行いません。** grants は空のままです。段階 2 まで行いません |
| §2 の手順 6（再起動後の再確認と、operator_end の 404 確認） | **今回は行いません。** 手順 5 の再起動が無いので、再確認の対象がありません。404 の確認は呼び出す入口が無いのでできません。中継の段階 2 を有効にするときの条件に移ります（T-magickit-session-operator-end-relay） |
| §3（手順 3 の戻し方） | 有効です。ただし uid 境界の違反（旧 uid からの接続が拒否されない、など。§3 の「戻す条件」の 3 つ目の例を含みます）には使わず、§8 の「uid 境界の違反」に従います。§3 に戻るのは、§8 の 6 の別に承認された復旧の手順に従う場合だけです。§3 で Conclair を再起動する前に、§9 の「再起動の前の条件」を満たします |
| §4（手順 6 で失敗したときの処理） | **今回は使いません。** 手順 6 を行わないためです。grants は最初から空なので、§4 の 1 が目指す状態に、前もって寄せてあります |
| §5（手順 6 の合格条件） | **今回は使いません。** 段階 2 の条件として残します |

msg-3454 は、grants の項目を「手順書の文面からの推測なので、実際の手順と合っているか確かめてほしい」としていました。§2 の手順 5 は「grants を設定し、再起動します」で、grants を空でなくする操作は手順 5 だけです。手順 6・§4・§5 はすべて手順 5 の後の確認と失敗処理なので、上の表で実際の手順と合っています。

### 逐語部分

以下は msg-3078（Fermi の代行投稿、2026-12-18）から逐語で写したものです。採用した版は msg-3078 に貼られた版で、各節の見出しにその元（spirrow-conclair の msg-176・178・180・195）を書いています。出典の実際のアカウント名は `{{USER_SERVICES}}` に置き換えています（冒頭の placeholder の規則）。中の `<PATH_n>` は、読み取りツールによる置き換え表記をそのまま残しています。実際のパスは出典で確かめてください。

### §1. 移行先の条件（spirrow-conclair msg-176 Obj-3-1 より逐語）
- **移行先の条件**（`T-magickit-runs-as-dedicated-service-user` の Conclair 部分に、この文言で渡します）
  - 実行コードと venv は、root が所有する置き場所に置きます（例：`<PATH_1>`）。`{{USER_SERVICES}}` が普段の権限で書き換えられないようにします。親ディレクトリも同じ条件です。
  - 設定は専用のファイルに分けます。中身は principal app が使う項目だけで、所有は `root:spirrow-conclair-principal`、mode は 0640 です。
  - 共有の `.env` は複製も参照もしません。
  - DB に接続する資格情報は、principal app 専用の値にするか、今の値を必要な項目だけ写すかを、そのスレッドで決めます。新しい読み手を増やす形になる場合は、そのスレッドで改めて Tier-C security を検討します。
  - 書き換えに sudo が要る構成にすれば、残る経路は裁定 A が受け入れた「sudo を使い、ログに残る」ものだけになります。
  - 配備のときに記録する項目に、コード・venv・設定ファイルとその親ディレクトリの owner と mode を足します。
- **この形なら、追加の Tier-C は要りません。** 既存の `.env` を読める範囲を広げないからです。

### §2. 配備の順番（msg-176 Obj-3-5 より逐語）
1. このスレッドの PR を deploy します。uid は未設定、grants は空です。今の動きと同じです。
2. `T-magickit-runs-as-dedicated-service-user` の作業です。
   - Magickit の専用 user を作り、`conclair-principal` group に入れます。
   - Conclair の principal 専用 user を作り、root 所有の置き場所、専用の設定、unit の変更を用意します。
3. **1 回の配備で、まとめて切り替えます。**
   - Conclair の principal unit を専用 user で再起動し、同時に `principal_peer_uid` を設定します。
   - Magickit を専用 user で再起動します。
   - その後、relay の自動既読が動くこと、`{{USER_SERVICES}}` からの接続が拒否されることを確かめます。
4. ここまでの状態を記録します。
   - socket、ディレクトリ、コード、設定の owner／group／mode
   - group のメンバーと、その gid を primary group にしている user
   - `ps` の結果
   - peer uid が Magickit の uid と一致すること
5. Takahito の指示で grants を設定し、再起動します。
6. **再起動の後で、もう一度確かめます。** socket は作り直されるので、owner／group／mode と、`{{USER_SERVICES}}` が拒否されることを見直します。そのうえで、Obj-3-3 の 404 で届くことを確かめます。

各段階は ADR-24 に従い、Takahito の指示で行います。

### §3. 手順 3 の戻し方（msg-178 Obj-4-3 より逐語）
次の手順を、`spirrow-magickit/T-magickit-runs-as-dedicated-service-user` に渡す手順の手順 3 に足します。
- **戻す条件**：手順 3 の確認のどれかが失敗したとき。例：Conclair か Magickit の片方だけが再起動に失敗した、relay の自動既読が動かない、`{{USER_SERVICES}}` からの接続が拒否されない。
- **戻し方**：grants は空のままにして、両方の service を、切り替える前の整合する構成に戻します。
  1. Conclair の principal unit を、前の unit（{{USER_SERVICES}} で動き、`principal_peer_uid` は未設定）に戻して再起動します。
  2. Magickit を前の実行 user に戻して再起動します。
  3. relay の自動既読が動くことを確かめます。
- 両方を戻すと、手順 1 の後の状態（今の動き）になります。
- 戻す手順は、切り替えの前に準備しておきます。前の unit ファイルと設定を残しておくことです。手順 4 の記録にも、戻すための準備があることを書きます。

### §4. 手順 6 で失敗したときの処理（msg-180 Obj-5-1 より逐語）
配備の手順 6 で失敗したときの処理を、次のように改めます。

1. **grants を空に戻し、principal app を再起動します。** 設定ファイルを直すだけで終わりにはしません。稼働中のプロセスが、前の grants を持ったまま残るためです。
2. **無効になったことを確かめます。**
   - 正規の中継（Magickit の uid）から、手順 6 と同じ principal で、存在しない uuid に operator_end を呼びます。
   - 次の 2 つがそろえば、無効になったと判定します。
     - HTTP 403 が返ること
     - 本文が `OperatorEndNotAllowed` であること（grants が空のときに返す固定の拒否です。§2）
   - あわせて、relay の自動既読が動くことを確かめます。
3. **上の再起動か確認のどちらかが失敗したら、`spirrow-conclair-principal.service` を止めます。**
   - 止めているあいだは、relay の自動既読も止まります。それでも、operator_end が使える状態を残すより安全なので、止める方を選びます。
   - 復旧は、空の grants で起動し、2 の確認が通ってから行います。
4. 1〜3 の結果は、手順 4 の記録に足します。

この手順は、手順 3 の戻し方とあわせて、`spirrow-magickit/T-magickit-runs-as-dedicated-service-user` に渡す配備の手順書に入れます。

### §5. 手順 6 の合格条件（msg-195 より）
手順 6 の確認（Obj-3-3 の「存在しない uuid に operator_end を呼んで 404 が返る」）では、HTTP の status に加えて、本文の `details.code == "operator_end_session_not_found"` を照合します。v5 では `detail.code` と書かれていましたが、実装（spirrow-conclair#49、msg-182）はこの形です。

## 11. 更新経路（r3 §I'、r6 §I4）

- **移行前から使っている更新経路**（P1 で特定したもの）
  - 切り替えのときに止めます。
  - 元に戻すのは、最初の移行が失敗し、Magickit が旧 uid と旧 slot に戻ったことを確かめた場合だけです。
- **新しい drop-in installer**（§6）
  - 切り替えた後に、Magickit の配備先を変える唯一の経路です。
  - 対象は、Magickit の slot と drop-in だけです。

## 12. Tier-C になるもの

- Magickit 以外を `prismind-principal` か `conclair-principal` に入れること（`security`）。
- 新しく secret を作ること（`security`。msg-3269 の裁定は既存の値の移管だけが対象です）。
- sudoers を新しい principal に与えること（`security`。`{{USER_SERVICES}}` 側の同じ項目を外して「移す」形にできれば、広げる幅は最小になります）。
