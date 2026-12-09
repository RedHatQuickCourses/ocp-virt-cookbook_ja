# 翻訳同期ツール テスト仕様 (版間の対応づけ)

`SYNC-SPEC.md` の §11 (受け入れ条件と回帰テスト) を、テストケースに分けたもの。仕様の節番号は `SYNC-SPEC.md` のもの。

## 1. 方針

- 各ケースに ID を付け、テストの docstring の先頭に書く (例: `"""AL-07: ..."""`)。仕様とテストの対応を、ID で検索して確かめられるようにする
- 各ケースは、入力、期待する結果、テストの種類、入れる PR を持つ
- PR 1 のケースは PR 1 で、PR 2 のケースは PR 2 で書く。PR 1 で書いたケースは、PR 2 でも通ること (CK-10 と CK-11 を除く。PR 2 では version 1 の `outdated` を移行のエラーにし、check の書き込みも変えるため、MG-03 と CK-20 に置き換える)
- AI は呼ばない (3 節の偽物)。ネットワークにも出ない (既存の `_run_main` が `urllib.request.urlopen` を塞ぐ)
- 期待する結果は、出力の文言よりも、組の一覧、マニフェスト、ファイルの内容、AI の呼び出し (訳したブロックの数とプロンプトの中身) で確かめる。出力の文言は、仕様で決めたラベル (`OUTDATED`、`NEW`、`HOLD` など)、ID、行番号だけを確かめる
- 「変わらない」「呼ばない」を確かめるケースでは、その処理の経路に実際に入ったことも確かめる (別の差分を入力に入れて、ページの処理や事後補正が動くようにする)。経路に入らなかったために通るテストにしない

## 2. テストの種類と置き場所

| 記号 | 種類 | ファイル | 内容 |
|---|---|---|---|
| U | 単体 | `tests/test_en_alignment.py` (新規) | `_lib/en_alignment.py` の対応づけ (5.5)。英語のテキストだけを入力にする |
| C | 合成 | `tests/test_composition.py` (新規) | 合成・保留・曖昧な候補の解決 (5.6)。観測するのは合成の結果 (新ブロックごとの旧 JA ブロックと行、付いているアンカー、統合先、出力の回数、保留とその理由、`REVIEW`) で、ファイルの書き出しではない (書き出しは TR・RC で見る) |
| L | ライブラリ | `tests/test_lib.py`、`tests/test_sync_fixes.py` (既存) | パーサ、マニフェスト、確定処理、キャッシュのキー、Git のラッパーなど |
| E | E2E | `tests/test_sync_e2e.py` (既存に追加) | 一時ディレクトリの upstream と ja の Git リポジトリで、スクリプトを実行する |

## 3. 共通の道具

### 3.1 既存のもの (と制約)

- `_Repos` (`test_sync_e2e.py`): upstream (英語) と ja のリポジトリを作る。`commit()`、`run_script()`、`statuses()`、`manifest()`、`init_synced()`。`run_script()` はスクリプトを子プロセスで実行し、終了コードが 0 でなければ `AssertionError` にする。親プロセスの `mock.patch` は子プロセスに届かない
- `_FakeAI`: `_call_ai_batch` などのバッチ関数そのものを差し替え、入力ごとに訳か `None` を返す。本物のバッチの解析と、ブロックごとの呼び出しへの切り替え (9.21) は通らない。モデルと thinking level は記録しない。既定の訳文は呼び出しの通し番号で決まる
- `_run_main`: `sync-translate.py` を毎回新しくロードして `main()` を ja リポジトリで実行し、標準出力だけを返す

### 3.2 追加するもの

- **ブロック列から AsciiDoc を作る関数** (`_page(tokens)`): 4.1 の表記の列を AsciiDoc のテキストにする。**文書見出し (`= T`) は付けない** (文書見出しは独立したブロックになり、旧・新で一意に一致するため、骨格や隣の根拠が変わる。パーサは文書見出しのないページも読める)。表の表記は略記で、テストでは型付きの列 (`[("P", "a"), ("L", "a", "x")]` など) で書く (本文に空白や `#` を含められるように)
- **対応づけの結果をそのまま見る関数** (`_view(result)`): 組を集合にまとめずに返す。テストは先に、組の数と 1 対 1 (どの旧・新インデックスも 1 回まで) を確かめ、そのうえで次を別々に比べる: 組 (旧インデックス、新インデックス、分類、`moved`、組にした手順の番号)、旧 ID と新 ID、骨格、区間、セクションの対応、曖昧な候補、`added`、`deleted`
- **同じプロセスで CLI を実行する関数** (`_run_cli(repos, script, *args, patches=None)`): `sync-check.py`、`sync-status.py`、`sync-mark.py`、`sync-translate.py` を新しくロードし、`patches` (ロードしたモジュールを受け取って差し替えを行う関数) を当ててから `main()` を実行する。標準出力、標準エラー、終了コード、中断の例外を返す。子プロセスで調べるときのために、`run_script(..., check=False)` も用意する
- **呼び出しを指定できる AI の偽物** (`_ScriptedAI`): `_call_ai` (1 回の HTTP 呼び出し) の層で差し替える。呼び出しの種類 (バッチ / ブロックごと)、入力に含まれる文字列、試行の回数ごとに、返す応答 (訳、解析できない応答、失敗) を指定できる。モデル、thinking level、プロンプトの種類 (新規 / 更新 / 訳し直し / タイトル / コメント / 重複の訳し直し / nav の表示テキスト) も記録する。「AI の呼び出しの回数」は、HTTP の呼び出しの回数ではなく、**訳したブロックの数** で数える
- **中断の注入**: 実装は、名前の付いた中断点 `_checkpoint(name, path)` を呼ぶ (通常は何もしない関数)。テストはこれを差し替えて、指定した名前とパスの n 回目で例外 `_SimulatedCrash` を投げる (複数のファイルを書く実行で、別のファイルで止まらないように)。中断点の名前:

  | 名前 | 場所 |
  |---|---|
  | `after_writing_record` | `writing` をプログレスファイルに記録した直後、日本語ファイルを書く前 |
  | `after_ja_write` | 日本語ファイル (ページか nav.adoc) を書いた直後 (7.4 ステップ 8h、9、新規ファイル翻訳) |
  | `after_manifest_write` | 確定処理でマニフェストを書いた直後 (7.3 の 2f) |
  | `after_snapshot_write` | 確定処理でスナップショットを書いた直後 (7.3 の 2f) |
  | `before_finalized_record` | `finalized` をプログレスファイルに記録する直前 |
  | `after_snapshot_delete` | ページの削除で、スナップショットを消した直後 (9.4) |

- **時計の固定**: 実装は現在時刻を `_now()` から得る。テストは差し替えて固定の時刻を返す。中断ありの実行では、再開のときに別の時刻 (翌日) を返す
- **Git の差し替え**: `git_show`、`git_show_binary`、`git_ls_tree`、ref の解決は、各スクリプトが直接 import しているため、`_lib.git_utils` ではなく、**使う側のモジュールの名前** を差し替える。対象 SHA の一覧は成功させ、特定のパスや特定のコミットの読み取りだけを失敗させる、といった指定ができるようにする。ref を動かすテストでは、ref を SHA に解決した直後に upstream に新しいコミットを作って fetch する
- **リポジトリの複製** (`_Repos.clone()`): 2 つの実行を同じ初期状態から行って比べるときは、別々に `_Repos` を作らずに複製する (別々に作ると、コミットの SHA やマニフェストの `initialized_at` が異なる)
- **バイト単位の比較**: 実行の前後で、マニフェスト、`originals/`、日本語ファイル、プログレスファイルのバイト列 (ハッシュ) を比べる関数
- **書き込みの記録**: ファイルのパスごとに、書き込みの回数を数える (原子的な書き込みの関数を包む)。「1 回だけ書く」「書かない」を確かめるのに使う

## 4. ケース

### 4.1 版間の対応づけ (5.5) — AL

すべて種類 U、PR 1。

**ブロック列の表記**: ブロックを空白で区切って並べる。インデックスは 0 から数える (文書見出しはない)。

| 表記 | ブロック |
|---|---|
| `P:a` | 本文が `a` の段落 (prose) |
| `L:a` | 本文が `a` のリスト項目 (`* a`) |
| `L:a@x` | 本文が `a` で、`xref:x.adoc[]` を含むリスト項目 |
| `H2:S` | 見出し `== S` (`H3` は `===`) |
| `A:id` | 見出しの直前の行のアンカー `[[id]]`。パーサでは独立した `block_attribute` ブロックになり、インデックスも 1 つ使う。直後の見出しの明示アンカーとしても扱う (5.5 手順 3、3.4) |
| `C:t/B` | タイトル `.t`、本体 `B` のコードブロック (`B` は 1 行以上。`#` のコメント行も本体に含む) |
| `C:t/B#id` | 直前の行に `[#id]` があるコードブロック (パーサはコードブロックと 1 つにまとめる) |
| `N:a` | `NOTE: a` (admonition_inline) |

**期待結果の表記**: `o→n U` は旧 `o` と新 `n` の組で `unchanged`、`E` は `edited`、`UM` / `EM` は `moved` 付き。`+n` は新 `n` が `added`、`-o` は旧 `o` が `deleted`。`?{o,...}/{n,...}` は曖昧な候補の集合。`S:o↔n` は、旧の見出し `o` が始めるセクションと、新の見出し `n` が始めるセクションの対応。手順の番号は `(手順 3)` のように書く。

| ID | 内容 | 旧 | 新 | 期待結果 |
|---|---|---|---|---|
| AL-01 | 先頭に挿入 | `P:a P:b P:c` | `P:x P:a P:b P:c` | `+0`、`0→1 U`、`1→2 U`、`2→3 U` (`moved` なし) |
| AL-02 | 中央に挿入 | `P:a P:b P:c` | `P:a P:x P:b P:c` | `0→0 U`、`+1`、`1→2 U`、`2→3 U` |
| AL-03 | 末尾に挿入 | `P:a P:b` | `P:a P:b P:x` | `0→0 U`、`1→1 U`、`+2` |
| AL-04 | 先頭を削除 (`A B → B`) | `P:a P:b P:c` | `P:b P:c` | `-0`、`1→0 U`、`2→1 U`。旧 ID `_root/prose/0` (削除) と新 ID `_root/prose/0` (旧 `_root/prose/1` と同じ内容) を別のものとして返す |
| AL-05 | 中央を削除 | `P:a P:b P:c` | `P:a P:c` | `0→0 U`、`-1`、`2→1 U` |
| AL-06 | 末尾を削除 | `P:a P:b P:c` | `P:a P:b` | `0→0 U`、`1→1 U`、`-2` |
| AL-07 | 編集と挿入が隣り合う (受け入れ条件 1 の縮小版) | `H2:Topics` と `L:i0@t0` ... `L:i14@t14` (15 項目) | `L:i7@t7` を `L:i7x@t7` に変え、その直後に `L:new@n` を挿入 | 見出しと `L:i0`-`L:i6` は `U`、`8→8 E` (手順 3、識別子 `t7`)、`+9`、`L:i8`-`L:i14` は旧 `9`-`15` → 新 `10`-`16` の `U`。`moved` なし |
| AL-08 | 末尾のブロックだけ編集 (右端は番兵) | `P:a P:b P:c` | `P:a P:b P:c2` | `0→0 U`、`1→1 U`、`2→2 E` (手順 6b) |
| AL-09 | 骨格が空 | `P:a` | `P:a2` | 骨格は空、区間はページ全体の 1 つ。`0→0 E` (手順 6b) |
| AL-10 | 隣り合う入れ替え | `P:a P:b` | `P:b P:a` | 骨格は `1→0`、`0→1 UM` |
| AL-11 | 骨格の選び方 (`A B C D → B D C A`) | `P:a P:b P:c P:d` | `P:b P:d P:c P:a` | 旧の順の新インデックスの列は `[3,0,2,1]`。長さ 2 の候補 `[0,1]` と `[0,2]` のうち辞書順で小さい `[0,1]` を選び、骨格は `1→0`、`3→1`。`0→3 UM`、`2→2 UM` |
| AL-12 | セクションをまたぐ移動 | `H2:A P:p1 P:p2 H2:B P:p3` | `H2:A P:p1 H2:B P:p3 P:p2` | `2→4 UM`、ほかは `U` |
| AL-13 | 種別の変更 | `P:Use x.` | `N:Use x.` | `-0`、`+0` |
| AL-14 | 見出しの変更と本文の編集 | `H2:Old P:p1 P:p2 P:p3` | `H2:New P:p1 P:p2 P:p3b` | `S:0↔0` (手順 4c、直接の子 `p1`、`p2` の 2 件)、`0→0 E` (`RENAMED`、`moved` なし)、`1→1 U`、`2→2 U`、`3→3 E` (手順 6b) |
| AL-15 | 子がすべて編集された見出しの変更 | `H2:Old P:p1 P:p2` | `H2:New P:q1 P:q2` | セクションは対応しない。`-0`、`-1`、`-2`、`+0`、`+1`、`+2` |
| AL-16 | 明示アンカーと子のまとまりが別の相手を示す | `A:a H2:X P:c1 P:c2 H2:Y P:c3` | `A:a H2:X2 P:c3 H2:Y2 P:c1 P:c2` | 骨格は `0→0`、`2→4`、`3→5` (`U`)。`5→2 UM`。見出し `X`↔`X2` はアンカー `a` で手順 3 の組になるが、旧 `X` は子のまとまり (`c1`、`c2`) で新 `Y2` を指すため対応せず、見出しの組も外す。旧 `Y` は子の組が 1 件 (識別子ではない) で対応しない。見出しは `-1`、`-4`、`+1`、`+3` |
| AL-17 | 重複キー、同数で隣に根拠なし | `P:E P:E` | `P:E P:E` | `0→0 U`、`1→1 U` (手順 5 の順番どおり) |
| AL-18 | 重複キー、隣の組を優先 (`X A X B → X B′ X A′`) | `P:X L:a@ra P:X L:b@rb` | `P:X L:b2@rb P:X L:a2@ra` | `1→3 E`、`3→1 E` (手順 3。同じ区間なので `moved` なし)。`0→2 U`、`2→0 U` (手順 5、直後の組が根拠。順番どおりの `0→0`、`2→2` にしない) |
| AL-19 | 片側だけ一意な根拠は採用しない | `P:h P:X L:a@ra P:X L:b@rb` | `P:h P:X L:b2@rb P:X L:a2@ra` | `0→0 U` (骨格)、`2→4 E`、`4→2 E`。旧 `1` の根拠のある相手は新 `1` (直前の `h`) と新 `3` (直後の `a`) の 2 つ、新 `1` の相手も旧 `1` と旧 `3` の 2 つで、双方で 1 つに決まる組がない。組になった隣があるので順番どおりにもしない。`?{1,3}/{1,3}` |
| AL-20 | 重複キー、決まらない | `P:X P:X` | `P:X` | `?{0,1}/{0}` |
| AL-21 | 曖昧な候補を手順 6 に使わない | `P:X P:X` | `P:X P:Y` | `?{0,1}/{0}`、`+1` (`Y` を旧 `X` と組にしない) |
| AL-22 | 片側にしか残っていない重複キーは曖昧にしない | `P:h P:X P:t P:X` | `P:h P:Y P:t` | 骨格は `h`、`t`。区間 (`h`、`t`) に旧 `X` が 1 つ、新 `X` が 0 で、曖昧な候補にしない。手順 6b で `1→1 E`。末尾の区間の旧 `3` は `-3` |
| AL-23 | 識別子の競合 | `C:t1/P#a` | `C:t2/Q#a C:t3/P` | 旧 0 はアンカーで新 0、本体で新 1 を指すため組にせず、手順 5-6 からも外す。`-0`、`+0`、`+1` |
| AL-24 | ページ全体では一意でない識別子をセクションの中で使う | `H2:Pre L:x1@f L:z1 H2:Rel L:y1@f` | `H2:Pre L:x2@f L:z2 H2:Rel L:y2@f` | `S:0↔0`、`S:3↔3`、`1→1 E` (手順 6a。`f` はページ全体では 2 回だが区間の中では 1 回)、`2→2 E` (6a の後に 1 つずつ残るため 6b)、`4→4 E`。6a がなければ `Pre` の区間にリスト項目が 2 つずつ残り、どれも組にならない |
| AL-25 | 識別子の照合の競合 (手順 3 と 6a が共有する照合の関数に、識別子の集合を直接与える) | `o1` = {α, β}、`o2` = {γ} (同じ種別) | `n1` = {α}、`n2` = {β}、`n3` = {γ} | `o2→n3` だけを組にする。`o1`、`n1`、`n2` は組にせず、除外の一覧として返す (6b の対象からも外す) |
| AL-26 | 手順 6b は種別ごと | `P:h P:a L:x P:t` | `P:h P:a2 L:x2 P:t` | 区間に段落とリスト項目が 1 つずつ残る。`1→1 E`、`2→2 E` |
| AL-27 | 参照が異なる 1 対 1 は組にしない | `L:a@x` | `L:a@y` | `-0`、`+0` |
| AL-28 | 参照のない段落が連続して複数編集される | `P:a P:b` | `P:a2 P:b2` | `-0`、`-1`、`+0`、`+1` (1 対 1 でないため組にしない。仕様で認めた代償) |
| AL-29 | 同名の見出しが 2 つ、配下がすべて編集 | `H2:Setup P:p1 H2:Setup P:p2` | `H2:Setup P:q1 H2:Setup P:q2` | セクションは対応せず、見出しも重複の手順 (5) で組にしない。すべて `-` と `+` |
| AL-30 | 編集して骨格の反対側へ移動 | `L:a@ra L:b L:c P:p` | `L:b L:c P:p L:a2@ra` | 骨格は `1→0`、`2→1`、`3→2`。`0→3 EM` (手順 3、区間が異なる)。旧 ID `_root/list_item/0`、新 ID `_root/list_item/2` |
| AL-31 | コードのコメントだけが変わる | `P:h C:t/[cmd, # c1] P:z` | `P:h C:t/[cmd, # c2] P:z` | コード本体全体が異なるため手順 3 の組ではない。`1→1 E` (手順 6b) |
| AL-32 | コードのタイトルだけが変わる | `C:t1/B` | `C:t2/B` | 全行の比較で `unchanged` にならない。`0→0 E` (手順 3、コード本体) |
| AL-33 | ハッシュの衝突 | AL-10 と同じ (ハッシュ関数を、常に同じ値を返すものに差し替える) | — | AL-10 と同じ結果 (一致は本文の比較で決める) |
| AL-34 | 識別子による子 1 件でセクションが対応する | `H2:Old L:x@r P:p` | `H2:New L:x2@r P:q` | `1→1 E` (手順 3)、`S:0↔0` (手順 4c、識別子の組 1 件)、`0→0 E` (`RENAMED`)、`2→2 E` (手順 6b) |
| AL-35 | 子は直接の子だけを数える | `H2:A H3:B P:p1 P:p2` | `H2:A2 H3:B P:p1 P:p2` | `p1`、`p2` は `B` の子で `A` の子ではない。`A` の直接の子の組は見出し `B` の 1 件 (識別子ではない) で、`A` は対応しない。`S:1↔1` (手順 4b)、`1→1 U`、`2→2 U`、`3→3 U`、`-0`、`+0` |
| AL-36 | 明示アンカーが異なる見出しは、子のまとまりがあっても対応しない | `A:a H2:X P:c1 P:c2` | `A:b H2:X2 P:c1 P:c2` | 見出しは `-1`、`+1`。アンカーのブロックはアンカーが異なるため組にしない (`-0`、`+0`)。`2→2 U`、`3→3 U` |
| AL-37 | 手順 5-6 の組は `moved` にならない | AL-08、AL-17、AL-24 | — | 手順 5-6 で作った組に `M` が付かない |
| AL-38 | 1 対 1 の不変条件 (性質テスト) | 乱数 (シード固定) で作ったブロック列と、その挿入・削除・入れ替え・編集 | — | どの旧・新インデックスも組に 1 回まで、`U` の組は種別と全行が一致、明示アンカーが異なる組がない、曖昧な候補が組に使われていない、見出しの組とセクションの対応が一致する |

### 4.2 ブロック解析と ID (2、3.4) — ID

種類 L、PR 1 (パーサの変更のため)。

| ID | 内容 | 入力 | 期待結果 |
|---|---|---|---|
| ID-01 | 同名の見出しの区別 | `== Setup` / 本文 / `=== Sub` / 本文 / `== Setup` / 本文 / `=== Sub` / 本文 | 2 つ目のセクションの ID が `setup~2/...`、その子が `setup~2/sub/...`。キーの数とブロックの数が一致する |
| ID-02 | 前にある明示アンカーとの衝突を避ける | `[[setup~2]]` + `== A` / `== Setup` / `== Setup` | 生成する番号が `setup~3` になる |
| ID-03 | 後ろにある明示アンカーとの衝突を避ける | `== Setup` / `== Setup` / `[[setup~2]]` + `== A` | 生成する番号が `setup~3` になる (明示アンカーはページ全体から先に集める) |
| ID-04 | 既存の ID が変わらない | 現在の `originals/` の全ファイル | コミット `08aac8e` のマニフェストの ID と、新しいパーサで解析した ID が全ファイルで一致する |
| ID-05 | 解析の時点の重複の検査 | ID の候補を作る処理で衝突を起こす (重複の検査は差し替えない) | 重複を検出し、重複した ID と両方の行番号を返す |
| ID-06 | 待機中のタイトルが 2 つ (2.4.1) | (1) `[source,yaml]` / `.A` / `.B` / `----` / `x` / `----` (2) `.A` / `[source,yaml]` / `.B` / `----` / `x` / `----` (3) `.A` / `[x]` / `== H` | (1) `block_attribute` (`[source,yaml]`)、`block_title` (`.A`)、タイトル `.B` 付きの `code_block` (属性なし) (2) `block_title` (`.A`)、`block_attribute`、`.B` 付きの `code_block` (3) `block_title`、`block_attribute`、`section_header` の順 (行の順) |
| ID-07 | 行が失われない (性質テスト) | 乱数 (シード固定) で、属性行、タイトル行、デリミタ、リスト継続、見出しを混ぜたページ。あわせて現在の `originals/` と `modules/` の全ファイル | 空でない行はどれも、ちょうど 1 つのブロックに入る。ブロックの並びは開始行の順 |
| ID-08 | 空になる slug | `== ???` / 本文 / `== !!!` / 本文 | `_empty/section_header/0`、`_empty/prose/0`、`_empty~2/section_header/0`、`_empty~2/prose/0` |
| ID-09 | 変えない動作の固定 (2.4.1、3.2、3.4) | 1 ページに次を並べる: `include::a.adoc[]` の行、`image::x.png[]` の行、`fd10:0:2::1` を含む本文の行、`- x` / `- y`、`* a` / `** b`、`== X [[x]]`、`[[a]]` / 空行 / `== Y`、`== A` / `==== B`、`.Expected output` / `[source,bash]` / `----` / `ls` / `----`、`[[c]]` / `[source,yaml]` / `----` / `k: v` / `----` | 前の 3 つは `list_item`。`- x` / `- y` は 1 つの `prose`。`* a` と `** b` は 2 つの `list_item`。`== X [[x]]` の ID は `x-x/...` (行の中のアンカーは使わない)。`== Y` は `a/...`、アンカーのブロックは前のセクションの ID。`==== B` は `a/b/...`。出力例のコードブロックの行は `[source,bash]`、`.Expected output`、`----` の順で、開始行はタイトルの行。`[[c]]` は単独の `block_attribute` で、コードブロックの属性は `[source,yaml]` だけ |

### 4.3 合成 (5.6) — CO

すべて種類 C、PR 1 (check と status が使うため)。

**入力**: 英語の旧版と新版は 4.1 の表記 (文書見出しなし) で与え、対応づけは実際に計算する。英日の照合 (5.3) の結果は、構造で直接与える: 旧ブロックごとの JA ブロック (なければ訳なし)、統合 (統合先の JA ブロック、構成員の旧ブロック、分割できるかと分割した部分)、JA にだけあるアンカー、状態。照合の結果が実際の AsciiDoc から作れることは、既存の照合のテストと CK・TR の E2E で確かめる。曖昧な候補を扱うケースでは、合成の前に、対応づけが曖昧な候補を返したことも確かめる。

**日本語の表記**: `訳:a` は英語 `a` に対応する JA ブロック。`{a,b}→j` は旧 `a`、`b` が JA ブロック `j` に統合されていること (分割できるときは `分割可`)。`[[q]]` は JA にだけあるアンカー。状態は、書いていなければ `synced`。

| ID | 内容 | 旧 EN / 照合の結果 / 状態 | 新 EN | 期待結果 |
|---|---|---|---|---|
| CO-01 | JA にだけあるアンカーが移動する | `H2:S1 P:a H2:S2 P:b` / `訳:a` に `[[q]]` | `H2:S1 H2:S2 P:b P:a` | 新 `3` (`a`) に `訳:a` と `[[q]]` が付く |
| CO-02 | 分割できる統合段落 | `P:a P:b P:c` / `{a,b}→j` (分割可、部分 `ja`、`jb`) | `P:b P:a P:c` | 新 `0` に `jb`、新 `1` に `ja`。`HOLD` なし |
| CO-03 | 分割できない統合段落、構成員はそのまま | `P:a P:b P:c` / `{a,b}→j` | `P:x P:a P:b P:c` | `j` を 1 回だけ出力する (新 `1` の位置)。`HOLD` なし |
| CO-04 | 分割できない統合段落、まとまりごと移動 | `P:a P:b P:c P:d` / `{a,b}→j` | `P:c P:d P:a P:b` | `a`、`b` はどちらも `UM` だが、連続して同じ順序なので `j` を 1 回だけ出力する。`HOLD` なし |
| CO-05 | 分割できない統合段落、順序が逆 | `P:a P:b` / `{a,b}→j` | `P:b P:a` | `HOLD` (理由: 順序) |
| CO-06 | 分割できない統合段落、構成員の 1 つが変わる | `P:a P:b P:c` / `{a,b}→j` | (1) `P:a P:c` (2) `P:a P:b2 P:c` (3) `P:a P:c P:b` (4) 新は旧と同じで、`b` の状態が `stale` | どれも `HOLD` (内容を二重に出力したり、一緒に削除したりしない) |
| CO-07 | 曖昧な候補、JA がすべて同じ | `P:X P:X` / `訳:X`、`訳:X` | `P:X` | `0→0` を組にし、旧 `1` は `deleted`。`REVIEW` なし |
| CO-08 | 曖昧な候補、JA の本文が異なる | `P:X P:X` / `訳:X1`、`訳:X2` | `P:X` | 組にしない。旧 `0`、`1` は `deleted`、新 `0` は `added`。`REVIEW` 1 件 |
| CO-09 | 曖昧な候補、新の候補が複数 | `P:X P:X P:X` / `訳:X1`、`訳:X2`、`訳:X3` | `P:X P:X` | 組にしない。`REVIEW` 2 件 (新の候補ごと) |
| CO-10 | 曖昧な候補、片方にだけ JA にだけあるアンカー | `P:X P:X` / `訳:X` に `[[q]]`、`訳:X` | `P:X` | `REVIEW` 1 件 |
| CO-11 | 曖昧な候補、保存した状態だけが異なり、監査で同じになる | `P:X P:X` (`X` は URL を含む) / 同じ訳 (どちらも URL がない) / `synced` と `stale` | `P:X` (旧と同じ本文で、URL も同じ) | 監査すると両方 `stale` になるため、CO-07 と同じく組にする。状態を `stale` と `stale` で与えても結果が同じ |
| CO-12 | 曖昧な候補、監査の後も状態が異なる | `P:X P:X` / 同じ訳 / `synced` と `untranslated` (`reason: failed`) | `P:X` | `REVIEW` 1 件 |
| CO-13 | 曖昧な候補、統合が異なる | `P:a P:X P:X P:b` / `{a,X₁}→j0`、`訳:X` (旧 `2`)、`訳:b` | `P:a P:X P:b` | 区間 (`a`、`b` の間) で旧 `X` が 2 つ、新 `X` が 1 つ (隣の根拠は新 `1` に 2 つの相手を示す) で曖昧。旧 `1` は統合され、旧 `2` は統合されていないため `REVIEW` 1 件。旧 `1` が `deleted` になるので、統合 `j0` によりファイルは `HOLD` |
| CO-14 | 曖昧な候補の旧 `X` の訳を `Y` に渡さない | `P:X P:X` / `訳:X1`、`訳:X2` | `P:X P:Y` | 新 `1` (`Y`) は `added` で、参考にする JA がない。新 `0` は `REVIEW` 1 件 |
| CO-15 | JA の余剰 | `P:a` / `訳:a`、どの旧ブロックにも対応しない `訳:z` | `P:a` | `訳:z` を出力しない |
| CO-16 | 訳したコード例の移動 | `H2:S1 C:t/B H2:S2 P:p` / タイトルと `#` コメントを訳したコード例 | `H2:S1 H2:S2 P:p C:t/B` | 新 `3` に、訳したタイトルとコメントの JA が付く |
| CO-17 | `NEW` の位置 | `P:a P:b` / `訳:a` (L1)、`訳:b` (L3) | (1) `P:x P:a P:b` (2) `P:a P:x P:b` (3) `P:b P:x P:a` | (1) `before ja: L1` (2) `after ja: L1` (3) `ja: mapping not available` (前後の組の JA の行が逆順) |
| CO-18 | `NEW` の位置、JA に対応のある組がない | `P:a` / 訳なし (`untranslated`) | `P:a P:x` | `ja: mapping not available` |

統合先と分割の決定 (9.26) は、次のケースを種類 L で確かめる。入力は実際の AsciiDoc で、英日の照合 (5.3) が想定どおりの組を作ったこと (下の「未対応」) を先に確かめる。

| ID | 内容 | 入力 | 期待結果 |
|---|---|---|---|
| CO-19 | 前後どちらにも入り得る未対応ブロック | EN の段落 `a`、`x`、`b` (各 1 行)。JA は `a` の訳と `b` の訳の 2 段落で、どちらも 2 行。`x` は未対応 | `x` は統合済みで、統合先は `b` の JA ブロック (同数なら後ろの隣) |
| CO-20 | 片側だけ条件を満たす列 | EN の段落 `a`、`x`、`y`、`b` (各 1 行)。JA は `a` の訳 (2 行) と `b` の訳 (1 行)。`x`、`y` は未対応 | `x` は `a` に統合済み、`y` は欠落 |
| CO-21 | リスト記号の一致は文字列で比べる | EN の段落 `intro` と `* a` の `list_item`。JA は 1 ブロック 2 行で、2 行目が (1) `* a` の訳 (2) `** a` の訳 | (1) 分割する (2) 分割しない (分割できない統合として返さない) |
| CO-22 | 受け皿を 2 回使わない | EN の段落 `x1`、`a`、`x2` (各 1 行)。JA は `x1` の訳と `a` の訳を空行なしでつないだ 1 ブロック (2 行) だけ。`x1`、`x2` は未対応 | 統合先の決定では、行数の条件 (以上) を満たすため `x1` も `x2` も `a` に統合済み。分割は `x1` と `a` だけを返し、`x2` は返さない (同じ受け皿の行を 2 回使わない。`x2` は 5.6 の分割できない統合になる) |

### 4.4 check (7.2) — CK

種類 E。

| ID | PR | 内容 | 期待結果 |
|---|---|---|---|
| CK-01 | 1 | 受け入れ条件 1 のページ (15 項目の index。旧 `/7` の JA は 2 行で、前後の項目と行が重ならない) を `--dry-run` で | 出力は `OUTDATED topics/list_item/7 (ja: L<a>-<b>)` (`a`、`b` は入力から決まる具体的な行番号)、`NEW topics/list_item/8 (after ja: L<b>)`、`7 blocks kept (IDs shifted)` だけ。`TARGET` 行に 40 文字の SHA。マニフェストと `originals/` がバイト単位で変わらない |
| CK-02 | 1 | 旧 `/7` を編集し、その **前** に 1 項目を挿入したページを `--verbose` で | `OUTDATED` の行に新 ID `/8` と旧 ID `/7` の両方。diff は旧 `/7` の英語と新 `/8` の英語の組。日本語の行番号は旧 `/7` のもの。`NEW` には英語の全文 |
| CK-03 | 1 | ref を SHA に解決した直後に、upstream/main を別のコミットに進める (`_run_cli` で差し替え) | ページの一覧、英語、nav.adoc を、最初に解決した SHA から読む。`TARGET` もその SHA |
| CK-04 | 1 | `git_ls_tree` が失敗する (使う側で差し替え) | エラー終了。`DELETED PAGE` を出さない。ファイルが変わらない |
| CK-05 | 1 | upstream でページを追加・削除 | `NEW PAGE` と `DELETED PAGE` |
| CK-06 | 1 | 空行だけの変更 | `layout only` |
| CK-07 | 1 | 入れ替えと見出しの変更 | `MOVED` と `RENAMED` |
| CK-08 | 1 | 曖昧な候補 (同じ英語に異なる手訳) と保留 (現行の照合が統合する段落の構成員の入れ替え)。実際の AsciiDoc で作り、照合の中間結果 (統合先と構成員) を先に確かめる | `REVIEW` と `HOLD` |
| CK-09 | 1 | version 1 のマニフェストで `--dry-run` と `sync-status.py` | マニフェストと `originals/` がバイト単位で変わらない |
| CK-10 | 1 | 旧実装の check が書いた状態 (`outdated`、`removed`、スナップショットにある ID の `new` で、訳がないもの・属性参照が欠けた訳・どちらでもないもの、スナップショットにない ID の `new`) で `--dry-run` | `outdated` / `removed` は同期済みとして読む。スナップショットにある ID の `new` は、監査し直して `UNTRANSLATED` / `STALE` / `UNTRANSLATED (legacy new)`。スナップショットにない ID は無視する。マニフェストと `originals/` がバイト単位で変わらない。PR 1 だけのケース (PR 2 では MG-03) |
| CK-11 | 1 | CK-01 と同じ初期状態 (複製) で、非 dry-run の check | 報告は CK-01 と同じ (新しい対応づけ)。マニフェストへの書き込みは PR 1 の前の実装と同じ (その実装が同じ入力で書くマニフェストを、テストに期待値として固定する)。PR 1 だけのケース (PR 2 では CK-20) |
| CK-20 | 2 | 非 dry-run で、訳漏れ 1 件と、upstream での編集 1 件 | マニフェストに書くのは `untranslated` (`reason: missing`) だけ。編集したブロックの状態、ID、ハッシュ、`upstream_commit`、スナップショットは変わらない (既存の `test_new_block_not_downgraded_to_outdated` を置き換える) |
| CK-21 | 2 | CK-20 の後にもう一度 check | 英語の変化の報告は同じ。`MISSING` は `UNTRANSLATED` になる。マニフェストは変わらない |
| CK-22 | 2 | マニフェストだけ対象版、スナップショットは前の版 (確定処理の中断)。マニフェストの `upstream_commit` は check の対象 SHA と異なる | `REPAIRED` を出し、`upstream_commit` の内容でスナップショットを書く (対象 SHA の内容ではない)。`--dry-run` と `sync-status.py` では書かずに、メモリ上の内容で報告する |
| CK-23 | 2 | 空行だけが変わったページで CK-22 と同じ状態 | 全文の比較で検出して直す |
| CK-24 | 2 | 整合性の復旧の分岐 | (1) `upstream_commit` を読めず、キーとハッシュがスナップショットと一致: `WARNING` を出して続ける (2) 読めず、一致しない: エラー (3) 読めるが、その内容ともスナップショットとも一致しない: エラー。(2) と (3) では、そのファイルの監査と書き込みに進まない |
| CK-25 | 2 | CO-11 の状態 (曖昧な候補の保存した状態が `synced` と `stale`) で、非 dry-run の check を 2 回 | 1 回目で `stale` を保存する。2 回とも英語の変化の報告が同じで、2 回目はマニフェストを変えない |

### 4.5 status (7.5) — ST

種類 E、PR 1。PR 1 ではディスク上のマニフェストは version 1 なので、未訳は version 1 の `new` と実際の訳漏れで作る。

| ID | 内容 | 期待結果 |
|---|---|---|
| ST-01 | 並べ替えだけ / 空行だけ / 削除だけのページ | どれも「要反映」で `0 to translate` |
| ST-02 | 同じページに upstream での編集と、訳漏れのブロック (version 1 の `new`) | 「要反映」と「未訳あり」の両方に出る |
| ST-03 | upstream で削除されたページ | 「upstream で削除」に出る |
| ST-04 | nav.adoc に表示テキストのない xref を追加 | `0 to translate: xref without label` |
| ST-05 | 実行の前後 | マニフェストと `originals/` がバイト単位で変わらない |
| ST-06 | 属性参照が欠けた訳だけがあるページ | 「未訳あり」に `stale` として出る |
| ST-07 | 集計と見出し | 対象 SHA を表示する。同期済み、未管理 (マニフェストにない upstream のページ) の件数が入力と合う |
| ST-08 | `git_ls_tree` が失敗する | エラー終了 |

### 4.6 mark (7.3) — MK

PR 2。

| ID | 種類 | 内容 | 期待結果 |
|---|---|---|---|
| MK-01 | E | 旧ブロックごとに異なる `synced_at` を入れておき、AL-04 の変化 (`A B C → B C`) を日本語に反映してから mark | 新 `/0` のハッシュと `synced_at` は旧 `/1` のもの、新 `/1` は旧 `/2` のもの。キー `/2` だけがなくなる |
| MK-02 | E | AL-07 の変化を日本語に反映してから mark | 保持した項目は `synced_at` を引き継ぐ。`edited` / `added` は固定した時刻。`blocks` のキーとハッシュが新しいスナップショットと一致する |
| MK-03 | E | 並べ替えだけのページ | スナップショットと `upstream_commit` が進む |
| MK-04 | E | 日本語に訳がないブロック (一度も同期していない) と、属性参照が欠けたブロック (前は `synced`) がある | `untranslated` (`reason: missing`、`synced_at` は `null`) と `stale` (`synced_at` は組になった旧ブロックの値) |
| MK-05 | E | `--blocks` を渡す | 引数のエラー |
| MK-06 | E | ref を SHA に解決した直後に upstream/main を進める | 最初に解決した SHA の英語でマークし、`upstream_commit` もその SHA |
| MK-07 | E | `after_manifest_write` で中断 | 次の check か mark が整合性の復旧でスナップショットを書く |
| MK-08 | L | 辞書を作るときにキー数がブロック数と異なる (差し替えで起こす) | エラー。マニフェストを書かない |
| MK-09 | E | プログレスファイルにそのファイルの復旧エラーがある状態で mark | `mark_confirmed` (対象 SHA と日本語のハッシュ) を記録する |
| MK-10 | L | 内部の確定処理に、翻訳の前に決めた組 (曖昧な候補を順に組にしたもの) と記録した時刻を渡す | 組で `unchanged` かつ状態が同じブロックは `synced_at` を引き継ぐ。新たに `synced` になったブロックは記録した時刻。`stale` / `untranslated` は組になった旧ブロックの値 (なければ `null`) |
| MK-11 | E | MK-10 と同じページを手動の mark で | 曖昧な候補は組にしないため、その新ブロックは現在時刻 (引き継がない) |
| MK-12 | E | `--dry-run` | マニフェスト、スナップショット、プログレスファイル (`mark_confirmed` を含む) が変わらない |

### 4.7 translate (7.4) — TR

PR 2。

| ID | 種類 | 内容 | 期待結果 |
|---|---|---|---|
| TR-01 | E | 受け入れ条件 1: CK-01 のページ。旧 `/8`-`/14` の JA に手直し (例: 語尾の変更) を入れておく | 訳したブロックは 2 つ。更新のプロンプトの旧英語と日本語は旧 `/7` のもの。新 `/9`-`/15` の JA は手直しを含めて行単位で一致する。マニフェストは新しいスナップショットと一致し、保持した項目の `synced_at` は前の値のまま。出力をテストのリポジトリでコミットし、別の `--branch` で同じ SHA を指定してもう一度実行すると、訳すブロックは 0 |
| TR-02 | L | 扱いの表 (7.4 ステップ 8c) の 8 行と、`edited`×`synced` で旧 JA が旧英語の訳として妥当でない場合 | `unchanged`×`synced` は保持、`unchanged`×`stale` は訳し直し、`unchanged`×`untranslated` は新規翻訳、`edited`×`synced` は更新 (JA が妥当でなければ英語から訳す)、`edited`×`stale` は更新 (属性参照と URL の指示つき)、`edited`×`untranslated` は新規翻訳、`added` は新規翻訳、`deleted` は出力なし |
| TR-03 | E | 新規ページで英語のまま残った失敗ブロックが、upstream で編集される | 新規翻訳のプロンプトで訳す。英語のまま残った文を「現在の日本語訳」として渡さない |
| TR-04 | E | `HOLD` のページ | 日本語、マニフェスト、スナップショットがバイト単位で変わらない。`HOLD` と表示。プログレスファイルが残る |
| TR-05 | E | 監査の差分がない (JA に欠落がない) ページで、upstream が 2 ブロックを編集し、1 つの API 呼び出しが失敗 | `INCOMPLETE`。日本語、マニフェスト、スナップショットが変わらない。成功した 1 ブロックがプログレスファイルのキャッシュにある。プログレスファイルが残る (既存の `test_failed_block_stays_pending_and_resume_retries_it` を置き換える) |
| TR-06 | E | 受け入れ条件 2: 挿入と並べ替えのあるページで 1 ブロックだけ失敗させる。1 回目の直後の状態を記録し、upstream/main を進めてから `--resume` | 1 回目の直後: 日本語、マニフェスト、スナップショットが前のまま。再開: `NOTE` を出し、記録した SHA で続ける。成功していたブロックのプロンプトは再び送らない。失敗したブロックだけ送る。最後の日本語の順序と本文、スナップショット、`upstream_commit` は記録した SHA のもの。プログレスファイルが消える |
| TR-07 | E | `--resume` で別の `paths` か `--upstream-ref` を渡す | エラー |
| TR-08 | E | main から `--resume` | 記録したブランチに切り替え、記録したモデルと thinking level で送る (偽物の記録で確かめる。既存の `TestResumeLoadsBranchManifest` を新しい形式にする) |
| TR-09 | E | `--resume` でモデルだけを変える / thinking level だけを変える | どちらも `NOTE` を出し、全ての対象がキャッシュに当たらない |
| TR-10 | E | 新規ページで 1 ブロック失敗 | 英語のまま書き出し、`untranslated` (`reason: failed`) で登録する。同じ起動では訳し直さない。次の `--resume` で失敗したブロックだけを訳す (既存の `test_new_file_failed_block_stays_new` を置き換える) |
| TR-11 | E | upstream にページが追加され、同じパスにマニフェストにない日本語ファイルがある | 上書きしない。`UNTRACKED` と表示 |
| TR-12 | E | nav.adoc だけが変わる (表示テキストのない xref の追加) | ページの処理は 0 回。nav.adoc の書き込みは 1 回。訳すブロックは 0。nav.adoc を確定する |
| TR-13 | E | マニフェストで管理する nav.adoc で、同じ参照先の表示テキストが、空から文字列、文字列から別の文字列、文字列から空に変わる。同じ参照先が 2 回現れ、1 回だけが変わる場合も | 前の 2 つは訳し直し、最後は空にする。2 回現れる参照先では、変わった方だけを訳し直す |
| TR-14 | E | nav の表示テキストの翻訳が失敗 | nav.adoc を書き換えない。`--resume` で訳す |
| TR-15 | E | 新規モジュール | nav.adoc の書き込みは 1 回 (ステップ 9)。`antora.yml` に追加 |
| TR-16 | E | 別のブロックの変更でページを処理させ、保持するブロックに「名前空間」と全角括弧、保持する見出しに用語集と異なる手訳、見出しが変わったセクションのリスト項目に訳したコードを置く | どれも変わらない。見出しは `TERMCHECK ... (heading)`。今回訳したブロックには用語の修正と書式整形が当たる |
| TR-17 | E | 今回訳したブロックが、保持したブロックと同じ訳になる (重複の判定の対象になる長さで、英語は異なる) | 今回訳した方だけを訳し直す |
| TR-18 | E | TR-17 で、重複の訳し直しが失敗 | `INCOMPLETE`。日本語、マニフェスト、スナップショットが変わらない |
| TR-19 | E | 別のブロックの変更でページを処理させ、保持する見出しが、別の見出しの用語集の訳と同じ | `WARNING ... heading may belong to another section (review needed)` だけ。見出しは変わらない。AI を呼ばない |
| TR-20 | E | `INCOMPLETE` と `HOLD` のページに、日本語のアドモニションキーワードと重複した見出しを置く (同じ実行で別のページを処理し、ステップ 11 を動かす) | 2 つのページはバイト単位で変わらない |
| TR-21 | E | 別のページの変更で実行し、今回処理しないページに日本語のアドモニションキーワード | ステップ 11 で英語に戻す。内容が変わったら setext の補完も行う |
| TR-22 | E | ページの変化がなく、画像だけが upstream で変わる | 同期する。`No changes found` で終わらない |
| TR-23 | E | `antora.yml` だけが変わる | 同期する。`No changes found` で終わらない |
| TR-24 | E | 通常の同期で `_JA_GENERATED_ASSETS` | 削除しない (`WARNING` なし) |
| TR-25 | E | `appendix` モジュールが upstream から削除される | `_JA_GENERATED_ASSETS` を残し、`WARNING` を出す |
| TR-26 | E | ツリーにある画像の取得 (`git_show_binary`) が失敗する (使う側で差し替え) | 削除せずにエラー |
| TR-27 | E | `git_ls_tree` が失敗する | 何も削除せずにエラー終了 |
| TR-28 | E | upstream で削除されたページの日本語ファイルが既にない | マニフェストとスナップショットを片付ける |
| TR-29 | E | `antora-playbook.yml` の変更 | 範囲を指定しない実行だけで同期する。`--resume` は記録した `full_run` に従う |
| TR-30 | E | 範囲を指定した実行で失敗させ、引数なしの `--resume`。範囲外にも upstream で変わったページと、進めた ref にだけある新規ページを置く | 範囲外のページの日本語、状態、スナップショットが変わらない。新規ページを作らない |
| TR-31 | L | キャッシュのキー | 1 つのブロックの入力 (組になった旧英語、新英語、参考にした JA、前後の JA、セクション名、新 ID、パス) を 1 つずつ変えると、そのブロックのキーだけが変わる。プロンプトの指示部分 (用語集を含む)、対象 SHA、モデル、thinking level を変えると全てのキーが変わる。本文、タイトル、コメント、重複の訳し直しのキーが互いに異なる |
| TR-32 | E | `INCOMPLETE` の後、再開の前に日本語を手で直す | `NOTE` を出す。直した JA を入力に使うブロックだけがキャッシュに当たらない |
| TR-33 | E | バッチの応答を解析できず、ブロックごとの呼び出しで成功 (`_ScriptedAI`) | 確定する |
| TR-34 | E | バッチもブロックごとの呼び出しも解析できない | `INCOMPLETE`。ファイルが変わらない |
| TR-35 | E | 訳し直しても属性参照が欠けたまま | `WARNING ... still stale (review needed)`。マニフェストは `stale` のまま (`synced` にしない) |
| TR-36 | E | コードブロックのタイトルの翻訳だけが失敗 | `INCOMPLETE` |
| TR-37 | E | 変化がまったくない | `No changes found. Nothing to translate.`、訳すブロックは 0 |
| TR-38 | E | 解析の時点で ID が重複するページ (ID の候補を作る処理で衝突を起こす) | `HOLD`。重複した行を報告する。日本語、マニフェスト、スナップショットが変わらない |
| TR-39 | E | 英語の変化も未訳もなく、JA の余剰だけがあるページ | 処理しない (書き込みが 0 回。訳すブロックは 0) |
| TR-40 | E | `untranslated` のブロックと `stale` のブロックが、upstream の並べ替えで移動する | 移動先で、前者は英語から訳し、後者は現在の訳をもとに訳し直す。ほかのブロックの訳と取り違えない |
| TR-41 | E | `--dry-run` | ブランチ、プログレスファイル、日本語、マニフェスト、スナップショットを作らない・変えない |
| TR-42 | E | `untranslated` (`reason: failed` / `missing`) のブロックを訳し直して成功 | `synced` になり、`reason` が残らない |
| TR-43 | E | 用語の修正で `期待される出力:` が `出力例:` (短い行) になり、直後に `----` がある、今回訳したブロック | setext の補完で `[source,text]` が入る (既存の `test_expected_output_label_becomes_output_example_without_a_heading` から、今回訳したブロックの場合として分ける) |

### 4.8 現行からの動作の変更 — BC

仕様書で「変更: 現行は …」と書いた動作を確かめる。パーサの変更は ID-06、ID-08、マニフェストとプログレスファイルの原子的な書き込みは RC-16 で確かめる。PR の列の「補助」は、PR 2 の後の補助ツールの PR (仕様書 11 の PR の分け方) を指す。

| ID | PR | 種類 | 内容 | 期待結果 |
|---|---|---|---|---|
| BC-01 | 1 | E | `modules/foo` と `modules/foobar` があるリポジトリで、check と status に `modules/foo`、`./modules/foo/`、`modules/foo` の絶対パスを渡す | どれも `modules/foo` の配下だけを扱い、3 つの結果が同じ |
| BC-02 | 2 | E | BC-01 と同じことを init、mark、translate (`--dry-run`) で。init には絶対パスでファイルを渡す | `modules/foobar` を扱わない。init は絶対パスのファイルも登録する (スキップしない) |
| BC-03 | 1 | L | ファイルの収集に `modules/foo modules/foo/pages/a.adoc no/such/path` を渡す | `a.adoc` は 1 回だけ、最初に現れた位置に並ぶ。存在しないパスは標準エラーに警告し、ほかは集める |
| BC-04 | 1 | E | upstream に `modules/foo/attachments/x.adoc` と `modules/foo/images/pages/y.adoc` を加える | check と status は、どちらもページとして扱わない (`NEW PAGE` にしない) |
| BC-05 | 1 | E | check の `--fetch` で fetch を失敗させる | `Fetching <remote>...` の後、Git の標準エラーの内容を含めて終了コード 1 で終わる。Python のトレースバックを出さない。マニフェストは変わらない |
| BC-06 | 2 | L | translate の前提の確認で、remote の一覧、作業ツリーがクリーンかどうか、現在のブランチを調べる Git コマンドを 1 つずつ失敗させる | どれも Git のエラーとして終わる (「remote がない」「uncommitted changes」とは表示しない)。ブランチを作らない |
| BC-07 | 1 | E | マニフェストを (1) JSON として読めない内容 (2) `files` がない (3) `files` が配列、にして check と status を実行 | ファイル名と理由を表示して終了コード 1。トレースバックを出さない |
| BC-08 | 2 | E | 引数の組み合わせ: mark の `--all` と `paths`、translate の `--resume` と `--branch`、`--resume` と `--dry-run` | どれも引数の誤り (終了コード 2)。ブランチを切り替えず、ファイルを書かない |
| BC-09 | 2 | E | mark の範囲に、マニフェストにあって日本語ファイルがないページと、通常のページを入れる | 前者は `ERROR <file> (JA file not found)` でマークしない。後者はマークする。終了コード 1 |
| BC-10 | 2 | E | ブロックの削除を含むページを mark | `REMOVED` の数は `blocks synced` に入らず、`<n> blocks removed` として別に出る |
| BC-11 | 2 | E | upstream に新規モジュール `modules/new` (ページ 2 つ) を加え、translate に `modules/new/pages/a.adoc` だけを渡す | `Error: modules/new is a new module; pass modules/new to create it` で終わる。`modules/new` を渡すと、モジュール、nav、2 ページを作る |
| BC-12 | 2 | E | translate の範囲に、マニフェストにあって日本語ファイルがないページを入れる | `ERROR <file> (JA file not found)`、失敗として数え、プログレスファイルが残る。終了コード 1 |
| BC-13 | 2 | E | translate の終わり方を 4 通り: 全部成功 / `INCOMPLETE` が残る / `HOLD` が残る / 復旧エラーが残る | 終了コードは 0 / 1 / 1 / 1。check が英語の変化を見つけた場合と status が未訳を見つけた場合は 0 |
| BC-14 | 2 | E | 1 回の translate で、本文の更新 1、コードのコメントだけの訳 1、用語集の見出し 1、重複の訳し直し 1、画像の追加 1、添付の更新 1、nav の更新、antora.yml の更新 | 集計は `2 blocks translated` (本文の更新と用語集の見出し)、`1 code block comments translated`、`1 images copied`、`1 attachments updated`、`1 nav files updated`、`antora.yml updated`。0 の項目は出ない |
| BC-15 | 2 | L | AI の応答が (1) JSON として読めない (2) `candidates` が空 (3) `parts` が空 (4) 訳が空白だけ | どれも例外で止まらず、その呼び出しの失敗になる。再試行しない (`_ScriptedAI` の呼び出し回数が 1) |
| BC-16 | 2 | L | レート制限のヘッダーが、1 回目の応答になく、2 回目の応答で RPM と TPM の上限が両方わかる | バッチサイズを 2 回目の応答で計算する |
| BC-17 | 2 | L | 3 回とも失敗する呼び出し | 3 回目の失敗の後に待たない (待ちの関数の呼び出しは 2 回)。`Failed after 3 attempts` |
| BC-18 | 2 | L | 超過数 (JA − EN) が 1 で、重複したセクションが子セクションを 1 つ持つ | そのセクションを除去しない (除去すると 2 つの見出しが消えて上限を超える)。未解決の警告を出す |
| BC-19 | 2 | E | 今回訳す `document_header` に重複した属性があり、本文の途中に同じ名前の `attribute_entry` がある。同じ実行で処理しないページにも重複した属性を置く | 文書ヘッダーの中の重複だけを除く。本文の `attribute_entry` は残る。処理しないページはバイト単位で変わらない |
| BC-20 | 2 | E | 日本語の見出しに既存のアンカー `[[a]]` があり、それを使う参照が 2 つある。別の参照の修復で、同じ見出しに ID が必要になる | 既存の `[[a]]` を置き換えない。2 つの参照は切れない |
| BC-21 | 2 | E | upstream の `antora.yml` で `nav` は同じで `title` (または `version`) だけが変わる | 日本語の `antora.yml` の `title` (`version`) が更新され、`name` は変わらない。`antora.yml updated` |
| BC-22 | 2 | E | 範囲を指定しない translate で、(1) 対象版に `antora-playbook.yml` がない (2) 日本語の `antora.yml` の `name` を読めない | どちらも `WARNING` を出し、`antora-playbook.yml` を書かない |
| BC-23 | 2 | E | `--resume` で、プログレスファイルが (1) JSON として読めない (2) `branch` がない (3) 旧形式 (`completed_files` がある) (4) 空のオブジェクト | (1) (2) ファイル名と理由を表示して終了コード 1 (3) 旧形式のエラーメッセージ (4) `Progress file not found` と同じ扱い。どれもブランチを切り替えない |
| BC-24 | 補助 | E | 検査ツールの終了コード: `check-code.py` と `check-terms.py` で `--changed` の Git を失敗させる / 対象の `.adoc` がない。`validate-structure.py` でマニフェストがない。`find-duplicates.py` に存在しない `--base` / 作業ツリーにないパスを渡す。それぞれ、問題がある入力とない入力も | 検査を始められない場合は終了コード 2 で、Git の失敗は Git の標準エラーを含めて表示する (トレースバックを出さない)。問題が見つかれば 1、なければ 0 |
| BC-25 | 補助 | E | `validate-structure.py`: (1) `./modules/x` と絶対パスでの指定 (2) 存在しないパス (3) スナップショットか日本語ファイルがない管理対象ファイル (4) 見出しの直前に JA にだけあるアンカー (5) タイトルを訳したコードブロック | (1) `modules/x` と同じ結果 (2) `Error: <path> not found`、終了コード 2 (3) `not checked (...)` と表示して集計に数え、`--strict` で終了コード 1 (4) (5) 違反にならない。種別の数の違反の区間名は日本語の slug |
| BC-26 | 補助 | L | `check-diagrams.py`: `----` のブロックの中の罫線図に `....` の行がある | その行も図の行として扱い、枠の検出と行番号がずれない |
| BC-27 | 補助 | L | `find-duplicates.py`: `----` のブロックの中に `....` の行があり、ブロックの後に重複した追加行がある。開始デリミタの行末に空白がある (`---- `) | ブロックの中の行は比べず、ブロックの後の重複を報告する |
| BC-28 | 補助 | L | `add-jp-lat-spaces.py`: `API・CLI`、`「サイズ」(説明)`、`_(デフォルト)_`、`foo(bar)` | 前の 3 つは変わらない。`foo(bar)` は `foo (bar)`。2 回当てても同じ |
| BC-29 | 補助 | L | `convert-fullwidth-parens.py`: バッククォートの中と外の `（` `）` | 中は変わらず、外だけ半角になる |
| BC-30 | 2 | L | `format_text`: 訳したブロックだけを整形する。CRLF の行を含むブロック、デリミタで始まるブロックを含む | ファイル全体を `format_file` で整形した結果の、そのブロックの部分と同じ。各行の改行コードが変わらない |

### 4.9 中断と復旧 (9.16) — RC

すべて種類 E、PR 2。中断ありの実行と中断なしの実行を、複製した同じ初期状態から行い、最後の状態 (日本語、マニフェスト、スナップショットのバイト列) を比べる。時計は、中断ありの実行の再開時に翌日の時刻を返す。復旧だけを行うケースでは、訳すブロックが 0 であることも確かめる。失敗・保留・エラーがあればプログレスファイルが残り、解消すれば消えることも確かめる。

| ID | 内容 | 期待結果 |
|---|---|---|
| RC-01 | 既存ページで `after_ja_write` に中断して `--resume` | 確定処理だけを行う。訳すブロックは 0。中断なしと同じ状態 (`synced_at` は記録した時刻) |
| RC-02 | 既存ページで `after_manifest_write` | 復旧が整合性の復旧の後に `finalized` を記録する。訳すブロックは 0。中断なしと同じ状態 |
| RC-03 | 既存ページで `after_snapshot_write` | `finalized` を記録するだけ。訳すブロックは 0。中断なしと同じ状態 |
| RC-04 | 既存ページで `before_finalized_record` | `finalized` を記録するだけ。訳すブロックは 0 |
| RC-05 | 新規ページで `after_writing_record` (日本語ファイルはまだない) | キャッシュから処理し直す。訳すブロックは 0 |
| RC-06 | 新規ページで `after_ja_write` (1 ブロック失敗あり) | 旧側を空として確定する。失敗ブロックは `untranslated` (`reason: failed`) |
| RC-07 | 新規ページで `before_finalized_record` | 登録し直さない |
| RC-08 | `writing` のファイルの日本語を別の内容 (日本語のアドモニションキーワードを含む) に書き換えてから `--resume` | `ERROR` を記録し、プログレスファイルを残す。ステップ 11 もこのファイルを書き換えない。手動の mark をせずにもう一度 `--resume` してもエラーのまま。手動の mark の後の `--resume` で解消し、プログレスファイルが消える |
| RC-09 | RC-08 で、`mark_confirmed` の SHA か日本語のハッシュが現在と異なる | エラーのまま |
| RC-10 | 最初から `upstream_commit` が対象 SHA のページ (未訳の訳し直し) で、`writing` の日本語が別の内容になる。手動の mark はしない | エラーのまま (スナップショットと整合していても解消しない) |
| RC-11 | `writing` のファイルの日本語を処理前に戻してから `--resume` | 処理し直す。訳すブロックは 0 (キャッシュ) |
| RC-12 | 監査より先に復旧すること: `A B → B` のページで `after_ja_write` (旧マニフェスト、旧スナップショット、新しい日本語が並ぶ状態) | 再開時に、最初の監査より前に確定する (呼び出しの順を記録して確かめる)。新 `/0` を誤って `untranslated` にしない。`after_manifest_write` でも同じ |
| RC-13 | 手動の mark が `after_manifest_write` で中断 (空行だけが変わったページ) | 次の check が全文の比較で検出し、スナップショットを書いてから監査する (呼び出しの順を記録して確かめる) |
| RC-14 | ページの削除で `after_snapshot_delete`。次の実行では、対象 SHA の一覧は成功し、マニフェストに記録した旧コミットの読み取りだけが失敗する | 削除をやり直し、エントリを取り除く。止まらない |
| RC-15 | nav.adoc を書き出した直後 (`after_ja_write`) に中断 | 確定処理だけを行う。表示テキストを訳し直さない |
| RC-16 | マニフェストとプログレスファイルの原子的な書き込みで、置き換え (`os.replace`) を失敗させる | 元のファイルが完全な JSON として読める |

### 4.10 version 1 からの移行 (6.4.1) — MG

PR 2。

| ID | 種類 | 内容 | 期待結果 |
|---|---|---|---|
| MG-01 | E | すべて `synced` の version 1 | 次に書くときに `version: 2`。`synced_at` を引き継ぐ。読むだけの実行 (`--dry-run`、status) では書かない |
| MG-02 | L | `new` のブロックで、訳がない / 属性参照が欠けている | `untranslated` (`reason: missing`) / `stale` |
| MG-03 | L | `outdated` か `removed` がある | エラー (`git checkout main -- tools/translation/manifest.json` を案内) |
| MG-04 | L | 訳があり古くもない `new` | エラー。ブロックの ID と行を表示 |
| MG-05 | L | スナップショットとの不一致 (余分なキー / 足りないキー / ハッシュだけが異なる) を 1 つずつ | どれもエラー |
| MG-06 | E | 複数のファイルのうち、後ろのファイルだけが移行できない | エラー。マニフェストを version 2 で書かない (一部だけ書かない) |
| MG-07 | L | マニフェストがない状態で読む | 新しいマニフェストは version 2 |

## 5. 既存のテストへの影響

### 5.1 PR 1

既存のテストの期待値は変えない (PR 1 は書き込みを変えず、check の報告のラベルと書式も変えない。たとえば `test_missing_block_detected_and_marked_new` の `MISSING   intro/prose/1` と、`new` の保存はそのまま通る)。

合成のために `classify_unmatched_en_blocks` が統合先も返すようにする (5.6) が、既存の戻り値 (2 つの値) を返す関数は残し、統合先を返す関数を別に加える。`TestClassifyUnmatched` (`test_lib.py` の `test_blank_line_removed_merge_is_absorbed`、`test_two_merges_with_adjacent_unmatched_blocks`、`test_long_unrelated_ja_paragraph_does_not_absorb_list`、`test_real_missing_list_items`) と、`TestGapAlignment` が使う `find_missing_idx` を変えないため。

### 5.2 PR 2

| テスト | 変更 |
|---|---|
| `test_sync_e2e.py` `TestSyncInitCoverage.test_missing_block_registered_as_new` | `new` を `untranslated` (`reason: missing`) に |
| `test_sync_e2e.py` `TestSyncCheckCoverage.test_missing_block_detected_and_marked_new` | 同上。出力の `MISSING` は変えない |
| `test_sync_e2e.py` `TestSyncCheckCoverage.test_new_block_not_downgraded_to_outdated` | CK-20 に置き換える (`outdated` を書かない) |
| `test_sync_e2e.py` `TestSyncTranslateMain.test_failed_block_stays_pending_and_resume_retries_it` | TR-05 に置き換える (日本語を書き換えない。`completed_files` ではなく `files.<path>.stage`。`_setup_gap` の初期状態は、インライン check が `untranslated` を保存するため「マニフェストが変わらない」と両立しない) |
| `test_sync_e2e.py` `TestSyncTranslateMain.test_new_file_failed_block_stays_new` | TR-10 に置き換える (`untranslated`、`reason: failed`) |
| `test_sync_fixes.py` `TestResumeLoadsBranchManifest` | プログレスファイルを新しい形式 (`branch`、`model`、`thinking_level`、`target_sha`、`paths`、`full_run`、`files`) に |
| `test_sync_fixes.py` `TestStaleRefs.test_audit_marks_only_synced_stale_blocks_new` | `new` を `stale` に |
| `test_sync_fixes.py` `TestSyncTranslateFixes.test_expected_output_label_becomes_output_example_without_a_heading` | 入力では `Expected output:` が保持するブロックなので、手訳の `期待される出力:` が変わらないことを確かめる。今回訳したラベルの setext の補完は TR-43 に分ける |
| `test_sync_fixes.py` `TestSyncTranslateFixes.test_code_block_dropped_by_hand_is_not_paired_with_its_neighbour` | 出力の `1 blocks not found in JA -> new` を、`MISSING` の報告と `untranslated` (`reason: missing`) の確認に変える。コード A を戻すことと B が 1 回だけであることの確認は残す |
| `test_lib.py` `TestManifest.test_load_nonexistent` | `version` を 2 に (MG-07) |
| `test_lib.py` `TestManifest.test_save_and_load`、`test_save_format` | 入力を正しい version 2 のマニフェスト (スナップショットつき) にする。ソート、インデント、末尾の改行の確認は残す。version 1 の読み替えは MG で確かめる |
| `test_lib.py` `TestManifest.test_update_block_status_outdated` | `outdated` は書かないため、`stale` での更新に置き換える |
| `test_lib.py` `TestCoverageRegistration` の 2 件 (`..._registers_missing_as_new`、`..._flips_synced_to_new`) | `untranslated` に |
| `test_lib.py` `TestSyncMarkScope.test_only_listed_files_are_marked` | 確定処理 (`finalize_file`) は対象版の英語と実際の日本語を監査するため、対象と対象外のファイルについて、日本語ファイルとスナップショットを用意する。対象外のファイルの状態、`upstream_commit`、スナップショットが変わらないことを確かめる |
| `test_lib.py` `TestProcessFileCoverage.test_new_status_block_is_retranslated_even_if_english_remains` | 状態を `untranslated` (`reason: failed`) に |
| `test_lib.py` `TestSyncedHeaderValidation.test_retranslation_fallback_on_ai_failure`、`TestSyncedPathRetranslationFlow` の 4 件、`TestGlossaryPreemptsSyncedPath` の 3 件 | これらは関数を直接呼ぶテストや、テストの中に旧実装の分岐を書き直したテストで、実際のページの処理を通らない。取り違えの検出、見出しレベルの補正、用語集の関数の正しい動作を確かめる部分は残し、AI による訳し直しと保持した見出しへの用語集の適用を前提にする部分は削る。保持した見出しが変わらないこと、`WARNING` / `TERMCHECK` を出すこと、AI を呼ばないことは、実際のページの処理で TR-16 と TR-19 が確かめる |
| `test_lib.py` `TestAssetSync.test_ja_generated_pdf_is_kept` | `git_ls_tree` の差し替えで、空の一覧 (成功) と例外 (失敗) を区別する。実際の Git のラッパーで、成功した空の一覧と、終了コードが 0 でない場合を区別するテストを加える (現行の `git_ls_tree` はどちらも `[]` を返す) |

### 5.3 補助ツールの PR

| テスト | 変更 |
|---|---|
| `test_lib.py` `TestValidateStructure.test_code_block_content_mismatch_detected` | コードブロックの内容は比べなくなる (7.6) ため削除し、BC-25 (5) に置き換える。コードの違いは `test_check_code.py` が確かめる |

`check-code.py` と `check-terms.py` の既存のテストが確かめる終了コード 1 (ずれや指摘が残った場合、スナップショットがないページ) は変わらない。`check-diagrams.py` の終了コード 2 のテストもそのまま通る。

上記以外の既存のテスト (パーサ、英日の照合、コードブロックの結合、setext、空行、アンカー、用語の規則など) は、期待値を変えずに通ること。

## 6. 手動で確かめること

テストではなく、PR ごとに 1 回、実際のデータで確かめる。

- **PR 1**: main のマニフェストと `originals/` で `sync-check.py --dry-run` を実行し、upstream `9070170b8d74a9f327fa7b90bdc7262254b7267b` との差分が、`vm-configuration/pages/index.adoc` の `OUTDATED` 1 件・`NEW` 1 件、`vm-configuration/nav.adoc` の `NEW` 1 件、`NEW PAGE` 1 件 (`change-vm-instancetype.adoc`) になること。実行の前後でマニフェストと `originals/` が変わらないこと
- **PR 2**: 103 ファイル・13,739 ブロックのマニフェストが version 2 に移行できること (6.4.1 の条件を満たす)。移行後の `blocks` のキーとハッシュが変わらないこと
