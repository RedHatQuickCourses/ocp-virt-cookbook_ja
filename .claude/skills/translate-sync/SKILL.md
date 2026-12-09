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

1. **ブランチ**: 翻訳ブランチ `translate/<日付>` は**現在のブランチから**作られる。翻訳の差分だけを PR にするため、ツールの修正などはあらかじめ main にマージしておき、最新の main から始める (`git switch main && git pull origin main`)。同じ日付のブランチがすでにある場合は、`--branch` で別の名前を付けるか、`--resume` で再開する。
2. **ワーキングツリー**: `git status --porcelain` が空であること (未コミットの変更があると、本実行は中止される)。
3. **API キー**: キーは macOS のキーチェーン (サービス名 `GEMINI_API_KEY`) にある。キーがあるかどうかは `security find-generic-password -s GEMINI_API_KEY >/dev/null && echo ok` で確かめる (`-w` を付けない)。キーを表示したり、コマンドやファイルに直接書いたりしない。
4. **upstream**: `git remote get-url upstream` が英語版リポジトリを指していること (fetch はツールが自動で行う)。

## 実行

キーは、実行するたびにキーチェーンから環境変数に渡す:

```bash
GEMINI_API_KEY="$(security find-generic-password -s GEMINI_API_KEY -w)" \
  python3 tools/translation/sync-translate.py 2>&1 | tee /tmp/translate-$(date +%Y%m%d-%H%M).log
```

- 全体の翻訳は数十分かかる。Bash は `run_in_background` で実行し、完了の通知を待つ。
- 中断した場合や、終了時に SKIP が残った場合は、同じコマンドに `--resume` を付けて再実行する。進捗の記録 (`tools/translation/.translate-progress.json`) は手で消さない。

## 完了の条件 (順に確認し、結果をユーザーに報告する)

1. **ログ**: 最後に `MARKED` が出ていて、SKIP が残っていないこと。`WARNING` (`unresolved reference`、`still lacks`、`translated code did not match EN`、`code inside the block did not match EN`、`was replaced with EN`、`had no matching JA line`、`may be read as a heading` を含む)、`CODEFIX`、`TERMCHECK`、`SETEXT`、`DEDUP`、`MERGED`、`SPLIT`、`MISSING`、`STALE`、`REFSKIP`、`RETRANSLATE` の各行は、対象のファイルを一覧にして報告する。
2. **カバレッジ**: `python3 tools/translation/sync-check.py --dry-run` を実行し、今回翻訳したファイルに `MISSING`、`STALE`、`UNTRANSLATED`、`HOLD` が残っていないこと。
3. **構造**: `python3 tools/translation/validate-structure.py` でエラーが出ないこと。
4. **重複**: `python3 tools/translation/find-duplicates.py` で、翻訳で追加された行が同じファイル内で重複していないか調べる。重複は、照合の取り違え (手がかりのない箇条書きなど) で起きることが多く、近くで別の項目が欠落している。英語の原文と比べて直す。英語自体が重複している場合 (nav.adoc など) はそのままにする。
5. **整形**: `convert-fullwidth-parens.py --dry-run`、`add-jp-lat-spaces.py --dry-run`、`add-link-macro.py --dry-run` の結果が 0 件であること。
6. **用語**: 訳語の正本は `sync-translate.py` の `_TERM_GLOSSARY` と `_KATAKANA_STYLE`。変更したページを対象に `python3 tools/translation/check-terms.py --changed main` を実行し、0 件であること (未追跡の新規ページも含む)。翻訳の実行時に機械的に直せるものは直してあるため、残るのは見出しの中のもの (`見出しの中なので手で直す`) と、原文を見て直すもの (`原文を見て手で直す`。例: 「ストレージクラス」は原文のスペースの有無で `StorageClass` か `Storage Class` に)。見出しを直すときは、その見出しへのページ内参照 (`<<_...>>`) がないか確かめる。規則にできない誤訳 (reconcile を「調整」と訳すなど) はレビューで確認する。
7. **コード**: `python3 tools/translation/check-code.py --changed main` を実行する。英語原文が変わっていないコードブロックは日本語のまま残るため、以前の翻訳で崩れたコードはここで見つける。`空白だけ違う` ものは `--fix-whitespace` で直す。`直前の行が見出しとして読まれる` ものは `--fix` で直す (`[source,text]` を補う)。`内容が違う` ものは、前後の本文も原文と比べてから、そのページを指定して `--fix` で直す (原文が更新されたのに訳が古いままのことがある。`--fix` はページの中の直せるものをすべて直す)。`自動では直せない` ものと、コードブロックの数が違うページは、原文と比べて手で直す。`sync-init.py` で manifest を作り直した後は、`--changed` を付けずに全体を調べる。
8. **罫線図**: `python3 tools/translation/check-diagrams.py <今回翻訳したファイル>` で、直す必要のある枠がないこと (終了コード 0)。`upstream にもあり` の行は upstream の問題なので日本語版では直さない。図の中は英語のままにする。引数なしで実行すると modules/ 全体を調べる (翻訳と関係のない既存のずれも出る)。
9. **ビルド**: `npm run build` が成功すること。
10. **レビュー**: 変更したファイルをモジュールごとに分け、`ja-translation-reviewer` サブエージェントを並列で起動してレビューする。次の点は必ず確認する。
   - `modules/getting-started/pages/install-openshift-virtualization.adoc` の目次に、重複した項目がないか
   - `MERGED` と判定されたブロックの周辺で、内容が重複または欠落していないか
   - `SPLIT` で分割したブロックと `RETRANSLATE` で訳し直したブロックが、英語と対応しているか
   - `WARNING duplicate headings` が出たファイルの見出しの構成

問題が見つかったら、日本語ファイルを直接直す。そのときは、EN と JA のブロックを 1 対 1 に保つ (段落を結合しない、空行を消さない)。結合すると、次回の同期で照合がずれて、内容の重複や欠落の原因になるため。

## 終わったら

- コミット、push、PR の作成は、ユーザーに依頼されたときだけ行う。PR を作るときは `gh pr create --repo RedHatQuickCourses/ocp-virt-cookbook_ja` とする。
- PR の説明には、翻訳したファイル数、上の各チェックの結果、レビューで指摘された点とその対応を書く。コミットメッセージと PR のタイトル・説明は英語で書く (CLAUDE.md の Git Workflow)。
