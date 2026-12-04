#!/usr/bin/env python3
"""コードブロック内の罫線図で、枠の右端の桁が揃っていない箇所を報告する。

罫線図 (┌───┐ / │ ... │ / └───┘) は、すべての行が同じ桁で右端の罫線に
達していないと、ブラウザで枠が崩れて表示される。ずれはブラウザでしか
気づきにくいが、サイトの CSS (supplemental-ui/css/vendor/diagram-font.css)
で罫線を英数字と同じ幅で表示しているため、文字の桁数を数えれば検出できる。

日本語などの全角文字は 2 桁として数える。ただし全角文字の表示幅は英数字
2 文字分と完全には一致しないため、枠の中に日本語を入れると、桁数が
揃っていてもブラウザでは崩れる。罫線図の中は英語のままにする
(``JA`` 欄で知らせる)。

upstream の英語にも同じずれがある場合は ``(upstream にもあり)`` と表示する。
その場合は日本語版では直さず、upstream で直してもらう。

使い方:
  python3 tools/translation/check-diagrams.py              # modules/ 配下
  python3 tools/translation/check-diagrams.py modules/networking
  python3 tools/translation/check-diagrams.py --upstream-ref upstream/main
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import subprocess
import sys
import unicodedata

_RE_DELIM = re.compile(r"^(-{4,}|\.{4,})\s*$")
_RE_CJK = re.compile(r"[぀-ヿ㐀-鿿＀-￯]")
_LEFT = set("┌│└├╔║╚╠")
_RIGHT = set("┐│┘┤╗║╝╣")


def display_width(text: str) -> int:
    """表示上の桁数 (全角文字は 2 桁)。"""
    return sum(
        2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text
    )


def _code_blocks(text: str) -> list[list[tuple[int, str]]]:
    """``----`` / ``....`` で囲まれたブロックの ``(行番号, 行)`` のリスト。"""
    blocks: list[list[tuple[int, str]]] = []
    delim: str | None = None
    current: list[tuple[int, str]] = []
    for n, line in enumerate(text.split("\n"), 1):
        if _RE_DELIM.match(line):
            if delim is None:
                delim, current = line.strip(), []
            elif line.strip() == delim:
                blocks.append(current)
                delim = None
            continue
        if delim is not None:
            current.append((n, line))
    return blocks


def misaligned_boxes(text: str) -> list[tuple[int, list[int], bool]]:
    """右端の桁が揃っていない枠を返す。

    左端と右端がともに罫線で、左端の桁が同じ行が続く範囲を 1 つの枠
    (横に並んだ枠の組を含む) とみなし、その中で右端の桁が異なるものを返す。

    Returns:
        ``(枠の先頭の行番号, 各行の右端の桁, 枠の中に全角文字があるか)``
        のリスト。
    """
    issues: list[tuple[int, list[int], bool]] = []
    for block in _code_blocks(text):
        run: list[tuple[int, int, int, str]] = []   # (行番号, 左端, 右端, 行)

        def flush() -> None:
            if len(run) > 1 and len({end for _, _, end, _ in run}) > 1:
                issues.append((
                    run[0][0],
                    [end for _, _, end, _ in run],
                    any(_RE_CJK.search(line) for _, _, _, line in run),
                ))
            run.clear()

        for n, line in block:
            body = line.rstrip()
            stripped = body.lstrip()
            if stripped and stripped[0] in _LEFT and body[-1] in _RIGHT:
                indent = display_width(body) - display_width(stripped)
                if run and run[0][1] != indent:
                    flush()
                run.append((n, indent, display_width(body), body))
            else:
                flush()
        flush()
    return issues


def _upstream_text(ref: str, path: str) -> str | None:
    r = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        capture_output=True, text=True, encoding="utf-8",
    )
    return r.stdout if r.returncode == 0 else None


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("paths", nargs="*", default=["modules"],
                        help="対象 (デフォルト: modules)")
    parser.add_argument("--upstream-ref", default="upstream/main",
                        help="比較する upstream の参照 (デフォルト: upstream/main)")
    args = parser.parse_args()

    files: list[str] = []
    for p in args.paths:
        if os.path.isfile(p):
            files.append(p)
        else:
            files.extend(sorted(glob.glob(os.path.join(p, "**", "*.adoc"),
                                          recursive=True)))

    found = 0
    for path in files:
        with open(path, encoding="utf-8") as fh:
            issues = misaligned_boxes(fh.read())
        if not issues:
            continue
        en = _upstream_text(args.upstream_ref, path)
        en_count = len(misaligned_boxes(en)) if en is not None else 0
        note = f" (upstream にもあり: {en_count} 件)" if en_count else ""
        print(f"{path}: {len(issues)} 件{note}")
        for line_no, widths, has_cjk in issues:
            ja = "  JA: 枠の中に日本語" if has_cjk else ""
            print(f"  {line_no}: 右端の桁 {sorted(set(widths))}{ja}")
        found += len(issues)

    print(f"\n{found} 件の枠で右端がずれています" if found
          else "ずれた枠はありません")
    sys.exit(1 if found else 0)


if __name__ == "__main__":
    main()
