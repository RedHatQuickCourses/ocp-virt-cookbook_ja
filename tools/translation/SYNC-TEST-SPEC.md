# 翻訳同期ツール テスト仕様 (版間の対応づけ)

`SYNC-SPEC.md` の §11 (受け入れ条件と回帰テスト) を、テストケースに分けたもの。仕様の節番号は `SYNC-SPEC.md` のもの。

## 1. 方針

- 各ケースに ID を付け、テストの docstring の先頭に書く (例: `"""AL-07: ..."""`)。仕様とテストの対応を、ID で検索して確かめられるようにする
- 各ケースは、入力、期待する結果、テストの種類、入れる PR を持つ
- PR 1 のケースは PR 1 で、PR 2 のケースは PR 2 で書く。PR 1 で書いたケースは、PR 2 でも通ること (CK-10 を除く。PR 2 では version 1 の `outdated` を移行のエラーにするため、MG-03 に置き換える)
- AI は呼ばない (既存の `_FakeAI`)。ネットワークにも出ない (既存の `_run_main` が `urllib.request.urlopen` を塞ぐ)
- 期待する結果は、出力の文言よりも、組の一覧、マニフェスト、ファイルの内容、AI の呼び出し (回数とプロンプトの中身) で確かめる。出力の文言は、仕様で決めたラベル (`OUTDATED`、`NEW`、`HOLD` など) と行番号だけを確かめる

## 2. テストの種類と置き場所

| 記号 | 種類 | ファイル | 内容 |
|---|---|---|---|
| U | 単体 | `tests/test_en_alignment.py` (新規) | `_lib/en_alignment.py` の対応づけ (5.5)。英語のテキストだけを入力にする |
| C | 合成 | `tests/test_composition.py` (新規) | 合成・保留・曖昧な候補の解決 (5.6)。英語の旧版・新版、日本語、状態を入力にする |
| L | ライブラリ | `tests/test_lib.py`、`tests/test_sync_fixes.py` (既存) | パーサ、マニフェスト、確定処理、キャッシュのキーなど |
| E | E2E | `tests/test_sync_e2e.py` (既存に追加) | 一時ディレクトリの upstream と ja の Git リポジトリで、スクリプトを実行する |

## 3. 共通の道具

### 3.1 既存のもの

- `_Repos` (`test_sync_e2e.py`): upstream (英語) と ja のリポジトリを作る。`commit()`、`run_script()`、`statuses()`、`manifest()`、`init_synced()`
- `_FakeAI`: AI の代役。呼び出しを `calls` に記録し、`fail_marker` を含む入力は失敗 (None) にする。`template` で訳文の形を決める
- `_run_main`: `sync-translate.py` の `main()` を ja リポジトリで実行し、標準出力を返す

### 3.2 追加するもの

- **ブロック列の表記から AsciiDoc を作る関数** (`_page(tokens)`): 4.1 の表記を AsciiDoc のテキストにする。先頭に文書見出し `= T` を付ける
- **組を取り出す関数** (`_pairs(old, new)`): 対応づけの結果を、4.1 の期待結果の表記 (`0→1 U` など) の集合に直す。比べやすくするため
- **中断の注入**: 実装は、名前の付いた中断点 `_checkpoint(name)` を呼ぶ (通常は何もしない関数)。テストはこれを差し替えて、指定した名前で例外 `_SimulatedCrash` を投げる。中断点の名前:

  | 名前 | 場所 |
  |---|---|
  | `after_ja_write` | 日本語ファイルを書いた直後 (7.4 ステップ 8h、新規ファイル翻訳の 4) |
  | `after_manifest_write` | 確定処理でマニフェストを書いた直後 (7.3 の 2f) |
  | `after_snapshot_write` | 確定処理でスナップショットを書いた直後 (7.3 の 2f) |
  | `before_finalized_record` | `finalized` をプログレスファイルに記録する直前 |
  | `after_snapshot_delete` | ページの削除で、スナップショットを消した直後 (9.4) |

- **時計の固定**: 実装は現在時刻を `_now()` から得る。テストは差し替えて固定の時刻を返す (中断なしと中断ありの実行で、時刻を変えて比べる)
- **Git のエラーの注入**: `git_ls_tree` と `git_show` を差し替え、例外を投げる (存在しないことと、読めないことを区別する。7.2、7.4 ステップ 9a)
- **バイト単位の比較**: 実行の前後で、マニフェスト、`originals/`、日本語ファイルのバイト列 (ハッシュ) を比べる関数

## 4. ケース

### 4.1 版間の対応づけ (5.5) — AL

すべて種類 U、PR 1。

**ブロック列の表記**: ブロックを空白で区切って並べる。インデックスは文書見出しを除いて 0 から数える。

| 表記 | ブロック |
|---|---|
| `P:a` | 本文が `a` の段落 (prose) |
| `L:a` | 本文が `a` のリスト項目 |
| `L:a@x` | 本文が `a` で、`xref:x.adoc[]` を含むリスト項目 |
| `H2:S` | 見出し `== S` (`H3` は `===`) |
| `H2:S#id` | 明示アンカー `[[id]]` 付きの見出し |
| `C:t/B` | タイトル `.t`、本体 `B` のコードブロック (`B` は 1 行以上。`#` のコメント行も本体に含む) |
| `C:t/B#id` | 明示アンカー付きのコードブロック |
| `N:a` | `NOTE: a` (admonition_inline) |

**期待結果の表記**: `o→n U` は旧 `o` と新 `n` の組で `unchanged`、`E` は `edited`、`UM` / `EM` は `moved` 付き。`+n` は新 `n` が `added`、`-o` は旧 `o` が `deleted`。`?{o,...}/{n,...}` は曖昧な候補の集合。`S:o↔n` は旧の見出し `o` と新の見出し `n` のセクションの対応。

| ID | 内容 | 旧 | 新 | 期待結果 |
|---|---|---|---|---|
| AL-01 | 先頭に挿入 | `P:a P:b P:c` | `P:x P:a P:b P:c` | `+0`、`0→1 U`、`1→2 U`、`2→3 U` (`moved` なし) |
| AL-02 | 中央に挿入 | `P:a P:b P:c` | `P:a P:x P:b P:c` | `0→0 U`、`+1`、`1→2 U`、`2→3 U` |
| AL-03 | 末尾に挿入 | `P:a P:b` | `P:a P:b P:x` | `0→0 U`、`1→1 U`、`+2` |
| AL-04 | 先頭を削除 (`A B → B`) | `P:a P:b P:c` | `P:b P:c` | `-0`、`1→0 U`、`2→1 U`。旧 ID `_root/prose/0` (削除) と新 ID `_root/prose/0` (旧 `_root/prose/1` と同じ内容) を別のものとして返す |
| AL-05 | 中央を削除 | `P:a P:b P:c` | `P:a P:c` | `0→0 U`、`-1`、`2→1 U` |
| AL-06 | 末尾を削除 | `P:a P:b P:c` | `P:a P:b` | `0→0 U`、`1→1 U`、`-2` |
| AL-07 | 編集と挿入が隣り合う (受け入れ条件 1 の縮小版) | `H2:Topics` と `L:i0@t0` ... `L:i14@t14` (15 項目) | `L:i7@t7` を `L:i7x@t7` に変え、その直後に `L:new@n` を挿入 | 見出しと `L:i0`-`L:i6` は `U`、`8→8 E` (見出しを 0 番とした位置。手順 3 の識別子 `t7`)、`+9`、`L:i8`-`L:i14` は旧 `9`-`15` → 新 `10`-`16` の `U`。`moved` なし |
| AL-08 | 末尾のブロックだけ編集 (右端は番兵) | `P:a P:b P:c` | `P:a P:b P:c2` | `0→0 U`、`1→1 U`、`2→2 E` (手順 6b) |
| AL-09 | 骨格が空 | `P:a` | `P:a2` | `0→0 E` (ページ全体が 1 区間) |
| AL-10 | 隣り合う入れ替え | `P:a P:b` | `P:b P:a` | `1→0 U` (骨格)、`0→1 UM` |
| AL-11 | 骨格の選び方 (`A B C D → B D C A`) | `P:a P:b P:c P:d` | `P:b P:d P:c P:a` | 骨格は `1→0`、`3→1` (長さ 2 の候補 `[0,1]` と `[0,2]` のうち辞書順で小さい方)。`0→3 UM`、`2→2 UM` |
| AL-12 | セクションをまたぐ移動 | `H2:A P:p1 P:p2 H2:B P:p3` | `H2:A P:p1 H2:B P:p3 P:p2` | `2→4 UM`、ほかは `U` |
| AL-13 | 種別の変更 | `P:Use x.` | `N:Use x.` | `-0`、`+0` |
| AL-14 | 見出しの変更と本文の編集 | `H2:Old P:p1 P:p2 P:p3` | `H2:New P:p1 P:p2 P:p3b` | `S:0↔0` (子のまとまり: `p1`、`p2` の 2 件)、`0→0 E` (`RENAMED`)、`1→1 U`、`2→2 U`、`3→3 E` |
| AL-15 | 子がすべて編集された見出しの変更 | `H2:Old P:p1 P:p2` | `H2:New P:q1 P:q2` | セクションは対応しない。`-0`、`-1`、`-2`、`+0`、`+1`、`+2` |
| AL-16 | 明示アンカーと子のまとまりが別の相手を示す | `H2:X#a P:c1 P:c2 H2:Y P:c3` | `H2:X2#a P:c3 H2:Y2 P:c1 P:c2` | 子は手順 2 で組になる。骨格は `1→3`、`2→4` (`U`)、`4→1 UM`。見出し `X`↔`X2` は手順 3 でアンカー `a` の組の候補になるが、旧 `X` はアンカーで新 `X2`、子のまとまりで新 `Y2` を指すため対応せず、見出しの組も外す。旧 `Y` は子の組が 1 件 (識別子ではない) で根拠が足りず対応しない。見出しは `-0`、`-3`、`+0`、`+2` |
| AL-17 | 重複キー、同数で隣に根拠なし | `P:E P:E` | `P:E P:E` | `0→0 U`、`1→1 U` |
| AL-18 | 重複キー、隣の組を優先 (`X A X B → X B′ X A′`) | `P:X L:a@ra P:X L:b@rb` | `P:X L:b2@rb P:X L:a2@ra` | `1→3 E`、`3→1 E` (手順 3)、`0→2 U`、`2→0 U` (直後の組が根拠。順番どおりの `0→0`、`2→2` にしない) |
| AL-19 | 重複キー、決まらない | `P:X P:X` | `P:X` | `?{0,1}/{0}` |
| AL-20 | 曖昧な候補を手順 6 に使わない | `P:X P:X` | `P:X P:Y` | `?{0,1}/{0}`、`+1` (`Y` を旧 `X` と組にしない) |
| AL-21 | 識別子の競合 | `C:t1/P#a` | `C:t2/Q#a C:t3/P` | 旧 0 はアンカーで新 0、本体で新 1 を指すため組にしない。`-0`、`+0`、`+1` |
| AL-22 | ページ全体では一意でない識別子をセクションの中で使う | `H2:Pre L:x1@f L:z1 H2:Rel L:y1@f` | `H2:Pre L:x2@f L:z2 H2:Rel L:y2@f` | `S:0↔0`、`S:3↔3`、`1→1 E` (手順 6a。`f` はページ全体では 2 回だが区間の中では 1 回)、`2→2 E` (6a の後に 1 つずつ残るため 6b)、`4→4 E`。6a がなければ `Pre` の区間にリスト項目が 2 つずつ残り、どれも組にならない |
| AL-23 | 参照が異なる 1 対 1 は組にしない | `L:a@x` | `L:a@y` | `-0`、`+0` |
| AL-24 | 参照のない段落が連続して複数編集される | `P:a P:b` | `P:a2 P:b2` | `-0`、`-1`、`+0`、`+1` (1 対 1 でないため組にしない。仕様で認めた代償) |
| AL-25 | 同名の見出しが 2 つ、配下がすべて編集 | `H2:Setup P:p1 H2:Setup P:p2` | `H2:Setup P:q1 H2:Setup P:q2` | セクションは対応せず、見出しも重複の手順 (5) で組にしない。すべて `-` と `+` |
| AL-26 | 手順 5-6 の組は `moved` にならない | AL-08、AL-17、AL-22 | — | 手順 5-6 で作った組に `M` が付かない |
| AL-27 | 1 対 1 の不変条件 (性質テスト) | 乱数 (シード固定) で作ったブロック列と、その挿入・削除・入れ替え・編集 | — | どの旧・新インデックスも組に 1 回まで、`U` の組はキーが一致、明示アンカーが異なる組がない、曖昧な候補が組に使われていない |

### 4.2 ブロック ID (3.4) — ID

種類 L、PR 1 (パーサの変更のため)。

| ID | 内容 | 入力 | 期待結果 |
|---|---|---|---|
| ID-01 | 同名の見出しの区別 | `== Setup` / 本文 / `== Setup` / 本文 | 2 つ目のセクションの ID が `setup~2/...`。キーの数とブロックの数が一致する |
| ID-02 | 明示アンカーとの衝突を避ける | `[[setup~2]] == A` / `== Setup` / `== Setup` | 生成する番号が `setup~3` になる |
| ID-03 | 既存の ID が変わらない | 現在の `originals/` の全ファイル | 3.4 の規則 3 を入れる前と後で、全 ID が一致する (現在は衝突がないため) |
| ID-04 | 解析の時点の重複の検査 | ID が重複するブロック列 (ID の生成を差し替えて作る) | 重複を検出し、重複した ID と両方の行番号を返す |

### 4.3 合成 (5.6) — CO

すべて種類 C、PR 1 (check の報告が使うため)。

**日本語の表記**: `訳:a` は英語 `a` に対応する日本語のブロック。`訳:a+b` は `a` と `b` を 1 つにまとめた日本語のブロック (統合段落)。`[[q]]訳:a` は JA にだけあるアンカー `[[q]]` が直前に付いたブロック。状態は、書いていなければ `synced`。`L<n>` は日本語ファイルの行番号。

| ID | 内容 | 旧 EN / JA / 状態 | 新 EN | 期待結果 |
|---|---|---|---|---|
| CO-01 | JA にだけあるアンカーが移動する | `H2:S1 P:a H2:S2 P:b` / `H2:訳S1 [[q]]訳:a H2:訳S2 訳:b` | `H2:S1 H2:S2 P:b P:a` | `[[q]]` が `訳:a` の直前に付いたまま、`訳:b` の後に出力される |
| CO-02 | 分割できる統合段落 | `P:intro L:x L:y` / 説明文と `- ` の箇条書きを 1 つにまとめた JA (既存の `match_blocks` が分割できる形) | `P:intro L:y L:x` | 分割した部分を、それぞれの新ブロックに使う |
| CO-03 | 分割できない統合段落、構成員はそのまま | `P:a P:b P:c` / `訳:a+b 訳:c` | `P:x P:a P:b P:c` | `訳:a+b` を 1 回だけ出力する。`HOLD` なし |
| CO-04 | 分割できない統合段落、順序が逆 | `P:a P:b` / `訳:a+b` | `P:b P:a` | `HOLD` |
| CO-05 | 分割できない統合段落、片方が変わる | `P:a P:b P:c` / `訳:a+b 訳:c` | (1) `P:a P:c` (2) `P:a P:b2 P:c` (3) `P:a P:c P:b` | どれも `HOLD` (内容を二重に出力したり、一緒に削除したりしない) |
| CO-06 | 曖昧な候補、JA がすべて同じ | `P:X P:X` / `訳:X 訳:X` | `P:X` | `0→0` を組にし、旧 `1` は `deleted`。`REVIEW` なし |
| CO-07 | 曖昧な候補、JA の本文が異なる | `P:X P:X` / `訳:X1 訳:X2` | `P:X` | 組にしない。旧 `0`、`1` は `deleted`、新 `0` は `added`。`REVIEW` は 1 件 |
| CO-08 | 曖昧な候補、片方にだけ JA にだけあるアンカー | `P:X P:X` / `[[q]]訳:X 訳:X` | `P:X` | `REVIEW` (CO-07 と同じ扱い) |
| CO-09 | 曖昧な候補、保存した状態だけが異なる | `P:X P:X` (どちらも URL を含む) / 同じ訳 (どちらも URL がない) / `synced` と `stale` | `P:X` | 監査すると両方 `stale` になるため、CO-06 と同じく組にする。状態を保存する前と後で結果が同じ |
| CO-10 | 曖昧な候補、統合が異なる | `P:a P:X P:X P:b` / `訳:a+X 訳:X 訳:b` | `P:a P:X P:b` | 区間 (`a`、`b` の間) で旧 `X` が 2 つ、新 `X` が 1 つ (隣の根拠は新 `1` に 2 つの相手を示す) で曖昧。旧 `1` は `訳:a+X` に統合され、旧 `2` は統合されていないため `REVIEW` 1 件。旧 `1` が `deleted` になるので、統合段落 `訳:a+X` によりファイルは `HOLD` |
| CO-11 | JA の余剰 | `P:a` / `訳:a 訳:z` (`訳:z` はどの旧ブロックにも対応しない) | `P:a` | `訳:z` を出力しない |
| CO-12 | 訳したコード例の移動 | `H2:S1 C:t/B H2:S2 P:p` / タイトルと `#` コメントを訳したコード例 | `H2:S1 H2:S2 P:p C:t/B` | 訳したタイトルとコメントのまま、新しい位置に出力する |
| CO-13 | `NEW` の位置 | `P:a P:b` / `訳:a` (L3) `訳:b` (L5) | (1) `P:x P:a P:b` (2) `P:a P:x P:b` (3) `P:b P:x P:a` | (1) `before ja: L3` (2) `after ja: L3` (3) `ja: mapping not available` (前後の組の JA の行が逆順) |
| CO-14 | `NEW` の位置、JA に対応がない | `P:a` / JA に訳がない (`untranslated`) | `P:a P:x` | `ja: mapping not available` |

### 4.4 check (7.2) — CK

種類 E。

| ID | PR | 内容 | 期待結果 |
|---|---|---|---|
| CK-01 | 1 | 受け入れ条件 1 のページ (15 項目の index) | 出力は `OUTDATED topics/list_item/7 (ja: L<a>-L<b>)`、`NEW topics/list_item/8 (after ja: L<b>)`、`7 blocks kept (IDs shifted)` だけ。`TARGET` 行に 40 文字の SHA |
| CK-02 | 1 | CK-01 を `--verbose` で | diff は旧 `/7` と新 `/7` の組。`NEW` には英語の全文 |
| CK-03 | 1 | `--upstream-ref <sha>` を渡した後に upstream/main を進める | 渡した SHA で比べる |
| CK-04 | 1 | `git_ls_tree` が失敗する | エラー終了。`DELETED PAGE` を出さない |
| CK-05 | 1 | upstream でページを追加・削除 | `NEW PAGE` と `DELETED PAGE` |
| CK-06 | 1 | 空行だけの変更 | `layout only` |
| CK-07 | 1 | 入れ替えと見出しの変更 | `MOVED` と `RENAMED` |
| CK-08 | 1 | 曖昧な候補 (JA が異なる) と保留 | `REVIEW` と `HOLD` |
| CK-09 | 1 | version 1 のマニフェストで `--dry-run` | マニフェストと `originals/` がバイト単位で変わらない |
| CK-10 | 1 | 旧実装の check が書いた状態 (`outdated`、`removed`、スナップショットにある ID の `new` で、訳がないもの・属性参照が欠けた訳・どちらでもないもの、スナップショットにない ID の `new`) | `outdated` / `removed` は同期済みとして読む。スナップショットにある ID の `new` は、監査し直して `UNTRANSLATED` / `STALE` / `UNTRANSLATED (legacy new)`。スナップショットにない ID は無視する。ファイルはバイト単位で変わらない。PR 1 だけのケース (PR 2 では MG-03) |
| CK-20 | 2 | 非 dry-run で、訳漏れ 1 件と、upstream での編集 1 件 | マニフェストに書くのは `untranslated` (`reason: missing`) だけ。編集したブロックの状態、ID、ハッシュ、`upstream_commit`、スナップショットは変わらない (既存の `test_new_block_not_downgraded_to_outdated` を置き換える) |
| CK-21 | 2 | CK-20 の後にもう一度 check | 英語の変化の報告は同じ。`MISSING` は `UNTRANSLATED` になる。マニフェストは変わらない |
| CK-22 | 2 | マニフェストだけ対象版、スナップショットは前の版 (確定処理の中断) | `REPAIRED` を出してスナップショットを書く。`--dry-run` と `sync-status.py` では書かずに、メモリ上の内容で報告する |
| CK-23 | 2 | 空行だけが変わったページで CK-22 と同じ状態 | 全文の比較で検出して直す |
| CK-24 | 2 | `upstream_commit` を読めない | キーとハッシュが一致すれば `WARNING` を出して続ける。一致しなければエラー |
| CK-25 | 2 | CO-09 の状態 (曖昧な候補の保存した状態が `synced` と `stale`) で、check を 2 回 | 2 回とも英語の変化の報告が同じ (1 回目で `stale` を保存しても、2 回目の解決が変わらない) |

### 4.5 status (7.5) — ST

種類 E、PR 1。

| ID | 内容 | 期待結果 |
|---|---|---|
| ST-01 | 並べ替えだけ / 空行だけ / 削除だけのページ | どれも「要反映、翻訳 0 件」 |
| ST-02 | 同じページに upstream での編集と、`untranslated` のブロック | 「要反映」と「未訳あり」の両方に出る |
| ST-03 | upstream で削除されたページ | 「upstream で削除」に出る |
| ST-04 | nav.adoc に表示テキストのない xref を追加 | `0 to translate` |
| ST-05 | 実行の前後 | マニフェストと `originals/` がバイト単位で変わらない |

### 4.6 mark (7.3) — MK

PR 2。

| ID | 種類 | 内容 | 期待結果 |
|---|---|---|---|
| MK-01 | E | AL-04 と AL-07 の変化を日本語に反映してから mark | `blocks` のキーとハッシュが新しいスナップショットと一致する。削除したブロックの旧 ID が残らない。`unchanged` の組は `synced_at` を引き継ぎ、`edited` / `added` は固定した時刻 |
| MK-02 | E | 並べ替えだけのページ | スナップショットと `upstream_commit` が進む |
| MK-03 | E | 日本語に訳がないブロックと、属性参照が欠けたブロックがある | `untranslated` (`reason: missing`、一度も同期していなければ `synced_at` は `null`) と `stale` |
| MK-04 | E | `--blocks` を渡す | 引数のエラー |
| MK-05 | E | `--upstream-ref <sha>` を渡した後に upstream/main を進める | 渡した SHA でマークする |
| MK-06 | E | `after_manifest_write` で中断 | 次の check か mark が整合性の復旧でスナップショットを書く |
| MK-07 | L | 辞書を作るときにキー数がブロック数と異なる (差し替えで起こす) | エラー |
| MK-08 | E | プログレスファイルにそのファイルの復旧エラーがある状態で mark | `mark_confirmed` (対象 SHA と日本語のハッシュ) を記録する |
| MK-09 | L | 内部の確定処理に、翻訳の前に決めた組 (曖昧な候補を順に組にしたもの) と記録した時刻を渡す | 組にした旧ブロックの `synced_at` を引き継ぎ、ほかは記録した時刻 |

### 4.7 translate (7.4) — TR

PR 2。

| ID | 種類 | 内容 | 期待結果 |
|---|---|---|---|
| TR-01 | E | 受け入れ条件 1: CK-01 のページ。旧 `/8`-`/14` の JA に手直し (例: 語尾の変更) を入れておく | AI の呼び出しは 2 回。更新のプロンプトの旧英語と日本語は旧 `/7` のもの。新 `/9`-`/15` の JA は手直しを含めて行単位で一致する。マニフェストは新しいスナップショットと一致する。保持した項目の `synced_at` は前の値のまま。同じ版でもう一度実行すると AI の呼び出しは 0 回 |
| TR-02 | L | 扱いの表 (7.4 ステップ 8c) の 8 行 | `unchanged`×`synced` は保持、`unchanged`×`stale` は訳し直し、`unchanged`×`untranslated` は新規翻訳、`edited`×`synced` は更新、`edited`×`stale` は更新 (属性参照と URL の指示つき)、`edited`×`untranslated` は新規翻訳、`added` は新規翻訳、`deleted` は出力なし |
| TR-03 | E | 新規ページで英語のまま残った失敗ブロックが、upstream で編集される | 新規翻訳のプロンプトで訳す。英語のまま残った文を「現在の日本語訳」として渡さない |
| TR-04 | E | `HOLD` のページ | 日本語、マニフェスト、スナップショットがバイト単位で変わらない。`HOLD` と表示 |
| TR-05 | E | 1 ブロックの API の失敗 | `INCOMPLETE`。日本語、マニフェスト、スナップショットが変わらない。プログレスファイルに成功した訳がある (既存の `test_failed_block_stays_pending_and_resume_retries_it` を置き換える) |
| TR-06 | E | 受け入れ条件 2: 挿入と並べ替えのあるページで 1 ブロックだけ失敗させ、upstream/main を進めてから `--resume` | `NOTE` を出し、記録した SHA で続ける。成功していたブロックは AI を呼ばない。失敗したブロックだけ呼ぶ。確定は記録した SHA |
| TR-07 | E | `--resume` で別の `paths` か `--upstream-ref` を渡す | エラー |
| TR-08 | E | main から `--resume` | 記録したブランチに切り替え、記録したモデルと thinking level を使う (既存の `TestResumeLoadsBranchManifest` を新しい形式にする) |
| TR-09 | E | `--resume` でモデルを変える | `NOTE` を出し、全ての対象がキャッシュに当たらない |
| TR-10 | E | 新規ページで 1 ブロック失敗 | 英語のまま書き出し、`untranslated` (`reason: failed`) で登録する。同じ起動では訳し直さない。次の `--resume` で失敗したブロックだけを訳す (既存の `test_new_file_failed_block_stays_new` を置き換える) |
| TR-11 | E | upstream にページが追加され、同じパスにマニフェストにない日本語ファイルがある | 上書きしない。`UNTRACKED` と表示 |
| TR-12 | E | nav.adoc だけが変わる (表示テキストのない xref の追加) | nav.adoc はステップ 7-8 のページの処理を通らず、ステップ 9 で 1 回だけ書く。AI の呼び出しは 0 回。nav.adoc を確定する |
| TR-13 | E | 同じ参照先の表示テキストが、空から文字列、文字列から別の文字列、文字列から空に変わる | 前の 2 つは訳し直し、最後は空にする |
| TR-14 | E | nav の表示テキストの翻訳が失敗 | nav.adoc を書き換えない。`--resume` で訳す |
| TR-15 | E | 新規モジュール | nav.adoc はステップ 9 だけで作る。`antora.yml` に追加 |
| TR-16 | E | 保持するブロックに「名前空間」と全角括弧、保持する見出しに用語集と異なる手訳、見出しが変わったセクションのリスト項目に訳したコード | どれも変わらない。見出しは `TERMCHECK ... (heading)`。今回訳したブロックには用語の修正と書式整形が当たる |
| TR-17 | E | 今回訳したブロックが、保持したブロックと同じ訳になる | 今回訳した方だけを訳し直す |
| TR-18 | E | 保持する見出しが、別の見出しの用語集の訳と同じ | `WARNING ... heading may belong to another section (review needed)` だけ。見出しは変わらない。AI を呼ばない |
| TR-19 | E | `INCOMPLETE` と `HOLD` のページに、日本語のアドモニションキーワードと重複した見出しを置く | バイト単位で変わらない (ステップ 11 の対象外) |
| TR-20 | E | 今回処理しないページに、日本語のアドモニションキーワード | ステップ 11 で英語に戻す。内容が変わったら setext の補完も行う |
| TR-21 | E | ページの変化がなく、画像だけが upstream で変わる | 同期する。`No changes found` で終わらない |
| TR-22 | E | `_JA_GENERATED_ASSETS` | 通常の同期でも、`appendix` モジュールの削除でも残す (`WARNING`) |
| TR-23 | E | ツリーにある画像の `git show` が失敗する | 削除せずにエラー |
| TR-24 | E | `git_ls_tree` が失敗する | 何も削除せずにエラー終了 |
| TR-25 | E | upstream で削除されたページの日本語ファイルが既にない | マニフェストとスナップショットを片付ける |
| TR-26 | E | `antora-playbook.yml` の変更 | 範囲を指定しない実行だけで同期する。`--resume` は記録した `full_run` に従う |
| TR-27 | L | キャッシュのキー | 1 つのブロックの入力 (組になった旧英語、新英語、参考にした JA、前後の JA) を 1 つずつ変えると、そのブロックのキーだけが変わる。本文、タイトル、コメント、重複の訳し直しのキーが互いに異なる |
| TR-28 | E | バッチの応答を解析できず、ブロックごとの呼び出しで成功 | 確定する |
| TR-29 | E | 訳し直しても属性参照が欠けたまま | `WARNING ... still stale (review needed)`。マニフェストは `stale` のまま (`synced` にしない) |
| TR-30 | E | コードブロックのタイトルの翻訳だけが失敗 | `INCOMPLETE` |
| TR-31 | E | 変化がまったくない | `No changes found. Nothing to translate.`、AI の呼び出しは 0 回 |
| TR-32 | E | 解析の時点で ID が重複するページ (ID の生成を差し替えて起こす) | `HOLD`。重複した行を報告する。日本語、マニフェスト、スナップショットが変わらない |
| TR-33 | E | 英語の変化も未訳もなく、JA の余剰だけがあるページ | 処理しない (日本語が変わらない。AI の呼び出しは 0 回) |
| TR-34 | E | `untranslated` のブロックと `stale` のブロックが、upstream の並べ替えで移動する | 移動先で、前者は英語から訳し、後者は現在の訳をもとに訳し直す。ほかのブロックの訳と取り違えない |

### 4.8 中断と復旧 (9.16) — RC

すべて種類 E、PR 2。中断ありの実行と中断なしの実行を同じ入力で行い、最後の状態 (日本語、マニフェスト、スナップショットのバイト列) を比べる。時計は、中断ありの実行の再開時に別の時刻を返す。

| ID | 内容 | 期待結果 |
|---|---|---|
| RC-01 | 既存ページで `after_ja_write` に中断して `--resume` | 確定処理だけを行う。AI の呼び出しは 0 回。中断なしと同じ状態 (`synced_at` は記録した時刻) |
| RC-02 | 既存ページで `after_manifest_write` | 復旧 (ステップ 3a) が整合性の復旧の後に `finalized` を記録する。中断なしと同じ状態 |
| RC-03 | 既存ページで `after_snapshot_write` | `finalized` を記録するだけ。中断なしと同じ状態 |
| RC-04 | 既存ページで `before_finalized_record` | `finalized` を記録するだけ |
| RC-05 | 新規ページで `after_ja_write` (1 ブロック失敗あり) | 旧側を空として確定する。失敗ブロックは `untranslated` (`reason: failed`) |
| RC-06 | 新規ページで `before_finalized_record` | 登録し直さない |
| RC-07 | `writing` のファイルの日本語を別の内容に書き換えてから `--resume` | `ERROR` を記録し、プログレスファイルを残す。手動の mark をせずにもう一度 `--resume` してもエラーのまま。手動の mark の後の `--resume` で解消する |
| RC-08 | `writing` のファイルの日本語を処理前に戻してから `--resume` | 処理し直す。AI の呼び出しは 0 回 (キャッシュ) |
| RC-09 | 監査より先に復旧すること: `A B → B` のページで `after_manifest_write` | 再開時のインライン check が、新 `/0` を誤って `untranslated` にしない |
| RC-10 | 手動の mark が `after_manifest_write` で中断 (空行だけが変わったページ) | 次の check が全文の比較で検出し、スナップショットを書いてから監査する |
| RC-11 | ページの削除で `after_snapshot_delete` | 次の実行で削除をやり直し、エントリを取り除く。旧コミットを読めなくても止まらない |
| RC-12 | nav.adoc を書き出した直後 (`after_ja_write`) に中断 | 確定処理だけを行う。表示テキストの AI を呼び直さない |

### 4.9 version 1 からの移行 (6.4.1) — MG

PR 2。

| ID | 種類 | 内容 | 期待結果 |
|---|---|---|---|
| MG-01 | E | すべて `synced` の version 1 | 次に書くときに `version: 2`。読むだけの実行 (`--dry-run`、status) では書かない |
| MG-02 | L | `new` のブロックで、訳がない / 属性参照が欠けている | `untranslated` (`reason: missing`) / `stale` |
| MG-03 | L | `outdated` か `removed` がある | エラー (`git checkout main -- tools/translation/manifest.json` を案内) |
| MG-04 | L | 訳があり古くもない `new` | エラー。ブロックの ID と行を表示 |
| MG-05 | L | キーとハッシュがスナップショットと合わない | エラー |

## 5. 既存のテストへの影響

PR 2 で期待値を変えるもの。PR 1 では既存のテストの期待値を変えない (PR 1 は書き込みを変えず、check の報告のラベルと書式も変えないため。たとえば `test_missing_block_detected_and_marked_new` の `MISSING   intro/prose/1` と、`new` の保存は PR 1 でもそのまま通る)。

| テスト | 変更 |
|---|---|
| `test_sync_e2e.py` `TestSyncInitCoverage.test_missing_block_registered_as_new` | `new` を `untranslated` (`reason: missing`) に |
| `test_sync_e2e.py` `TestSyncCheckCoverage.test_missing_block_detected_and_marked_new` | 同上。出力の `MISSING` は変えない |
| `test_sync_e2e.py` `TestSyncCheckCoverage.test_new_block_not_downgraded_to_outdated` | CK-20 に置き換える (`outdated` を書かない) |
| `test_sync_e2e.py` `TestSyncTranslateMain.test_failed_block_stays_pending_and_resume_retries_it` | TR-05 に置き換える (日本語を書き換えない。`completed_files` ではなく `files.<path>.stage`) |
| `test_sync_e2e.py` `TestSyncTranslateMain.test_new_file_failed_block_stays_new` | TR-10 に置き換える (`untranslated`、`reason: failed`) |
| `test_sync_fixes.py` `TestResumeLoadsBranchManifest` | プログレスファイルを新しい形式 (`branch`、`model`、`thinking_level`、`target_sha`、`paths`、`full_run`、`files`) に |
| `test_sync_fixes.py` `TestStaleRefs.test_audit_marks_only_synced_stale_blocks_new` | `new` を `stale` に |
| `test_lib.py` `TestManifest.test_update_block_status_outdated` | `outdated` は書かないため、`stale` での更新に置き換える |
| `test_lib.py` `TestCoverageRegistration` の 2 件 (`..._registers_missing_as_new`、`..._flips_synced_to_new`) | `untranslated` に |
| `test_lib.py` `TestSyncMarkScope.test_only_listed_files_are_marked` | 確定処理 (`finalize_file`) の呼び出しに。対象外のファイルは `untranslated` のまま |
| `test_lib.py` `TestProcessFileCoverage.test_new_status_block_is_retranslated_even_if_english_remains` | 状態を `untranslated` (`reason: failed`) に |
| `test_lib.py` `TestSyncedHeaderValidation` のうち AI の訳し直しを確かめる 1 件 (`test_retranslation_fallback_on_ai_failure`) と、`TestSyncedPathRetranslationFlow` のうち 4 件 (`test_mismatch_triggers_retranslation`、`test_ai_fixes_wrong_level_in_retranslation`、`test_ai_failure_preserves_level_corrected_original`、`test_all_glossary_values_trigger_retranslation`) | 取り違えの疑いは検出し、`WARNING` を出すだけで AI を呼ばないことを確かめる (TR-18)。検出そのもののテストと、見出しレベルを直すテストは残す |
| `test_lib.py` `TestGlossaryPreemptsSyncedPath` の 3 件 | 用語集は今回訳した見出しにだけ当てる。保持した見出しは変えず、`TERMCHECK` で報告することを確かめる (TR-16) |
| `test_lib.py` `TestAssetSync.test_ja_generated_pdf_is_kept` | `git_ls_tree` の差し替えで、空の一覧 (成功) と例外 (失敗) を区別する |

上記以外の既存のテスト (パーサ、英日の照合、コードブロックの結合、setext、空行、アンカー、用語の規則など) は、期待値を変えずに通ること。

## 6. 手動で確かめること

テストではなく、PR ごとに 1 回、実際のデータで確かめる。

- **PR 1**: main のマニフェストと `originals/` で `sync-check.py --dry-run` を実行し、upstream `9070170b8d74a9f327fa7b90bdc7262254b7267b` との差分が、`vm-configuration/pages/index.adoc` の `OUTDATED` 1 件・`NEW` 1 件、`vm-configuration/nav.adoc` の `NEW` 1 件、`NEW PAGE` 1 件 (`change-vm-instancetype.adoc`) になること。実行の前後でマニフェストと `originals/` が変わらないこと
- **PR 2**: 103 ファイル・13,739 ブロックのマニフェストが version 2 に移行できること (6.4.1 の条件を満たす)。移行後の `blocks` のキーとハッシュが変わらないこと
