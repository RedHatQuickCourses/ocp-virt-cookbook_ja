#!/usr/bin/env python3
"""コードブロック内の罫線図で、枠の罫線の桁が揃っていない箇所を報告する。

罫線図 (┌───┐ / │ ... │ / └───┘) は、枠のすべての行で左右の罫線が同じ桁に
ないと、ブラウザで枠が崩れて表示される。ずれはブラウザでしか気づきにくいが、
サイトの CSS (supplemental-ui/css/vendor/diagram-font.css) で罫線を英数字と
同じ幅で表示しているため、文字の桁数を数えれば検出できる。

枠は左上の角 (┌) から見つける。上端を右上の角 (┐) までたどって右端の桁を
決め、左端の罫線を左下の角 (└) までたどって、各行の右端の罫線と下端の
右下の角 (┘) がその桁にあるかを調べる。枠の右に続く矢印やラベル
(``│ VM │──► Running``) は問わない。前の枠の幅が変わって左端の罫線が
ずれた行 (横に並んだ枠の 2 つ目以降) も報告する。下端に右下の角がない形
(ループ状の矢印など) は枠とみなさない。

日本語などの全角文字は 2 桁として数える。ただし全角文字の表示幅は英数字
2 文字分と完全には一致しないため、枠の右端より左に全角文字があると、
桁数が揃っていてもブラウザでは崩れる。罫線図の中は英語のままにする
(桁が揃っていても ``全角文字あり`` として報告する)。

upstream の英語の同じ枠 (上端の罫線が同じ枠のうち、ファイルの中で同じ順番の
もの。罫線は翻訳しないので、ブロックの増減があっても対応がとれる) に
同じずれがある行は ``upstream にもあり`` と表示する。その行は日本語版では
直さず、upstream で直してもらう。upstream と同じずれだけの枠は、終了コードに
含めない。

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
from dataclasses import dataclass, field

_RE_DELIM = re.compile(r"^(-{4,}|\.{4,})\s*$")
# 文字の集合は set にする (全角文字の 2 桁目を表す "" が、文字列の
# in では含まれると判定されるため)
_TOP_LEFT, _TOP_RIGHT = set("┌╔╭"), set("┐╗╮")
_BOTTOM_LEFT, _BOTTOM_RIGHT = set("└╚╰"), set("┘╝╯")
# 上端・下端の線 (角の間にある文字)
_HORIZONTAL = set("─━═┬┴┼╤╧╪╦╩╬")
# 枠の左端・右端の罫線 (├ ┤ は仕切りの線、┼ は外から線が入るもの)
_SIDE = set("│║┃├┤╟╢╠╣┼")
# 左端の罫線がない行で、ずれた左端とみなす範囲 (桁)
_LEFT_SHIFT = 6


def display_width(text: str) -> int:
    """表示上の桁数 (全角文字は 2 桁)。"""
    return sum(
        2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text
    )


def _cells(line: str) -> list[str]:
    """表示上の桁ごとの文字。全角文字の 2 桁目は ``""``。"""
    cells: list[str] = []
    for c in line.rstrip():
        cells.append(c)
        if unicodedata.east_asian_width(c) in "WF":
            cells.append("")
    return cells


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


@dataclass
class BadRow:
    """罫線が枠の桁にない行。"""
    line: int               # 行番号
    rel: int                # 枠の上端から何行目か
    side: str               # "right" (右端) / "left" (左端)
    actual: int | None      # 実際の罫線の桁 (1 始まり。見つからなければ None)
    upstream: bool = False  # upstream の同じ枠にも同じずれがある

    def delta(self, box: "Box") -> int | None:
        if self.actual is None:
            return None
        return self.actual - (box.right if self.side == "right" else box.left)


@dataclass
class Box:
    """罫線図の 1 つの枠。"""
    line: int                   # 上端の行番号
    border: str                 # 上端の罫線 (┌ から ┐ まで)
    ordinal: int                # 上端の罫線が同じ枠のうち、ファイルの中で何番目か
    left: int                   # 左端の桁 (1 始まり)
    right: int                  # 右端の桁 (1 始まり)
    bad: list[BadRow] = field(default_factory=list)
    wide: bool = False          # 右端より左に全角文字がある行がある
    wide_upstream: bool = False

    @property
    def needs_fix(self) -> bool:
        """日本語版で直すもの (upstream と同じずれだけの枠は除く)。"""
        return (any(not r.upstream for r in self.bad)
                or (self.wide and not self.wide_upstream))


def _nearest_side(row: list[str], col: int, lo: int, hi: int) -> int | None:
    """``row`` の ``lo`` から ``hi`` (含む) の範囲で ``col`` に最も近い罫線の位置。"""
    best = None
    for i in range(max(lo, 0), min(hi, len(row) - 1) + 1):
        if row[i] in _SIDE and (best is None or abs(i - col) < abs(best - col)):
            best = i
    return best


def _trace(rows: list[list[str]], r: int, c: int) -> tuple[int, int, list[tuple[int, str, int | None]]] | None:
    """``rows[r][c]`` の左上の角から枠をたどる。

    Returns:
        ``(右端の位置, 下端の行, [(行, 左右, 実際の位置), ...])``。
        枠でなければ None。位置は 0 始まりの桁。
    """
    top = rows[r]
    c2 = c + 1
    while c2 < len(top) and top[c2] in _HORIZONTAL:
        c2 += 1
    if c2 >= len(top) or top[c2] not in _TOP_RIGHT:
        return None
    bad: list[tuple[int, str, int | None]] = []
    for rr in range(r + 1, len(rows)):
        row = rows[rr]
        ch = row[c] if c < len(row) else " "
        if ch in _BOTTOM_LEFT:
            e = c + 1
            while e < len(row) and row[e] in _HORIZONTAL:
                e += 1
            if e >= len(row) or row[e] not in _BOTTOM_RIGHT:
                return None         # 下端が閉じていない (枠ではない)
            if e != c2:
                bad.append((rr, "right", e))
            return c2, rr, bad
        if ch in _SIDE:
            if not (c2 < len(row) and row[c2] in _SIDE):
                bad.append((rr, "right", _nearest_side(row, c2, c + 1, len(row))))
            continue
        # 左端の罫線がない行。近くにずれた罫線があれば、左端のずれとして続ける
        shifted = _nearest_side(row, c, c - _LEFT_SHIFT, c + _LEFT_SHIFT)
        if shifted is None:
            return None
        bad.append((rr, "left", shifted))
    return None                     # 下端がない


def find_boxes(text: str) -> list[Box]:
    """コードブロック内の枠をすべて返す (ずれのないものを含む)。"""
    boxes: list[Box] = []
    seen: dict[str, int] = {}
    for block in _code_blocks(text):
        rows = [_cells(line) for _, line in block]
        for r, row in enumerate(rows):
            for c, ch in enumerate(row):
                if ch not in _TOP_LEFT:
                    continue
                traced = _trace(rows, r, c)
                if traced is None:
                    continue
                c2, bottom, bad = traced
                border = "".join(row[c:c2 + 1])
                box = Box(line=block[r][0], border=border, ordinal=seen.get(border, 0),
                          left=c + 1, right=c2 + 1)
                seen[border] = box.ordinal + 1
                box.bad = [BadRow(block[rr][0], rr - r, side,
                                  None if pos is None else pos + 1)
                           for rr, side, pos in bad]
                box.wide = any("" in rows[rr][:c2] for rr in range(r, bottom + 1))
                boxes.append(box)
    return boxes


def box_issues(text: str) -> list[Box]:
    """罫線がずれている枠と、右端より左に全角文字がある枠。"""
    return [b for b in find_boxes(text) if b.bad or b.wide]


def mark_upstream(ja: list[Box], en_text: str) -> None:
    """upstream の同じ枠に同じずれがある行と全角文字に印をつける。"""
    en = {(b.border, b.ordinal): b for b in find_boxes(en_text)}
    for box in ja:
        e = en.get((box.border, box.ordinal))
        if e is None:
            continue
        en_bad = {(r.rel, r.side, r.delta(e)) for r in e.bad}
        for r in box.bad:
            r.upstream = (r.rel, r.side, r.delta(box)) in en_bad
        box.wide_upstream = e.wide


def _upstream_text(ref: str, path: str) -> str | None:
    """``ref`` にある ``path`` の内容。``git show`` にはリポジトリのルートから
    の相対パスを渡す (絶対パスやサブディレクトリからの相対パスでも引けるように)。"""
    top = subprocess.run(
        ["git", "-C", os.path.dirname(os.path.abspath(path)), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True,
    )
    if top.returncode != 0:
        return None
    root = top.stdout.strip()
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(root))
    r = subprocess.run(
        ["git", "-C", root, "show", f"{ref}:{rel.replace(os.sep, '/')}"],
        capture_output=True, text=True, encoding="utf-8",
    )
    return r.stdout if r.returncode == 0 else None


def _format_rows(rows: list[BadRow]) -> str:
    return ", ".join(
        f"{r.line} 行 ({r.actual if r.actual is not None else '?'} 桁"
        f"{'、upstream にもあり' if r.upstream else ''})"
        for r in rows
    )


def format_box(box: Box) -> str:
    parts = []
    right = [r for r in box.bad if r.side == "right"]
    left = [r for r in box.bad if r.side == "left"]
    if right:
        parts.append(f"右端 {box.right} 桁目からずれた行: {_format_rows(right)}")
    if left:
        parts.append(f"左端 {box.left} 桁目からずれた行: {_format_rows(left)}")
    if box.wide:
        parts.append("全角文字あり (桁が揃っていてもブラウザでは崩れる"
                     f"{'、upstream にもあり' if box.wide_upstream else ''})")
    return f"  {box.line}: " + "。".join(parts)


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

    to_fix = upstream_only = 0
    for path in files:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        issues = box_issues(text)
        if not issues:
            continue
        en = _upstream_text(args.upstream_ref, path)
        note = " (upstream にファイルがないため比較なし)" if en is None else ""
        if en is not None:
            mark_upstream(issues, en)
        fix = sum(b.needs_fix for b in issues)
        same = f"、うち upstream と同じずれだけ {len(issues) - fix} 件" if fix < len(issues) else ""
        print(f"{path}: {len(issues)} 件{same}{note}")
        for box in issues:
            print(format_box(box))
        to_fix += fix
        upstream_only += len(issues) - fix

    later = (f" (upstream と同じずれだけの枠 {upstream_only} 件は upstream で直す)"
             if upstream_only else "")
    print(f"\n{to_fix} 件の枠を直してください{later}" if to_fix
          else f"直す必要のある枠はありません{later}")
    sys.exit(1 if to_fix else 0)


if __name__ == "__main__":
    main()
