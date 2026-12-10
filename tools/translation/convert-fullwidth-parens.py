#!/usr/bin/env python3
"""全角括弧 (（）) を半角括弧 (()) に変換する。

AsciiDoc (.adoc) ファイルを対象に、全角の（および）を半角の ( および ) に
変換する。コードブロック (---- / ....) 内とバッククォートの中は変更しない。
"""

import argparse
import os
import re
import sys


# バッククォートで囲んだコード (二重バッククォートを含む)。add-jp-lat-spaces.py と同じ
_code_span = re.compile(r"``.+?``|`[^`\n]+`")


def _convert(line: str) -> str:
    """バッククォートの範囲の外の全角括弧を半角にする。"""
    out = []
    pos = 0
    for m in _code_span.finditer(line):
        out.append(line[pos:m.start()].replace("（", "(").replace("）", ")"))
        out.append(m.group(0))
        pos = m.end()
    out.append(line[pos:].replace("（", "(").replace("）", ")"))
    return "".join(out)


def process_lines(lines: list[str]) -> tuple[list[str], list[tuple[int, str, str]]]:
    """行のリスト (改行コードつき) を処理し、新しい行のリストと変更箇所を返す。

    保護する範囲は、渡した行の中だけで判定する (先頭はどのブロックの中でもない
    とみなす)。改行コードは行ごとに保つ。
    """
    in_block = False
    block_delim = None
    new_lines: list[str] = []
    diffs: list[tuple[int, str, str]] = []

    for lineno, line in enumerate(lines, 1):
        raw = line.rstrip("\n").rstrip("\r")

        if not in_block:
            if re.match(r"^(-{4,}|\.{4,})$", raw):
                in_block = True
                block_delim = raw
                new_lines.append(line)
                continue
        else:
            # 開始と同じ長さのデリミタでだけ閉じる (----- の中の ---- はコード)
            if raw == block_delim:
                in_block = False
                block_delim = None
            new_lines.append(line)
            continue

        processed = _convert(raw)
        if processed != raw:
            diffs.append((lineno, raw, processed))
            ending = line[len(raw) :]
            new_lines.append(processed + ending)
        else:
            new_lines.append(line)

    return new_lines, diffs


def process_file(filepath: str, *, dry_run: bool = False) -> list[tuple[int, str, str]]:
    """ファイルを処理し、変更箇所のリストを返す。"""
    # newline="" で読み書きし、CRLF の行の改行コードを保つ
    with open(filepath, "r", encoding="utf-8", newline="") as f:
        lines = f.readlines()

    new_lines, diffs = process_lines(lines)

    if diffs and not dry_run:
        with open(filepath, "w", encoding="utf-8", newline="") as f:
            f.writelines(new_lines)

    return diffs


def _collect_files(paths: list[str]) -> list[str]:
    """ファイルを集める (SYNC-SPEC 7「ファイルの収集」。同じファイルは 1 回だけ)。"""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from _lib.common import _collect_files as collect

    return collect(paths)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", default=["modules"], help="処理対象のファイルまたはディレクトリ (デフォルト: modules/)")
    parser.add_argument("--dry-run", action="store_true", help="変更を適用せず差分のみ表示する")
    args = parser.parse_args()

    files = _collect_files(args.paths)
    if not files:
        print("対象ファイルが見つかりません。", file=sys.stderr)
        sys.exit(1)

    total_changes = 0
    modified_files = 0

    for filepath in files:
        diffs = process_file(filepath, dry_run=args.dry_run)
        if diffs:
            modified_files += 1
            total_changes += len(diffs)
            rel = os.path.relpath(filepath)
            if args.dry_run:
                print(f"\n{rel}: {len(diffs)} changes")
                for lineno, old, new in diffs:
                    print(f"  L{lineno}:")
                    print(f"    - {old}")
                    print(f"    + {new}")
            else:
                print(f"{rel}: {len(diffs)} lines")

    action = "would be modified" if args.dry_run else "modified"
    print(f"\n{modified_files} files {action}, {total_changes} lines changed")


if __name__ == "__main__":
    main()
