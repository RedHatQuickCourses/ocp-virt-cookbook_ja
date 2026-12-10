---
name: translate-sync
description: Run the upstream → Japanese translation sync (tools/translation/sync-translate.py) end to end — preflight checks, dry-run, full run, resume, and post-run verification and review. Use when the user asks to translate upstream changes, run sync-translate, resume an interrupted translation, or check a finished translation run.
---

# 翻訳同期 (sync-translate) の実行と検証

ツールの詳細は `tools/translation/README.md`、仕様は `tools/translation/SYNC-SPEC.md`。
ここには、実行の判断基準と終了条件だけを書く。

## 費用と実行の判断

- `sync-translate.py` は `--dry-run` でも Gemini API を呼び出すため、料金がかかる。dry-run も本実行も、この会話でユーザーがはっきり依頼したときだけ実行する。依頼されていなければ、コマンドを示して確認を取る。
- `--dry-run` は訳文を表示しない (処理したブロック ID だけ)。訳の品質を確かめたいときは、数ファイルにパスを絞って本実行し、翻訳ブランチ上の差分を見る。本実行は、同じ名前のブランチがあると始められないため、続けて全体を実行するときは、試行分をコミットしてから `--branch translate/<日付>-full` のように別の名前を付ける。
- 既定は `--model gemini-4-hydrogen --thinking-level low`。ユーザーの指定がなければ変えない。

## 実行前の確認 (すべて満たしてから始める)

1. **ブランチ**: 翻訳ブランチ `translate/<日付>` は**現在のブランチから**作られる。翻訳の差分だけを PR にするため、ツールの修正などはあらかじめ main にマージしておき、最新の main から始める (`git switch main && git pull origin main`)。同じ日付のブランチがすでにある場合は、`--branch` で別の名前を付けるか、中断した実行なら `--resume` で再開する。
2. **ワーキングツリー**: `git status --porcelain` が空であること (未コミットの変更があると、本実行は中止される)。
3. **API キー**: キーは macOS のキーチェーン (サービス名 `GEMINI_API_KEY`) にある。キーがあるかどうかは `security find-generic-password -s GEMINI_API_KEY >/dev/null && echo ok` で確かめる (`-w` を付けない)。キーを表示したり、コマンドやファイルに直接書いたりしない。
4. **upstream**: `git remote get-url upstream` が英語版リポジトリを指していること (fetch はツールが自動で行う)。

## 実行

キーは、実行するたびにキーチェーンから環境変数に渡す:

```bash
set -o pipefail
GEMINI_API_KEY="$(security find-generic-password -s GEMINI_API_KEY -w)" \
  python3 tools/translation/sync-translate.py 2>&1 | tee /tmp/translate-$(date +%Y%m%d-%H%M).log
```

- 全体の翻訳は数十分かかる。Bash は `run_in_background` で実行し、完了の通知を待つ。`set -o pipefail` で translate の終了コードを受け取る。
- 最初の `TARGET` の行の SHA を控える。後の確認は、upstream がその後に進んでも同じ版で行うため、この SHA を `--upstream-ref` に渡す。
- 終了コードが 1 (`INCOMPLETE`、`HOLD`、`ERROR`、`Failed blocks` が残った) の場合と、中断した場合 (Ctrl+C は 130) は、下の表で片付けてから、同じコマンドに `--resume` を付けて再実行する (`paths`、`--upstream-ref`、`--branch`、`--dry-run` は付けない)。再開が記録したブランチに切り替えるときは、ワーキングツリーに未コミットの変更がないこと。進捗の記録 (`tools/translation/.translate-progress.json`) は手で消さない。成功した訳は記録から再利用するため、API を呼び直すのは失敗したブロックだけ。

| 残ったもの | 対応 |
|---|---|
| `INCOMPLETE` | そのまま `--resume` する (失敗したブロックだけを訳し直す) |
| `Failed blocks` (新規ページ) | 英語のまま書き出して `untranslated` で登録してある。`--resume` で訳す |
| `HOLD` | 日本語の統合された段落を英語に合わせて分けてから、`--resume` する |
| `ERROR ... changed after it was written` | 書き込んだ後に日本語が変わった。日本語を確かめて、翻訳のブランチでメッセージのとおり確定する (`sync-mark.py --upstream-ref <SHA> <file>`。登録の前に止まった新規ページは、先に `sync-init.py --upstream-ref <SHA> <file>`) か、元に戻して (新規ページは消して) から `--resume` する |
| `ERROR ... was restored to its content before the run` | マニフェストを新しい版に進めた後で、既存のページの日本語が書き込み前に戻った。日本語をその版の英語に合わせて直し、`sync-mark.py --upstream-ref <SHA> <file>` で確定してから `--resume` する |
| `ERROR ... (JA file not found)` | 日本語ファイルがない理由を確かめる (誤って消したなら Git で戻す) |

`UNTRACKED` (マニフェストにない日本語ファイルがあるため、新規ページを作らなかった) は失敗ではない。そのページを使うなら `sync-init.py` で登録し、次の実行で同期する。

## 完了の条件 (順に確認し、結果をユーザーに報告する)

1. **ログ**: 終了コードが 0。`INCOMPLETE`、`HOLD`、`ERROR`、`Failed blocks` がなく、プログレスファイルが消えていること。次の行は、対象のファイルを一覧にして報告する。
   - 確認が必要なもの: `WARNING` のすべて (`(review needed)` のもの、`unresolved reference`、`was replaced with EN`、`code inside the block did not match EN`、`had no matching JA line`、`may be read as a heading`、`duplicate headings`、`heading may belong to another section`、`still stale` など)、`REVIEW`、`TERMCHECK`
   - 周りで内容の重複や欠けを確かめるもの: `MERGED`、`SPLIT`、`RETRANSLATE`、`REFSKIP`、`DEDUP`
   - 起きたことの記録: `SETEXT`、`TERMFIX`、`HEADFIX`、`POSTFIX`、`REPAIRED`、`UNTRACKED`、`NOTE`
   - インライン check の行 (`OUTDATED`、`NEW`、`REMOVED`、`MOVED`、`RENAMED`、`MISSING`、`STALE`、`UNTRANSLATED`、`NEW PAGE`、`DELETED PAGE`) は、この実行で反映したものの一覧。`MISSING` と `STALE` は以前の訳の欠けを見つけたもので、報告に含める

   再開したときの `SKIP <file> (already finalized)` は、確定済みのファイルを飛ばした表示で、問題ではない。旧ツールの `MARKED`、`PENDING`、`SKIP ... (JA file not found)`、翻訳の中の `CODEFIX` は出ない。
2. **カバレッジ**: `python3 tools/translation/sync-check.py --dry-run --upstream-ref <TARGET の SHA>` (範囲を指定した実行では、その範囲も渡す) で、`OUTDATED`、`NEW`、`REMOVED`、`MOVED`、`RENAMED`、`MISSING`、`UNTRANSLATED`、`STALE`、`REVIEW`、`HOLD`、`NEW PAGE`、`DELETED PAGE` が出ないこと。`--upstream-ref` を付けないと、実行の後に upstream で増えた変更も出る。ただし、翻訳のログで説明できるものは残ってよい: 翻訳が `UNTRACKED` と報告したページ (手で訳したページを登録していない) の `NEW PAGE` と、`WARNING <module>/nav.adoc not found upstream` で残した nav.adoc の `DELETED PAGE`。それ以外が残れば問題として扱う。
   - `STALE` が残ったもの (翻訳のログでは `WARNING ... still stale (review needed)`): 日本語を手で直してから、`sync-mark.py --upstream-ref <TARGET の SHA> <file>` で確定し直す。
   - `UNTRANSLATED` が残ったもの (新規ページの失敗ブロック): `--resume` か次の実行で訳す。
3. **構造**: `python3 tools/translation/validate-structure.py --strict` の終了コードが 0 で、違反も `not checked` も出ないこと。範囲を指定した実行では、範囲に残った日本語のページ (マニフェストのキー) を渡す。upstream で削除されたページはファイルもマニフェストのエントリも消えているため、渡すと `Error: <path> not found` (終了コード 2) になる。`upstream_path` で英語のパスを指定した場合も、日本語のパスに直して渡す。削除だけの範囲なら、調べるページはない。違反が出たら、英語の段落と 1 対 1 になるように日本語を直す。コードブロックの内容はここでは比べない (手順 7 の `check-code.py` で調べる)。
4. **重複**: `python3 tools/translation/find-duplicates.py` で、翻訳で追加された行が同じファイル内で重複していないか調べる。重複は、照合の取り違え (手がかりのない箇条書きなど) で起きることが多く、近くで別の項目が欠落している。英語の原文と比べて直す。英語自体が重複している場合 (nav.adoc の同じ xref など) はそのままにする。
5. **整形**: `convert-fullwidth-parens.py --dry-run`、`add-jp-lat-spaces.py --dry-run`、`add-link-macro.py --dry-run` の結果が 0 件であること。翻訳は今回訳したブロックだけを整形するため、0 件にならない場合は、今回の差分によるものかを確かめてから直す。
6. **用語**: 訳語の正本は `sync-translate.py` の `_TERM_GLOSSARY` と `_KATAKANA_STYLE`。変更したページを対象に `python3 tools/translation/check-terms.py --changed main` を実行し、0 件であること (未追跡の新規ページも含む)。翻訳の実行時に機械的に直せるものは直してあるため、残るのは見出しの中のもの (`見出しの中なので手で直す`) と、原文を見て直すもの (`原文を見て手で直す`。例: 「ストレージクラス」は原文のスペースの有無で `StorageClass` か `Storage Class` に)。翻訳は保持したブロックの用語を直さないため、変えたファイルの以前からの問題も出る。直すか、理由を添えて報告する。見出しを直すときは、その見出しへのページ内参照 (`<<_...>>`) がないか確かめる。規則にできない誤訳 (reconcile を「調整」と訳すなど) はレビューで確認する。
7. **コード**: `python3 tools/translation/check-code.py --changed main` を実行する。英語原文が変わっていないコードブロックは日本語のまま残るため、以前の翻訳で崩れたコードはここで見つける。`空白だけ違う` ものは `--fix-whitespace` で直す。`直前の行が見出しとして読まれる` ものは `--fix` で直す (`[source,text]` を補う)。`内容が違う` ものは、前後の本文も原文と比べてから、そのページを指定して `--fix` で直す (原文が更新されたのに訳が古いままのことがある)。`--fix` と `--fix-whitespace` はページの中の直せるものをすべて直すため、意図して直した図があるページでは使わず、手で直す。`自動では直せない` ものと、コードブロックの数が違うページは、原文と比べて手で直す。`sync-init.py` で manifest を作り直した後は、`--changed` を付けずに全体を調べる。
8. **罫線図**: `python3 tools/translation/check-diagrams.py --upstream-ref <TARGET の SHA> <今回翻訳したファイル>` で、直す必要のある枠がないこと (終了コード 0)。`upstream にもあり` の行は upstream の問題なので終了コードに入らない。日本語版で直した図は `check-code.py` が EN とのずれとして報告し続けるが、`--fix` や `--fix-whitespace` で戻さない。図の中は英語のままにする。引数なしで実行すると modules/ 全体を調べる (翻訳と関係のない既存のずれも出る)。
9. **ビルド**: `npm run build` が成功すること。
10. **レビュー**: 変更したファイルをモジュールごとに分け、`ja-translation-reviewer` サブエージェントを並列で起動してレビューする。次の点は必ず確認する。
   - `<<...>>` で項目を並べた目次 (例: `modules/getting-started/pages/install-openshift-virtualization.adoc`) に、重複や欠けがないか
   - `MERGED` のブロックの周りと、`find-duplicates.py` が出した行の周りで、内容が重複または欠落していないか
   - `SPLIT` で分割したブロックと、`RETRANSLATE`、`REVIEW` で英語から訳したブロックが、英語と対応しているか
   - `WARNING duplicate headings` と `heading may belong to another section` が出たファイルの見出しの構成

問題が見つかったら、日本語ファイルを直接直す。そのときは、EN と JA のブロックを 1 対 1 に保つ (段落を結合しない、空行を消さない)。結合すると、次回の同期で照合がずれて、内容の重複や欠落の原因になるため。

## 終わったら

- コミット、push、PR の作成は、ユーザーに依頼されたときだけ行う。PR を作るときは `gh pr create --repo RedHatQuickCourses/ocp-virt-cookbook_ja` とする。
- PR の説明には、翻訳したファイル数、上の各チェックの結果、レビューで指摘された点とその対応を書く。コミットメッセージと PR のタイトル・説明は英語で書く (CLAUDE.md の Git Workflow)。
