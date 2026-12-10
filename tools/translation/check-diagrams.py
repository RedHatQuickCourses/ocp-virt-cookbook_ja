#!/usr/bin/env python3
"""コードブロック内の罫線図で、枠の罫線の桁が揃っていない箇所を報告する。

罫線図 (┌───┐ / │ ... │ / └───┘) は、枠のすべての行で左右の罫線が同じ桁に
ないと、ブラウザで枠が崩れて表示される。ずれはブラウザでしか気づきにくいが、
サイトの CSS (supplemental-ui/css/vendor/diagram-font.css) で罫線を英数字と
同じ幅で表示しているため、文字の桁数を数えれば検出できる。

枠は 2 段階で調べる。

1. 外形: 左上の角 (┌) から上端を右上の角 (┐) までたどって左右の桁を決め、
   左端の罫線をたどって左下の角 (└) を見つける。左端が途切れたら (前の枠の
   幅が変わって、枠ごとずれた行)、上端と同じ幅の下端 (└──┘) を近くの桁で
   探す。下端が閉じていない形 (ループ状の矢印など) は枠とみなさない。
2. 各行: その行にかかるすべての枠 (横に並んだ枠、入れ子の枠) の左右の桁と、
   表の仕切り (上端の ┬ の桁) を並べ、行にある罫線と順番に突き合わせる。
   数が合わない行 (仕切りのない行など) は、各枠の左右の桁に罫線があるかだけ
   を調べる。下端の角の桁も調べる。枠の右に続く矢印やラベル
   (``│ VM │──► Running``) は問わない。

日本語などの全角文字は 2 桁、結合文字 (e と U+0301 など) は 0 桁、タブは
次の 4 の倍数の桁まで (サイトの CSS の tab-size: 4) として数える。ただし全角文字の表示幅は英数字 2 文字分と完全には
一致しないため、枠の右端より左に全角文字があると、桁数が揃っていても
ブラウザでは崩れる。罫線図の中は英語のままにする (桁が揃っていても
``全角文字あり`` として報告する)。

upstream の英語の同じ枠に同じずれがある行は ``upstream にもあり`` と表示する。
その行は日本語版では直さず、upstream で直してもらう。upstream と同じずれだけの
枠は、終了コードに含めない。同じ枠は、上端の罫線が同じ枠のうちファイルの中で
同じ順番のもの (罫線は翻訳しないので、ブロックの増減があっても対応がとれる)。
上端の罫線が同じ枠の数が英語と日本語で違うときは、対応が分からないので
比べない。

使い方:
  python3 tools/translation/check-diagrams.py              # modules/ 配下
  python3 tools/translation/check-diagrams.py modules/networking
  python3 tools/translation/check-diagrams.py modules/a/pages/x.adoc modules/b/pages/y.adoc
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
from collections import Counter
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
# 上端で、下に仕切りの線が続く文字 (表の列の境目)
_DIVIDER_TOP = set("┬╤╦┼")
# ずれた左端・下端を探す範囲 (桁) と、下端を探す行数
_MAX_SHIFT = 16
_MAX_BOX_ROWS = 60
# サイトの CSS (ui-assets/css/site.css) の tab-size
_TAB_SIZE = 4


def display_width(text: str) -> int:
    """表示上の桁数 (全角文字は 2 桁)。"""
    return sum(
        2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text
    )


def _is_wide(c: str) -> bool:
    return bool(c) and unicodedata.east_asian_width(c) in "WF"


def _cells(line: str) -> list[str]:
    """表示上の桁ごとの文字。全角文字の 2 桁目は ``""``、タブは空白に展開する。"""
    cells: list[str] = []
    for c in line.rstrip():
        if c == "\t":
            cells.extend(" " * (_TAB_SIZE - len(cells) % _TAB_SIZE))
            continue
        if unicodedata.combining(c) or unicodedata.category(c) in ("Mn", "Me", "Cf"):
            continue            # 幅のない文字 (結合文字、ゼロ幅の文字)
        cells.append(c)
        if _is_wide(c):
            cells.append("")
    return cells


def _code_blocks(text: str) -> list[list[tuple[int, str]]]:
    """``----`` / ``....`` で囲まれたブロックの ``(行番号, 行)`` のリスト。

    ブロックは開始と同じ文字列の行で閉じる。中にある別の形のデリミタ
    (``----`` の中の ``....`` や ``-----``) は図の行として扱う (飛ばすと、前後の
    行が隣り合うものとして枠をたどってしまう)。閉じないブロックは調べない。
    """
    blocks: list[list[tuple[int, str]]] = []
    delim: str | None = None
    current: list[tuple[int, str]] = []
    for n, line in enumerate(text.split("\n"), 1):
        if delim is None:
            if _RE_DELIM.match(line):
                delim, current = line.strip(), []
            continue
        if _RE_DELIM.match(line) and line.strip() == delim:
            blocks.append(current)
            delim = None
            continue
        current.append((n, line))
    return blocks


@dataclass
class BadRow:
    """罫線が枠の桁にない行。"""
    line: int               # 行番号
    rel: int                # 枠の上端から何行目か
    side: str               # "left" (左端) / "divider" (表の仕切り) / "right" (右端)
    expected: int           # 罫線があるべき桁 (1 始まり)
    actual: int | None      # 実際の罫線の桁 (1 始まり。見つからなければ None)
    upstream: bool = False  # upstream の同じ枠にも同じずれがある

    @property
    def delta(self) -> int | None:
        return None if self.actual is None else self.actual - self.expected


@dataclass
class Box:
    """罫線図の 1 つの枠。"""
    line: int                   # 上端の行番号
    border: str                 # 上端の罫線 (┌ から ┐ まで)
    ordinal: int                # 上端の罫線が同じ枠のうち、ファイルの中で何番目か
    left: int                   # 左端の桁 (1 始まり)
    right: int                  # 右端の桁 (1 始まり)
    dividers: list[int] = field(default_factory=list)   # 表の仕切りの桁 (1 始まり)
    bad: list[BadRow] = field(default_factory=list)
    # 右端より左に全角文字がある行 (枠の上端からの行数 → その全角文字)
    wide_rows: dict[int, str] = field(default_factory=dict)
    # upstream の同じ枠の同じ行に、同じ全角文字があるもの
    upstream_wide: set[int] = field(default_factory=set)
    top: int = field(default=0, repr=False)        # ブロック内の上端の行
    bottom: int = field(default=0, repr=False)     # ブロック内の下端の行

    @property
    def wide(self) -> bool:
        return bool(self.wide_rows)

    @property
    def wide_upstream(self) -> bool:
        return self.wide and set(self.wide_rows) <= self.upstream_wide

    @property
    def needs_fix(self) -> bool:
        """日本語版で直すもの (upstream と同じずれだけの枠は除く)。"""
        return (any(not r.upstream for r in self.bad)
                or any(rel not in self.upstream_wide for rel in self.wide_rows))


def _horizontal_end(row: list[str], start: int) -> int:
    e = start
    while e < len(row) and row[e] in _HORIZONTAL:
        e += 1
    return e


def _bottom_right_of(row: list[str], cb: int) -> int | None:
    """``row`` の ``cb`` から下端 (└──┘) が始まるなら、右下の角の位置。"""
    if not 0 <= cb < len(row) or row[cb] not in _BOTTOM_LEFT:
        return None
    e = _horizontal_end(row, cb + 1)
    return e if e < len(row) and row[e] in _BOTTOM_RIGHT else None


def _has_side_near(row: list[str], *cols: int) -> bool:
    return any(c in _SIDE for col in cols
               for c in row[max(col - _MAX_SHIFT, 0):col + _MAX_SHIFT + 1])


def _trace_left(rows: list[list[str]], r: int, c: int) -> tuple[int, int | None]:
    """上端 (行 r、桁 c) から左端の罫線をたどる。

    Returns:
        左下の角に着いたら ``(その行, 右下の角の位置)``。左端が途切れたら
        ``(途切れた行, None)``。
    """
    for rr in range(r + 1, len(rows)):
        row = rows[rr]
        ch = row[c] if c < len(row) else " "
        if ch in _BOTTOM_LEFT:
            return rr, _bottom_right_of(row, c)
        if ch not in _SIDE:
            return rr, None
    return len(rows), None


def _find_shifted_bottom(rows: list[list[str]], start: int, c: int, c2: int,
                         claimed: set[tuple[int, int]]) -> tuple[int, int, int] | None:
    """左端が途切れた枠の下端を、近くの桁にある上端と同じ幅の下端から探す。

    途中の行には、ずれた左端か右端とみなせる罫線が近くにあること。ほかの枠が
    使った下端 (``claimed``) は使わない。
    """
    for r3 in range(start, min(len(rows), start + _MAX_BOX_ROWS)):
        for cb in sorted(range(c - _MAX_SHIFT, c + _MAX_SHIFT + 1), key=lambda x: abs(x - c)):
            e = _bottom_right_of(rows[r3], cb)
            if e is not None and e - cb == c2 - c and (r3, cb) not in claimed:
                return r3, cb, e
        if not _has_side_near(rows[r3], c, c2):
            return None
    return None


def _nearest_side(row: list[str], col: int, lo: int, hi: int) -> int | None:
    """``row`` の ``lo`` から ``hi`` (含む) の範囲で ``col`` に最も近い罫線の位置。"""
    best = None
    for i in range(max(lo, 0), min(hi, len(row) - 1) + 1):
        if row[i] in _SIDE and (best is None or abs(i - col) < abs(best - col)):
            best = i
    return best


def _check_rows(rows: list[list[str]], lines: list[int], boxes: list[Box]) -> None:
    """各行の罫線を、その行にかかる枠の左右の桁と突き合わせる。"""
    for rr, row in enumerate(rows):
        covering = [b for b in boxes if b.top < rr < b.bottom]
        if not covering:
            continue
        edges = [(b.left - 1, b, "left") for b in covering] + [
            (b.right - 1, b, "right") for b in covering]
        dividers = [(d - 1, b, "divider") for b in covering for d in b.dividers]
        actual = [i for i, c in enumerate(row) if c in _SIDE]
        for expected in (sorted(edges + dividers, key=lambda x: x[0]),
                         sorted(edges, key=lambda x: x[0])):
            if len(actual) == len(expected):
                for (col, b, side), pos in zip(expected, actual):
                    if pos != col:
                        b.bad.append(BadRow(lines[rr], rr - b.top, side, col + 1, pos + 1))
                break
        else:
            # 数が合わない行: 各枠の左右の桁に罫線があるかだけを調べる
            for col, b, side in edges:
                if col < len(row) and row[col] in _SIDE:
                    continue
                lo, hi = ((b.left, len(row)) if side == "right"
                          else (col - _MAX_SHIFT, col + _MAX_SHIFT))
                pos = _nearest_side(row, col, lo, hi)
                b.bad.append(BadRow(lines[rr], rr - b.top, side, col + 1,
                                    None if pos is None else pos + 1))


def find_boxes(text: str) -> list[Box]:
    """コードブロック内の枠をすべて返す (ずれのないものを含む)。"""
    boxes: list[Box] = []
    seen: Counter[str] = Counter()
    for block in _code_blocks(text):
        rows = [_cells(line) for _, line in block]
        lines = [n for n, _ in block]
        # 上端 (行, 左, 右) と、左端をたどった結果
        tops = []
        for r, row in enumerate(rows):
            for c, ch in enumerate(row):
                if ch in _TOP_LEFT:
                    c2 = _horizontal_end(row, c + 1)
                    if c2 < len(row) and row[c2] in _TOP_RIGHT:
                        tops.append((r, c, c2, *_trace_left(rows, r, c)))
        # 左端が途切れずに下端に着いた枠を先に決め、その下端はほかの枠に使わせない
        claimed = {(rr, c) for r, c, c2, rr, e in tops if e is not None}
        frames = []
        for r, c, c2, rr, e in tops:
            if e is not None:
                frames.append((r, c, c2, rr, c, e))
            elif rr < len(rows) and rows[rr][c:c + 1] not in ([], *[[x] for x in _BOTTOM_LEFT]):
                found = _find_shifted_bottom(rows, rr, c, c2, claimed)
                if found is not None:
                    claimed.add(found[:2])
                    frames.append((r, c, c2, *found))
        block_boxes: list[Box] = []
        for r, c, c2, r2, cb, e in sorted(frames):
            row = rows[r]
            border = "".join(row[c:c2 + 1])
            box = Box(line=lines[r], border=border, ordinal=seen[border],
                      left=c + 1, right=c2 + 1, top=r, bottom=r2,
                      dividers=[i + 1 for i in range(c + 1, c2) if row[i] in _DIVIDER_TOP])
            seen[border] += 1
            if cb != c:
                box.bad.append(BadRow(lines[r2], r2 - r, "left", c + 1, cb + 1))
            if e - cb != c2 - c or cb != c:
                box.bad.append(BadRow(lines[r2], r2 - r, "right", c2 + 1, e + 1))
            for rr in range(r, r2 + 1):
                wide = "".join(x for x in rows[rr][:c2] if _is_wide(x))
                if wide:
                    box.wide_rows[rr - r] = wide
            block_boxes.append(box)
        _check_rows(rows, lines, block_boxes)
        for box in block_boxes:
            box.bad.sort(key=lambda b: (b.line, ("left", "divider", "right").index(b.side)))
        boxes += block_boxes
    return boxes


def box_issues(text: str) -> list[Box]:
    """罫線がずれている枠と、右端より左に全角文字がある枠。"""
    return [b for b in find_boxes(text) if b.bad or b.wide]


def mark_upstream(ja: list[Box], en_text: str) -> None:
    """upstream の同じ枠に同じずれがある行と、同じ全角文字がある行に印をつける。

    ``ja`` はファイルのすべての枠 (上端の罫線が同じ枠の数を比べるため)。
    """
    en_boxes = find_boxes(en_text)
    en = {(b.border, b.ordinal): b for b in en_boxes}
    en_count = Counter(b.border for b in en_boxes)
    ja_count = Counter(b.border for b in ja)
    for box in ja:
        e = en.get((box.border, box.ordinal))
        if e is None or en_count[box.border] != ja_count[box.border]:
            continue            # 対応が分からない
        en_bad = {(r.rel, r.side, r.expected - e.left, r.delta) for r in e.bad}
        for r in box.bad:
            r.upstream = (r.rel, r.side, r.expected - box.left, r.delta) in en_bad
        box.upstream_wide = {rel for rel, w in box.wide_rows.items()
                             if e.wide_rows.get(rel) == w}


def _git_root(path: str) -> str | None:
    r = subprocess.run(
        ["git", "-C", os.path.dirname(os.path.abspath(path)), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True,
    )
    return r.stdout.strip() if r.returncode == 0 else None


def _ref_exists(ref: str, path: str) -> bool:
    root = _git_root(path)
    return root is not None and subprocess.run(
        ["git", "-C", root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        capture_output=True,
    ).returncode == 0


def _upstream_text(ref: str, path: str) -> str | None:
    """``ref`` にある ``path`` の内容 (なければ None)。``git show`` には
    リポジトリのルートからの相対パスを渡す (絶対パスやサブディレクトリからの
    相対パスでも引けるように)。"""
    try:
        root = _git_root(path)
    except OSError:
        return None
    if root is None:
        return None
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(root))
    try:
        r = subprocess.run(
            ["git", "-C", root, "show", f"{ref}:{rel.replace(os.sep, '/')}"],
            capture_output=True, text=True, encoding="utf-8",
        )
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


def _format_rows(rows: list[BadRow]) -> str:
    return ", ".join(
        f"{r.line} 行 ({r.actual if r.actual is not None else '?'} 桁"
        f"{'、upstream にもあり' if r.upstream else ''})"
        for r in rows
    )


def format_box(box: Box) -> str:
    parts = []
    names = {"right": "右端", "left": "左端", "divider": "仕切り"}
    for side in ("right", "left", "divider"):
        for col in sorted({r.expected for r in box.bad if r.side == side}):
            rows = [r for r in box.bad if r.side == side and r.expected == col]
            parts.append(f"{names[side]} {col} 桁目からずれた行: {_format_rows(rows)}")
    if box.wide:
        rows = ", ".join(
            f"{box.line + rel} 行{'、upstream にもあり' if rel in box.upstream_wide else ''}"
            for rel in sorted(box.wide_rows))
        parts.append(f"全角文字のある行 (桁が揃っていてもブラウザでは崩れる): {rows}")
    return f"  {box.line}: " + "。".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("paths", nargs="*", default=["modules"],
                        help="対象のファイルかディレクトリ (デフォルト: modules)")
    parser.add_argument("--upstream-ref", default="upstream/main",
                        help="比較する upstream の参照 (デフォルト: upstream/main)")
    args = parser.parse_args()

    files: list[str] = []
    for p in args.paths:
        if os.path.isfile(p):
            files.append(p)
        elif os.path.isdir(p):
            files.extend(sorted(glob.glob(os.path.join(p, "**", "*.adoc"),
                                          recursive=True)))
        else:
            print(f"{p}: ファイルもディレクトリもありません", file=sys.stderr)
            sys.exit(2)
    try:
        ref_ok = _ref_exists(args.upstream_ref, args.paths[0])
    except OSError as e:
        # 検査を始められない (SYNC-SPEC 7 の終了コード)
        print(f"Error: git could not be run ({e})", file=sys.stderr)
        sys.exit(2)
    if not ref_ok:
        print(f"--upstream-ref {args.upstream_ref} が見つかりません"
              " (git fetch upstream が必要かもしれません)", file=sys.stderr)
        sys.exit(2)

    to_fix = upstream_only = 0
    for path in files:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        boxes = find_boxes(text)
        issues = [b for b in boxes if b.bad or b.wide]
        if not issues:
            continue
        en = _upstream_text(args.upstream_ref, path)
        note = " (upstream にファイルがないため比較なし)" if en is None else ""
        if en is not None:
            mark_upstream(boxes, en)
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
