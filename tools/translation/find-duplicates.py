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

重複があれば終了コード 1。Git の実行に失敗した場合 (存在しない --base など) と、
作業ツリーにないパスを指定した場合は、終了コード 2。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

# 区切り行、属性行、コールアウト、短い行 (「出力例:」など) は比較しない
_RE_IGNORE = re.compile(
    r"^(\s*|-{4,}|\.{4,}|={4,}|\|===|\+|\[.*\]|<\d+>.*|.{0,12})$"
)
# コードブロックのデリミタ (行末の空白は可)
_RE_CODE_DELIM = re.compile(r"^(-{4,}|\.{4,})\s*$")


class GitError(RuntimeError):
    """Git の実行の失敗。メッセージに Git の標準エラーを含む。"""


def duplicated_added_lines(
    lines: list[str], added: set[str]
) -> dict[str, list[int]]:
    """``added`` に含まれ、ファイル内に 2 回以上現れる行と、その行番号を返す。

    コードブロックの中は対象外。ブロックは ``-`` か ``.`` が 4 つ以上だけの行
    (行末の空白は可) で始まり、同じ文字列の行で閉じる。中にある別の形の
    デリミタ (``----`` の中の ``....``) はブロックの中身 (SYNC-SPEC 7.8)。
    """
    seen: dict[str, list[int]] = {}
    fence: str | None = None
    for n, line in enumerate(lines, 1):
        if fence is None:
            if _RE_CODE_DELIM.match(line):
                fence = line.rstrip()
                continue
        else:
            if _RE_CODE_DELIM.match(line) and line.rstrip() == fence:
                fence = None
            continue
        if _RE_IGNORE.match(line):
            continue
        seen.setdefault(line, []).append(n)
    return {
        line: nums for line, nums in seen.items()
        if len(nums) > 1 and line in added
    }


def _git(*args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args], capture_output=True, text=True, encoding="utf-8",
        )
    except OSError as e:
        raise GitError(f"git {' '.join(args)} could not be run: {e}") from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() \
            or f"exit code {result.returncode}"
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout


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

    # 検査を始められない場合は終了コード 2 (SYNC-SPEC 7 の終了コード)。
    # pathspec の記号を使った引数 (:(glob)...、*.adoc など) は Git に任せる
    for path in args.paths:
        if _is_literal_path(path) and not os.path.exists(path):
            _error(f"{path} not found")
    try:
        found = _report(args.base, args.paths)
    except GitError as e:
        _error(str(e))

    print(f"\n{found} duplicated lines found" if found else "no duplicated lines found")
    sys.exit(1 if found else 0)


def _report(base: str, paths: list[str]) -> int:
    """重複した追加行を表示し、その種類の数を返す。"""
    changed, untracked = target_files(base, paths)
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
            diff = _git("diff", "-U0", base, "--", path)
            added = {
                line[1:] for line in diff.splitlines()
                if line.startswith("+") and not line.startswith("+++")
            }
        for line, nums in duplicated_added_lines(lines, added).items():
            print(f"{path}:{','.join(map(str, nums))}: {line[:100]}")
            found += 1
    return found


def _is_literal_path(path: str) -> bool:
    """pathspec の記号 (先頭の ``:``、``*`` ``?`` ``[``) を使わない引数か。"""
    return not path.startswith(":") and not any(c in path for c in "*?[")


def _error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
