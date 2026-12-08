"""日本語の本文で、用語集に反する表記を探す・直す。

規則 (どの表記をどう直すか) は ``sync-translate.py`` の ``_TERM_FIXES`` と
``_TERM_CHECKS`` にある (用語集 ``_TERM_GLOSSARY`` の隣)。ここにあるのは、
本文の範囲を決めて規則を当てる処理だけ。

対象にするのは日本語を含む行だけ。次の部分は対象外:

- コードブロックの中 (コメントを持つ言語の、日本語のコメントは対象)
- バッククォートの中、URL、xref / link / image の参照先、``<<id,...>>`` の
  ID、アンカー (``[[id]]``)、属性参照 (``{name}``)
- 日本語を含まない引用 (「try migrating ...」のような英語のプロンプト)

見出しは、直すと自動 ID が変わってページ内参照が切れることがあるため、
自動では直さずに報告だけする。
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass

_RE_DELIM = re.compile(r"^(-{4,}|\.{4,})\s*$")
_RE_SOURCE_LANG = re.compile(r"^\[source,\s*([^,\]\s]+)")
_RE_JA = re.compile(r"[぀-ヿ㐀-鿿＀-￯]")
_RE_HEADING = re.compile(r"^=+\s")
_RE_SKIP = re.compile(
    r"``.*?``"
    r"|`[^`\n]*`"
    r"|https?://[^\s\[]+"
    r"|(?:xref|link|image|include)::?[^\s\[]*\["
    r"|<<[^,>]*"
    r"|\[\[[^\]]*\]\]"
    r"|\[#[^\]\n]*\]"
    r"|\{[^}\s]*\}"
    r"|「[^」぀-ヿ㐀-鿿]*」"
    r'|"[^"぀-ヿ㐀-鿿]*"'
)


@dataclass(frozen=True)
class Issue:
    line: int           # 1 始まり
    found: str
    expected: str
    # "fix": 自動で直せる / "heading": 直せる表記だが見出しの中にある /
    # "check": 文脈によるため報告だけする
    kind: str

    @property
    def fixable(self) -> bool:
        return self.kind == "fix"


def _comment_start(line: str) -> int | None:
    """コードの行で、コメント (``#`` 以降) が始まる位置。

    行末のコメントは、空白の後にあり、引用符の外にある ``#`` だけを認める
    (``echo "a # b"`` の ``#`` はコマンドの一部)。バックスラッシュで
    エスケープした文字 (``\\"``、``\\#``) は引用符や ``#`` とみなさない
    (シェルと同じく、単一引用符の中ではエスケープしない)。
    """
    return _scan_comment(line)[0]


def _scan_comment(line: str) -> tuple[int | None, bool]:
    """``(コメントの開始位置, 引用符を閉じないまま行が終わったか)``。

    開始位置の決め方は ``_comment_start`` を参照。
    """
    stripped = line.lstrip()
    if stripped.startswith("#"):
        return len(line) - len(stripped), False
    quote: str | None = None
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and i > 0 and line[i - 1] in " \t":
            return i, False
        i += 1
    return None, quote is not None


def _segments(text: str, comment_langs: frozenset[str]):
    """``(行番号 0 始まり, 開始, 終了, 見出しか)`` を本文の範囲ごとに返す。"""
    lines = text.split("\n")
    delim: str | None = None
    lang: str | None = None
    for i, line in enumerate(lines):
        if _RE_DELIM.match(line):
            if delim is None:
                delim = line.strip()
                lang = None
                for k in (i - 1, i - 2):
                    m = _RE_SOURCE_LANG.match(lines[k]) if k >= 0 else None
                    if m:
                        lang = m.group(1).lower()
                        break
            elif line.strip() == delim:
                delim = None
            continue
        if not _RE_JA.search(line):
            continue
        start = 0
        if delim is not None:
            if lang not in comment_langs:
                continue
            c = _comment_start(line)
            if c is None or not _RE_JA.search(line[c:]):
                continue
            start = c
        heading = delim is None and bool(_RE_HEADING.match(line))
        pos = start
        for m in _RE_SKIP.finditer(line, start):
            if m.start() > pos:
                yield i, pos, m.start(), heading
            pos = m.end()
        if pos < len(line):
            yield i, pos, len(line), heading


def _compile(rules):
    return [(re.compile(pattern), repl) for pattern, repl in rules]


_RE_JA_LETTER = re.compile(r"[぀-ヿ㐀-鿿]")
_MAX_PASSES = 5


def _is_latin(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _fix_segment(seg: str, compiled) -> tuple[str, int]:
    """1 つの範囲に規則を当てる。変化がなくなるまで繰り返す。

    規則の順序によっては、1 回では直りきらないものがある (例: 「仮想化
    オペレーター」の「オペレーター」が先に Operator になる)。置き換えた
    英語と日本語の間にはスペースを入れる (コードのコメントは書式整形の
    対象外のため、ここで入れる)。
    """
    count = 0

    def sub(m, repl):
        nonlocal count
        new = m.expand(repl)
        if new == m.group(0):
            return new
        count += 1
        text, s, e = m.string, m.start(), m.end()
        if new and _is_latin(new[0]) and s > 0 and _RE_JA_LETTER.match(text[s - 1]):
            new = " " + new
        if new and _is_latin(new[-1]) and e < len(text) and _RE_JA_LETTER.match(text[e]):
            new = new + " "
        return new

    for _ in range(_MAX_PASSES):
        before = seg
        for pat, repl in compiled:
            seg = pat.sub(lambda m, repl=repl: sub(m, repl), seg)
        if seg == before:
            break
    return seg, count


def apply_fixes(
    text: str, fixes, comment_langs: frozenset[str]
) -> tuple[str, int]:
    """``fixes`` (``(正規表現, 置換)`` のリスト) で本文を直す。

    Returns:
        ``(直した本文, 置き換えた箇所の数)``。見出しは直さない。
    """
    compiled = _compile(fixes)
    lines = text.split("\n")
    by_line: dict[int, list[tuple[int, int]]] = {}
    for i, s, e, heading in _segments(text, comment_langs):
        if not heading:
            by_line.setdefault(i, []).append((s, e))
    count = 0
    for i, spans in by_line.items():
        line = lines[i]
        out: list[str] = []
        pos = 0
        for s, e in spans:
            out.append(line[pos:s])
            seg, n = _fix_segment(line[s:e], compiled)
            count += n
            out.append(seg)
            pos = e
        out.append(line[pos:])
        lines[i] = "".join(out)
    return "\n".join(lines), count


def find_issues(
    text: str, fixes, checks, comment_langs: frozenset[str]
) -> list[Issue]:
    """用語集に反する表記を探す。

    ``fixes`` に一致して置換で変わるものは ``kind="fix"`` (見出しの中は
    ``"heading"``)。``checks`` (``(正規表現, 正しい表記の説明)``) に一致
    するものは ``"check"``。
    """
    compiled_fixes = _compile(fixes)
    compiled_checks = _compile(checks)
    lines = text.split("\n")
    issues: list[Issue] = []
    for i, s, e, heading in _segments(text, comment_langs):
        seg = lines[i][s:e]
        for pat, repl in compiled_fixes:
            for m in pat.finditer(seg):
                new = m.expand(repl)
                if new != m.group(0):
                    issues.append(Issue(
                        i + 1, m.group(0), new, "heading" if heading else "fix"
                    ))
        for pat, expected in compiled_checks:
            for m in pat.finditer(seg):
                issues.append(Issue(i + 1, m.group(0), expected, "check"))
    issues.sort(key=lambda x: x.line)
    return issues


def adoc_files(paths: list[str]) -> list[str]:
    """ファイル、またはディレクトリ配下の ``.adoc`` を返す (それ以外は除く)。"""
    files: list[str] = []
    for p in paths:
        if os.path.isfile(p):
            if p.endswith(".adoc"):
                files.append(p)
        elif os.path.isdir(p):
            files.extend(sorted(
                glob.glob(os.path.join(p, "**", "*.adoc"), recursive=True)
            ))
    return files


def fix_paths(paths: list[str], fixes, comment_langs: frozenset[str]) -> dict[str, int]:
    """ファイルを直して、``{パス: 置き換えた数}`` を返す (変更したものだけ)。"""
    changed: dict[str, int] = {}
    for path in adoc_files(paths):
        # newline="" で読み書きし、CRLF の行の改行コードを保つ (行末に残る
        # \r は、規則にも本文の範囲の判定にもかからない)
        with open(path, encoding="utf-8", newline="") as fh:
            text = fh.read()
        new, count = apply_fixes(text, fixes, comment_langs)
        if count:
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(new)
            changed[path] = count
    return changed
