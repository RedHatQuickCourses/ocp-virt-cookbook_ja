#!/usr/bin/env python3
"""日本語文字とアルファベット/数字の間に半角スペースを挿入する。

AsciiDoc (.adoc) ファイルを対象に、日本語文字 (ひらがな・カタカナ・漢字) と
ラテン文字/数字 (a-zA-Z0-9) が隣接する箇所に半角スペースを挿入して可読性を
向上させる。

また、半角括弧 ( の前および ) の後に半角スペースを挿入する。
ただし括弧前後が空白・括弧・句読点の場合はスキップする。

全角スペース (U+3000) は半角スペースに変換する。

句点 (。) と読点 (、) の前の空白は取り除く (「(例) 。」→「(例)。」)。


コードブロック (---- / ....) 内およびバッククォート内のコンテンツは変更しない。
バッククォートと日本語文字の境界にはスペースを挿入する。
"""

import argparse
import glob
import os
import re
import sys

JP_RANGE = "[぀-ゟ゠-ヿ一-鿿]"
LAT_RANGE = "[a-zA-Z0-9]"

_jp_lat = re.compile(f"({JP_RANGE})({LAT_RANGE})")
_lat_jp = re.compile(f"({LAT_RANGE})({JP_RANGE})")
_jp_re = re.compile(JP_RANGE)
# 句読点・開き括弧の直後の ( にはスペースを入れない (「機能し、 (」を防ぐ)
_before_paren = re.compile(r"([^\s(、。「『【])\(")
_after_paren = re.compile(r"\)([^\s).,;:!?。、」』】*>])")
# 句読点の前の空白 (行頭のインデントは除く)
_before_ja_punct = re.compile(r"(?<=\S)[ \t]+(?=[。、])")
_leading_before_ja_punct = re.compile(r"^[ \t]+(?=[。、])")
# 空白の直前で終わる [...] のない URL。Asciidoctor はこの URL を空白の手前で
# 終わるものとしてリンクにする。空白を取ると 。 以降も URL に含めてしまう
_bare_url_end = re.compile(r"(?:https?|ftp|irc|file)://[^\s\[\]]*$")
# バッククォートで囲んだコード (二重バッククォートを含む)
_code_span = re.compile(r"``.+?``|`[^`\n]+`")


def _drop_space_before_punct(text: str) -> str:
    return _before_ja_punct.sub(
        lambda m: m.group(0) if _bare_url_end.search(text, 0, m.start()) else "", text
    )


def _add_spaces(text: str) -> str:
    text = text.replace("　", " ")
    text = _jp_lat.sub(r"\1 \2", text)
    text = _lat_jp.sub(r"\1 \2", text)
    text = _before_paren.sub(r"\1 (", text)
    text = _after_paren.sub(r") \1", text)
    text = _drop_space_before_punct(text)
    return text


def _process_line(line: str) -> str:
    spans = list(_code_span.finditer(line))
    if not spans:
        return _add_spaces(line)
    result = ""
    pos = 0
    for m in spans:
        prose = _add_spaces(line[pos:m.start()])
        if pos:
            prose = _after_code(prose)
        result += prose
        if result and _jp_re.match(result[-1]):
            result += " "
        result += m.group(0)
        pos = m.end()
    return result + _after_code(_add_spaces(line[pos:]))


def _after_code(prose: str) -> str:
    """閉じたバッククォートの直後の本文。「 。」「 、」の空白を取り除き、
    日本語が続くなら空白を入れる。"""
    prose = _leading_before_ja_punct.sub("", prose)
    if prose and _jp_re.match(prose[0]):
        return " " + prose
    return prose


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

        processed = _process_line(raw)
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
    files: list[str] = []
    for p in paths:
        if os.path.isdir(p):
            files.extend(sorted(glob.glob(os.path.join(p, "**", "*.adoc"), recursive=True)))
        elif os.path.isfile(p):
            files.append(p)
        else:
            print(f"Warning: '{p}' is not a valid file or directory", file=sys.stderr)
    return files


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
