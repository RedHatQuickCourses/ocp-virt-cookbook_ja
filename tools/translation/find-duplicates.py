#!/usr/bin/env python3
"""翻訳で追加された行のうち、同じファイル内に同じ行がすでにあるものを報告する。

照合の手がかり (アンカーや英数字の語) がない箇条書きなどで、sync-translate.py
が日本語ブロックと英語ブロックを取り違えると、既存の訳と同じ内容が重複して
挿入され、その近くで別の項目が欠落する。重複している行の周辺を、英語の原文と
比べて確認する。

upstream の英語自体が重複している場合 (例: nav.adoc に同じ xref が 2 回ある)
も報告されるので、英語の原文を見て判断する。

使い方:
  # main との差分で追加された行と、未追跡の新規ページを調べる
  python3 tools/translation/find-duplicates.py

  # 比較の基準を指定する
  python3 tools/translation/find-duplicates.py --base translate/2026-12-02
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys

# 区切り行、属性行、コールアウト、短い行 (「出力例:」など) は比較しない
_RE_IGNORE = re.compile(
    r"^(\s*|-{4,}|\.{4,}|={4,}|\|===|\+|\[.*\]|<\d+>.*|.{0,12})$"
)
_RE_CODE_DELIM = re.compile(r"^(-{4,}|\.{4,})$")


def duplicated_added_lines(
    lines: list[str], added: set[str]
) -> dict[str, list[int]]:
    """``added`` に含まれ、ファイル内に 2 回以上現れる行と、その行番号を返す。

    コードブロック (``----`` / ``....``) の中は対象外。
    """
    seen: dict[str, list[int]] = {}
    in_code = False
    for n, line in enumerate(lines, 1):
        if _RE_CODE_DELIM.match(line):
            in_code = not in_code
            continue
        if in_code or _RE_IGNORE.match(line):
            continue
        seen.setdefault(line, []).append(n)
    return {
        line: nums for line, nums in seen.items()
        if len(nums) > 1 and line in added
    }


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, encoding="utf-8",
        check=True,
    ).stdout


def _git_paths(*args: str) -> list[str]:
    """``-z`` 付きの git コマンドの出力を NUL で区切ってパスのリストにする。

    改行区切りの出力では、空白を含むパスが分割され、非 ASCII 文字を含む
    パスは引用・エスケープされるため、実際のファイルを開けない。
    """
    return [p for p in _git(*args).split("\0") if p]


def target_files(base: str, paths: list[str]) -> tuple[list[str], list[str]]:
    """調べるファイルを ``(変更されたファイル, 未追跡のファイル)`` で返す。

    翻訳で新しく作られたページは、ステージするまで未追跡のため
    ``git diff`` には現れない。未追跡のファイルは全行を追加行として扱う。
    """
    changed = _git_paths("diff", "-z", "--name-only", base, "--", *paths)
    untracked = _git_paths(
        "ls-files", "-z", "--others", "--exclude-standard", "--", *paths
    )
    return (
        [p for p in changed if p.endswith(".adoc")],
        [p for p in untracked if p.endswith(".adoc")],
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--base", default="main", help="比較の基準 (デフォルト: main)")
    parser.add_argument("paths", nargs="*", default=["modules"], help="対象 (デフォルト: modules)")
    args = parser.parse_args()

    changed, untracked = target_files(args.base, args.paths)
    found = 0
    for path in changed + untracked:
        try:
            with open(path, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except FileNotFoundError:
            continue  # 削除されたファイル
        if path in untracked:
            added = set(lines)
        else:
            diff = _git("diff", "-U0", args.base, "--", path)
            added = {
                line[1:] for line in diff.splitlines()
                if line.startswith("+") and not line.startswith("+++")
            }
        for line, nums in duplicated_added_lines(lines, added).items():
            print(f"{path}:{','.join(map(str, nums))}: {line[:100]}")
            found += 1

    print(f"\n{found} duplicated lines found" if found else "no duplicated lines found")
    sys.exit(1 if found else 0)


if __name__ == "__main__":
    main()
