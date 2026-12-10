#!/usr/bin/env python3
"""読点などの直後にある URL の前に link: を付ける。

Asciidoctor は、行頭・空白・< > ( ) [ ] ; " ' の直後にある URL だけを
自動でリンクにする。「詳細は、https://...[説明,window=_blank] を参照」の
ように読点などの直後に URL を書くと、リンクにならず
「https://...[説明,window=_blank]」がそのまま表示される。英語の原文の
「see https://...[...]」を訳したときに起こりやすい。

そこで、非 ASCII 文字 (読点、括弧、ひらがななど) の直後にある URL に
link: を付ける。[...] のない URL には [] も付ける (link: マクロは [] がないと
リンクにならない)。自動でリンクになる文字はすべて ASCII なので、非 ASCII
文字の直後の URL は必ず崩れている。ASCII の記号 (: = | * など) の直後は、
属性・テーブル・書式の記法と区別できないので変更しない。

コードブロック (---- / ....)、パススルー (++++)、コメント (//// と // の行)、
バッククォート内は変更しない。
"""

import argparse
import glob
import os
import re
import sys

_BLOCK_DELIM = re.compile(r"^(-{4,}|\.{4,}|\+{4,}|/{4,})$")
# 非 ASCII 文字の直後の URL。[...] 付きならターゲットは [ の前まで
# (Asciidoctor と同じく空白と角括弧を含まない)
_URL_WITH_TEXT = re.compile(r"(?<=[^\x00-\x7f])((?:https?|ftp|irc|file)://[^\s\[\]]+\[)")
# [...] のない URL の候補。空白・角括弧・< > ・非 ASCII 文字の手前まで
_BARE_URL = re.compile(r"(?<=[^\x00-\x7f])((?:https?|ftp|irc|file)://[^\s\[\]<>\x80-\U0010ffff]+)")
# URL の終わりとみなす文字: 空白、< > ]、全角の句読点・括弧・記号 (U+3000-303F、
# U+FF00-FFEF)、行末。ほかの非 ASCII 文字 (仮想化 など) が続く URL は、どこまで
# が URL か分からない (/wiki/仮想化 のようにパスが続くことがある) ので変えない
_URL_STOP = re.compile(r"[\s<>\]\u3000-\u303f\uff00-\uffef]|$")
# 末尾の , . ? ! ) は URL に含めない (Asciidoctor と同じ)
_URL_TRAILING = ",.?!)"
# バッククォートで囲んだコード (二重バッククォートを含む)
_CODE_SPAN = re.compile(r"``.+?``|`[^`\n]+`")


def _link_bare_url(m: re.Match) -> str:
    url = m.group(1)
    rest = m.string[m.end():]
    if rest.startswith("[") or not _URL_STOP.match(rest):
        return url
    core = url.rstrip(_URL_TRAILING)
    if core.endswith("://"):
        return url
    return f"link:{core}[]{url[len(core):]}"


def _fix_text(text: str) -> str:
    text = _URL_WITH_TEXT.sub(r"link:\1", text)
    return _BARE_URL.sub(_link_bare_url, text)


def _process_line(line: str) -> str:
    if line.startswith("//"):
        return line
    out: list[str] = []
    pos = 0
    for m in _CODE_SPAN.finditer(line):
        out.append(_fix_text(line[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_fix_text(line[pos:]))
    return "".join(out)


def process_lines(lines: list[str]) -> tuple[list[str], list[tuple[int, str, str]]]:
    """行のリスト (改行コードつき) を処理し、新しい行のリストと変更箇所を返す。

    保護する範囲は、渡した行の中だけで判定する (先頭はどのブロックの中でもない
    とみなす)。改行コードは行ごとに保つ。
    """
    block_delim = None
    new_lines: list[str] = []
    diffs: list[tuple[int, str, str]] = []

    for lineno, line in enumerate(lines, 1):
        raw = line.rstrip("\n").rstrip("\r")

        if block_delim is None:
            if _BLOCK_DELIM.match(raw):
                block_delim = raw
                new_lines.append(line)
                continue
        else:
            # 開始と同じ長さのデリミタでだけ閉じる (----- の中の ---- はコード)
            if raw == block_delim:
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
