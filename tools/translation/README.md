# 翻訳ツール

日本語翻訳ドキュメント (.adoc) の upstream 同期と書式整形を行うツール群です。

詳細な仕様は [SYNC-SPEC.md](SYNC-SPEC.md) を参照してください。

## 前提条件

- Python 3.9 以上
- upstream remote の設定:
  ```bash
  git remote add upstream https://github.com/RedHatQuickCourses/ocp-virt-cookbook.git
  ```
- Gemini API キー (`GEMINI_API_KEY` 環境変数で渡す。後述)。外部パッケージは不要 (標準ライブラリのみで REST API を呼ぶ)

## クイックスタート

upstream の変更を日本語リポジトリに同期するには、`sync-translate.py` を実行するだけです。ブランチ作成、変更検知、翻訳、書式整形、マニフェスト更新まで全て自動で行われます。

```bash
GEMINI_API_KEY="$(security find-generic-password -s GEMINI_API_KEY -w)" \
  python3 tools/translation/sync-translate.py
```

実行後は `git diff` で翻訳結果をレビューし、問題なければ手動でコミット・プッシュしてください。

## ツール一覧

### sync-translate.py — AI による自動翻訳 (メインツール)

upstream との差分を検出し、AI API で自動翻訳して日本語ファイルに適用する。通常はこのツールだけで全ての同期作業が完了する。

内部的に `sync-check.py` と `sync-mark.py` を自動呼び出しするため、個別に実行する必要はない。書式整形ツール (`convert-fullwidth-parens.py` → `add-jp-lat-spaces.py` → `add-link-macro.py` の順) と事後補正 (アドモニションキーワード復元、見出し用語集適用) も自動実行される。

**処理内容:**
- 現在のブランチから翻訳用ブランチ (`translate/<YYYY-MM-DD>`) を作成 (ワーキングツリーに未コミットの変更があると中止)
- upstream の変更を検知しマニフェストを更新
- 新規ファイル・モジュールの検出と全文翻訳
- 削除されたファイル・モジュールの削除
- 変更・追加・削除されたブロックの翻訳・挿入・削除
- コードブロック内コメントの英語復元
- 用語の自動修正 (`TERMFIX`) と、手で直す必要があるものの報告 (`TERMCHECK`)。規則は `sync-translate.py` の `_TERM_FIXES` と `_TERM_CHECKS`
- 構造不一致 (欠損・余剰ブロック) の自動修正
- 「出力例:」のような短い行の直後のコードブロックに `[source,text]` を補う (`SETEXT`)。ないと、その行が見出しとして読まれる (SYNC-SPEC 9.36)
- nav.adoc / antora.yml の同期
- attachments / images の同期
- マニフェスト・スナップショットの更新

```bash
# デフォルト (Gemini API、書式整形・事後補正含む)
python3 tools/translation/sync-translate.py

# dry-run (翻訳対象のブロックを API で翻訳するが、ファイルには書き込まず、ブランチも作成しない。訳文は表示されず、ブロック ID だけが表示される)
python3 tools/translation/sync-translate.py --dry-run

# ブランチ名を指定
python3 tools/translation/sync-translate.py --branch translate/2026-08-12

# モデルを指定
python3 tools/translation/sync-translate.py --model gemini-3.8-flash

# 中断した翻訳を再開
python3 tools/translation/sync-translate.py --resume
```

| 引数 | 説明 |
|---|---|
| `--dry-run` | 翻訳対象のブロックを API で翻訳するが、ファイルへの書き込み・ブランチ作成を行わない。**訳文は表示されず**、処理したブロック ID だけが表示される (API の料金はかかる)。訳の品質を確かめるには、パスを絞って本実行し、ブランチ上の差分を見る |
| `--model` | Gemini モデル。デフォルト: `gemini-4-hydrogen` |
| `--thinking-level` | Gemini の thinking level (`low` / `medium` / `high` / `none`)。デフォルト: `low`。`none` は thinkingConfig を送らない (thinking level に対応していないモデル用) |
| `--branch` | 作成するブランチ名。デフォルト: `translate/<YYYY-MM-DD>` (実行日) |
| `--resume` | 中断した翻訳を再開する。既存の translate ブランチに切り替え、翻訳済みファイルをスキップして続行する |

### sync-check.py — upstream 変更検知

前回の英語 (スナップショット) と upstream の英語を、ID ではなく内容で対応づけて (SYNC-SPEC 5.5)、変わったブロックを日本語の行番号つきで報告する。ラベルは `OUTDATED` (内容が変わった)、`NEW` (追加。日本語のどこに入るかを `after ja: L<n>` で示す)、`REMOVED` (削除)、`MOVED` (並べ替え)、`RENAMED` (見出しの変更)。挿入や削除で ID がずれただけのブロックは `N blocks kept (IDs shifted)` と数だけ表示し、同じ内容のブロックの並べ替えは `blocks reordered` と表示する。最初の行の `TARGET` に、比べた upstream のコミット SHA を表示する。`sync-translate.py` が内部で同様の検知を行うため、通常は単体で実行する必要はない。

あわせて、マニフェストで `synced` なのに日本語ファイルに対応するブロックがないもの (訳漏れ) を `MISSING`、英語にある属性参照 (`{ocp-min-version}` など) や URL が日本語にないもの (古い訳) を `STALE` として報告し、`--dry-run` でなければ `new` に戻す (`sync-translate.py` が英語に合わせて訳し直す)。既に未訳のブロックは `UNTRANSLATED` と表示する。隣の段落に統合されているだけのブロック (空行の削除や段落の結合) は訳漏れとして扱わない。同じ英語の段落に異なる訳があって組み合わせを決められないブロックは `REVIEW`、日本語で統合された段落の構成員が動いて日本語を組み立てられないファイルは `HOLD` と表示する。upstream で追加・削除されたページは `NEW PAGE` / `DELETED PAGE` と表示する。

翻訳せずに差分の状況だけ確認したい場合に単体実行できる。`--dry-run` を付けるとマニフェストを書き換えない。

```bash
python3 tools/translation/sync-check.py --dry-run
```

### sync-init.py — スナップショット + マニフェスト初期化

新規ファイルを翻訳管理対象に登録する。upstream の英語原文をスナップショットとして保存し、日本語ファイルと照合したうえで、日本語に対応するブロックがあるものを `synced`、欠落しているものを `new` としてマニフェストに追加する。`sync-translate.py` が新規ファイル検出時に内部的に呼び出す。

```bash
python3 tools/translation/sync-init.py modules/networking/pages/new-page.adoc
```

### sync-mark.py — 翻訳反映済みマーク

翻訳が完了したファイルのスナップショットとマニフェストを最新の upstream 状態に更新する。`sync-translate.py` が処理完了時に内部的に呼び出すため、通常は単体で実行する必要はない。

```bash
python3 tools/translation/sync-mark.py
```

### sync-status.py — 翻訳カバレッジダッシュボード

管理対象のファイルを `sync-check.py` と同じ方法で upstream と比べ、同期済み・要反映 (訳すブロックの数つき)・未訳あり・upstream で削除・未翻訳の upstream ファイルに分けて表示する。マニフェストとスナップショットは書き換えない。

```bash
python3 tools/translation/sync-status.py
```

### validate-structure.py — 構造一致バリデーション

日本語ファイルと upstream 英語ファイルのブロック構造が 1:1 で対応しているかを検証する。欠損や余剰ブロックを検出する。`sync-translate.py` が構造不一致を自動修正するため、修正目的では不要だが、事前確認に使用できる。

```bash
python3 tools/translation/validate-structure.py
```

### find-duplicates.py — 翻訳で生じた重複の検出

翻訳で追加された行のうち、同じファイル内に同じ行がすでにあるものを報告する。照合の取り違えで既存の訳が重複して挿入された箇所を見つけるために、翻訳の実行後に使う。

```bash
python3 tools/translation/find-duplicates.py            # main との差分と未追跡の新規ページ
python3 tools/translation/find-duplicates.py --base <ref>
```

### check-diagrams.py — 罫線図のずれの検出

コードブロック内の罫線図 (┌───┐ / │ ... │ / └───┘) で、枠の罫線の桁が揃っていない箇所を報告する。ずれはブラウザでしか気づきにくいが、サイトの CSS (`supplemental-ui/css/vendor/diagram-font.css`) で罫線を英数字と同じ幅で表示しているため、桁数を数えれば検出できる。

- 枠は左上の角 (┌) から上端と左端をたどって見つける。左端が途切れたら (前の枠の幅が変わって枠ごとずれたもの)、上端と同じ幅の下端を近くの桁で探す (ほかの枠の下端は使わない)。下端が閉じていない形 (ループ状の矢印など) は枠とみなさない。
- 各行の罫線を、その行にかかるすべての枠 (横に並んだ枠、入れ子の枠) の左右の桁と表の仕切り (上端の ┬ の桁) と順番に突き合わせ、下端の角の桁も調べる。枠の右に続く矢印やラベル (`│ VM │──► Running`) は問わない。全角文字は 2 桁、結合文字は 0 桁、タブは 4 の倍数の桁まで (サイトの CSS の `tab-size: 4`) として数える。
- 枠の右端より左に全角文字 (日本語) がある枠は、桁数が揃っていても報告する。全角文字の幅は英数字 2 文字分と一致しないため、ブラウザでは崩れる。図の中は英語のままにする。
- upstream の英語の同じ枠 (上端の罫線が同じ枠のうち、ファイルの中で同じ順番のもの。その数が英語と日本語で違うときは比べない) に同じずれがある行は `upstream にもあり` と表示する。全角文字も行ごとに比べ、行番号を表示する。その行は日本語版では直さず、upstream で直してもらう。upstream と同じずれだけの枠は終了コードに含めない (直す必要のある枠がなければ終了コード 0)。存在しないパスや `--upstream-ref` は、終了コード 2 のエラーにする。

```bash
python3 tools/translation/check-diagrams.py              # modules/ 配下
python3 tools/translation/check-diagrams.py modules/networking
python3 tools/translation/check-diagrams.py modules/a/pages/x.adoc modules/b/pages/y.adoc   # ファイルを指定
python3 tools/translation/check-diagrams.py --upstream-ref upstream/main   # 比較する upstream (デフォルト)
```

### check-terms.py — 用語集に反する表記の検出

日本語の本文から、用語集に反する表記 (「ワーカーノード」「名前空間」「ストレージクラス」など) を探す。規則は `sync-translate.py` の `_TERM_FIXES` (機械的に直せるもの) と `_TERM_CHECKS` (原文を見て手で直すもの)。コードブロック、バッククォートの中、URL などは対象外。翻訳の実行時にも自動で使われる。

```bash
python3 tools/translation/check-terms.py                  # modules/ 全体
python3 tools/translation/check-terms.py modules/storage  # 一部だけ
python3 tools/translation/check-terms.py --fix            # 直せるものを直す (見出しの中は除く)
python3 tools/translation/check-terms.py --changed main   # main から変えたページだけ (未追跡の新規ページを含む)
```

`--fix` で直した結果、コードブロックの直前の行が setext 形式の見出しになるもの (`想定される出力:` が `出力例:` に縮む場合など) には、翻訳の実行時と同じく `[source,text]` を補う。報告するものが残れば終了コード 1。

### check-code.py — 英語原文からずれたコードブロックの検出

`sync-translate.py` は、英語原文が変わっていないコードブロックを日本語のまま残す (英語の行に戻さない)。以前の翻訳で崩れたコード (空白が詰まった表、訳されたコマンド、古い版のコード) は残り続けるため、このコマンドで見つける。比べる英語は `originals/` のスナップショット。タイトルとコメントの訳、出力例や図で意図して訳した本文、短い段落の行の直後に日本語版にだけある `[source,text]` (見出しになるのを防ぐもの) はずれとみなさない。翻訳の実行後と、`sync-init.py` で manifest を作り直した後に使う。

```bash
python3 tools/translation/check-code.py                  # modules/ 全体
python3 tools/translation/check-code.py --changed main   # main から変えたページだけ
python3 tools/translation/check-code.py --diff           # 差分も表示する
python3 tools/translation/check-code.py --fix-whitespace # 空白だけ違うものを英語の行に戻す
python3 tools/translation/check-code.py --fix            # 直せるものをすべて英語の行に戻す (タイトルとコメントの訳は残す)
```

「内容が違う」と出たものは、英語原文が更新されたのに訳が古いままのこともある。`--fix` の前に、前後の本文も原文と比べる。「直前の行が見出しとして読まれる」と出たもの (「出力例:」のような短い行の直後に属性行のない `----` があるもの) は `--fix` で `[source,text]` を補う。「自動では直せない」と出たもの (英語とほとんど対応しない、直すとコメントの訳が消える、など) は手で直す。報告するものが残れば終了コード 1。

整形の 3 つのスクリプト (下の add-jp-lat-spaces.py、convert-fullwidth-parens.py、add-link-macro.py) は、コードブロック (開始と同じ長さのデリミタで閉じるまで) とバッククォートの中 (二重バッククォートを含む) を変えない。改行コード (CRLF) は行ごとに保つ。

### add-jp-lat-spaces.py — 日本語↔アルファベット間スペース挿入

日本語文字 (ひらがな・カタカナ・漢字) とアルファベット/数字の間に半角スペースを挿入する。句点 (。) と読点 (、) の前の空白は取り除く。ただし `[...]` のない URL の直後の空白は残す (取ると、Asciidoctor が 。 以降も URL に含めてしまう)。`sync-translate.py` で自動実行される。

| 変換前 | 変換後 |
|---|---|
| `OpenShiftの設定` | `OpenShift の設定` |
| `設定はVMに適用` | `設定は VM に適用` |
| `仮想マシン(VM)を管理` | `仮想マシン (VM) を管理` |
| `押してください (例) 。` | `押してください (例)。` |

```bash
# 単体実行 (全ファイル)
python3 tools/translation/add-jp-lat-spaces.py

# dry-run
python3 tools/translation/add-jp-lat-spaces.py --dry-run

# 特定ファイル/ディレクトリ
python3 tools/translation/add-jp-lat-spaces.py modules/networking/
```

### convert-fullwidth-parens.py — 全角括弧→半角括弧変換

全角括弧 `（）` を半角括弧 `()` に変換する。`sync-translate.py` で自動実行される。

```bash
# 単体実行 (全ファイル)
python3 tools/translation/convert-fullwidth-parens.py

# dry-run
python3 tools/translation/convert-fullwidth-parens.py --dry-run
```

### add-link-macro.py — 読点などの直後の URL に link: を付ける

Asciidoctor は、行頭・空白・`< > ( ) [ ] ; " '` の直後にある URL だけを自動でリンクにする。英語の原文の「see https://...[...]」を訳すと「詳細は、https://...[...]」のように読点の直後に URL が来て、リンクにならず `[説明,window=_blank]` がそのまま表示される。そこで、非 ASCII 文字 (読点・括弧・ひらがななど) の直後の URL に `link:` を付ける。`[...]` のない URL には `[]` も付ける。ASCII の記号 (`:` `=` `|` `*` など) の直後は、属性・テーブル・書式の記法と区別できないので変更しない。`[...]` のない URL に、句読点・括弧以外の日本語が続くもの (`https://ja.wikipedia.org/wiki/仮想化`) は、どこまでが URL か分からないので変更しない。`sync-translate.py` で自動実行される (和欧間スペースの後)。

| 変換前 | 変換後 |
|---|---|
| `詳細は、https://example.com[説明] を参照` | `詳細は、link:https://example.com[説明] を参照` |
| `「https://example.com」を開く` | `「link:https://example.com[]」を開く` |

```bash
# dry-run
python3 tools/translation/add-link-macro.py --dry-run
```

## Gemini API の設定

API キーはシェルの設定ファイルやコマンドラインに直接書かず、macOS のキーチェーンに保存して実行時に読み込むことを推奨する (コマンド履歴や Claude Code の許可ルールにキーが残るのを防ぐため)。

```bash
# 登録 (Terminal.app で実行し、プロンプトにキーを貼り付ける)
security add-generic-password -U -s GEMINI_API_KEY -a "$USER" -w

# 実行時に読み込む
GEMINI_API_KEY="$(security find-generic-password -s GEMINI_API_KEY -w)" \
  python3 tools/translation/sync-translate.py --dry-run
```

## 推奨ワークフロー

### 定期的な upstream 同期

```bash
# 1. upstream の変更を翻訳
python3 tools/translation/sync-translate.py

# 2. 翻訳結果をレビュー
git diff

# 3. ビルド確認
npm run build

# 4. コミット・プッシュ
git add -A
git commit -m "translate: sync with upstream"
git push origin translate/YYYY-MM-DD
```

### 翻訳が中断した場合

API タイムアウトや手動中断 (Ctrl+C) で翻訳が途中で止まった場合、`--resume` で翻訳済みファイルをスキップして再開できます。

```bash
# 中断した翻訳を再開
python3 tools/translation/sync-translate.py --resume
```

プログレスの粒度はファイル単位です。翻訳途中のファイル (全ブロック完了前に中断) は最初から再翻訳されます。完全にやり直す場合は translate ブランチを削除してから `--resume` なしで実行してください。

### 翻訳せず差分だけ確認したい場合

```bash
# --dry-run を付けないと、検知した変更をマニフェストに書き込む
python3 tools/translation/sync-check.py --dry-run
python3 tools/translation/sync-status.py
```

## 注意事項

- すべてのツールは標準ライブラリのみで動作する (外部パッケージ不要。`sync-translate.py` も Gemini API を `urllib` で呼び出す)
- `sync-translate.py` は `git add` / `git commit` / `git push` を一切行わない。翻訳結果はワーキングツリー上の未ステージ変更として残る
- 書式整形ツールは同じファイルに対して複数回実行しても安全 (冪等)
- コードブロック (`----` / `....`) 内は書式整形の対象外
