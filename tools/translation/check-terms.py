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
かける。見出しの中のものと ``_TERM_CHECKS`` のものは直さずに報告する。
報告するものが残れば終了コード 1。
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys

_TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _TOOL_DIR)

from _lib.formatting import format_paths  # noqa: E402
from _lib.terms import adoc_files, find_issues, fix_paths  # noqa: E402


def _load_rules():
    spec = importlib.util.spec_from_file_location(
        "sync_translate", os.path.join(_TOOL_DIR, "sync-translate.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._TERM_FIXES, mod._TERM_CHECKS, mod._COMMENT_LANGS


def _changed_files(base: str) -> list[str]:
    """``base`` から変えた ``modules/`` 配下の .adoc (未追跡の新規ページを含む)。

    パスは NUL 区切りで読む (改行区切りだと、日本語を含むパスが引用符で
    囲まれてエスケープされ、実際のパスと一致しない)。
    """
    out: set[str] = set()
    for cmd in (
        ["git", "diff", "--name-only", "-z", base, "--", "modules"],
        ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", "modules"],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True, check=True)
        out.update(p for p in r.stdout.split("\0") if p.endswith(".adoc"))
    return sorted(p for p in out if os.path.isfile(p))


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
        args.paths = _changed_files(args.changed)
        if not args.paths:
            print(f"{args.changed} から変えたページはありません")
            return 0

    fixes, checks, comment_langs = _load_rules()
    if args.fix:
        changed = fix_paths(args.paths, fixes, comment_langs)
        if changed:
            format_paths(sorted(changed))
        for path, count in sorted(changed.items()):
            print(f"TERMFIX     {path} ({count})")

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
