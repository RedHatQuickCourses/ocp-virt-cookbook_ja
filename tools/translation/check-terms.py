#!/usr/bin/env python3
"""日本語の本文から、用語集に反する表記を探す (``--fix`` で直す)。

規則は ``sync-translate.py`` の ``_TERM_FIXES`` (機械的に直せるもの) と
``_TERM_CHECKS`` (文脈によるため報告だけするもの) にある。対象にする範囲
(コードやバッククォートを除くなど) は ``_lib/terms.py`` を参照。

使い方:
    python3 tools/translation/check-terms.py                 # modules/ 全体を検査
    python3 tools/translation/check-terms.py modules/storage # 一部だけ
    python3 tools/translation/check-terms.py --fix           # 直せるものを直す
    python3 tools/translation/check-terms.py --changed main  # main から変えたページだけ

``--fix`` は直したファイルに書式整形 (全角括弧の半角化、和欧間スペース) も
かける。直したことでコードブロックの直前の行が setext 形式の見出しになる
もの (``想定される出力:`` → ``出力例:``) には、同期の手順 10b と同じく
``[source,text]`` を補う。見出しの中のものと ``_TERM_CHECKS`` のものは直さずに
報告する。
報告するものが残れば終了コード 1。``--changed`` の Git の実行に失敗した場合と、
対象の .adoc がない場合は、検査を始められないため終了コード 2。
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys

_TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _TOOL_DIR)

from _lib.formatting import format_paths  # noqa: E402
from _lib.git_utils import GitError, changed_adoc_files  # noqa: E402
from _lib.terms import adoc_files, find_issues, fix_paths  # noqa: E402


def _load_sync_translate():
    spec = importlib.util.spec_from_file_location(
        "sync_translate", os.path.join(_TOOL_DIR, "sync-translate.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _setext_delims(st, path: str) -> set[int]:
    with open(path, encoding="utf-8", newline="") as fh:
        return set(st._setext_title_delims(fh.read().split("\n")))


def _guard_new_setext_titles(st, path: str, before: set[int]) -> None:
    """``--fix`` で setext 形式の見出しになった行の後に ``[source,text]`` を補う。

    直す前から見出しの形だったもの (``----`` を下線にした本物の見出しなど) は
    変えない。用語の修正と書式整形は行の数を変えないので、位置で比べられる。
    """
    with open(path, encoding="utf-8", newline="") as fh:
        lines = fh.read().split("\n")
    added = [i for i in st._setext_title_delims(lines) if i not in before]
    if not added:
        return
    for i in reversed(added):
        cr = "\r" if lines[i].endswith("\r") else ""
        lines.insert(i, st.SETEXT_GUARD_ATTR + cr)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("\n".join(lines))
    for k, i in enumerate(added):
        print(f"SETEXT      {path}:{i + 1 + k} ({st.SETEXT_GUARD_ATTR} added so that "
              "the line above the code block is not read as a heading)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="日本語の本文から、用語集に反する表記を探す"
    )
    parser.add_argument(
        "paths", nargs="*", default=["modules"],
        help=".adoc ファイルかディレクトリ (既定: modules)",
    )
    parser.add_argument(
        "--changed", metavar="BASE",
        help="BASE (例: main) から変えた modules/ 配下のページだけを対象にする",
    )
    parser.add_argument(
        "--fix", action="store_true",
        help="機械的に直せるものを直す (見出しの中は直さない)",
    )
    args = parser.parse_args(argv)

    if args.changed:
        if args.paths != ["modules"]:
            parser.error("--changed とパスは同時に指定できません")
        try:
            args.paths = changed_adoc_files(args.changed)
        except GitError as e:
            # 検査を始められない (SYNC-SPEC 7 の終了コード)
            print(f"Error: {e}", file=sys.stderr)
            return 2
        if not args.paths:
            print(f"{args.changed} から変えたページはありません")
            return 0
    missing = [p for p in args.paths if not os.path.exists(p)]
    if missing:
        parser.error("見つかりません (リポジトリのルートで実行しているか確かめる): "
                     + ", ".join(missing))
    if not adoc_files(args.paths):
        print("対象の .adoc ファイルがありません")
        return 2

    st = _load_sync_translate()
    fixes, checks, comment_langs = st._TERM_FIXES, st._TERM_CHECKS, st._COMMENT_LANGS
    if args.fix:
        before = {path: _setext_delims(st, path) for path in adoc_files(args.paths)}
        changed = fix_paths(args.paths, fixes, comment_langs)
        if changed:
            format_paths(sorted(changed))
        for path, count in sorted(changed.items()):
            print(f"TERMFIX     {path} ({count})")
            _guard_new_setext_titles(st, path, before.get(path, set()))

    total = 0
    for path in adoc_files(args.paths):
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        for issue in find_issues(text, fixes, checks, comment_langs):
            total += 1
            note = {
                "fix": "--fix で直せる",
                "heading": "見出しの中なので手で直す",
                "check": "原文を見て手で直す",
            }[issue.kind]
            print(
                f"{path}:{issue.line}: 「{issue.found}」→ {issue.expected} "
                f"({note})"
            )
    if total:
        print(f"\n{total} 件")
        return 1
    print("用語集に反する表記は見つかりませんでした")
    return 0


if __name__ == "__main__":
    sys.exit(main())
