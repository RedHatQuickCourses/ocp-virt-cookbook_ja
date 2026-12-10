#!/usr/bin/env python3
"""日本語のページのコードブロックが、EN の原文からずれていないか調べる。

``sync-translate.py`` は、EN が前回の同期から変わっていないコードブロックを
JA のまま残し、EN の行に戻さない (SYNC-SPEC 9.19)。以前の翻訳で崩れた
コード (空白が詰まった表、訳されたコマンド、古い版のコード) は、EN が
変わるまでそのまま残るため、このコマンドで見つける。

比べる EN は ``originals/`` のスナップショット (JA が対応している原文)。
リスト項目の中のコードブロックも含め、ページの中のコードブロックを順に
対応づける。次のものはずれとみなさない。

- タイトルとコメントの訳 (コードを EN の行に戻しても残るもの)
- text 系のコードブロックで、本文を意図して日本語に訳したもの
  (判断ツリーなど。訳していない行がすべて EN にあるもの)
- EN に属性行がないブロックで、JA にだけある ``[source,text]``。JA の
  直前の行が段落の行のときだけ (短い行が見出しになるのを防ぐもの)。
  逆に、直前の行が見出しになるのに ``[source,text]`` がないものは報告し、
  ``--fix`` で補う

使い方:
    python3 tools/translation/check-code.py                  # modules/ 全体
    python3 tools/translation/check-code.py modules/storage  # 一部だけ
    python3 tools/translation/check-code.py --changed main   # main から変えたページだけ
    python3 tools/translation/check-code.py --diff           # 差分も表示する
    python3 tools/translation/check-code.py --fix-whitespace # 空白だけ違うものを EN の行に戻す
    python3 tools/translation/check-code.py --fix            # 直せるものをすべて EN の行に戻す

``--fix`` は、コードを EN の行に戻し、タイトルとコメントの訳を残す。EN と
ほとんど対応しないブロック (取り違えの可能性) と、コードブロックの数が
EN と違うページは直さずに報告する。報告するものが残れば終了コード 1。
``--changed`` の Git の実行に失敗した場合と、対象の .adoc がない場合は、
検査を始められないため終了コード 2。
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import os
import sys
from dataclasses import dataclass

_TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _TOOL_DIR)

from _lib.finalize import SNAPSHOT_DIR  # noqa: E402
from _lib.git_utils import GitError, changed_adoc_files  # noqa: E402
from _lib.terms import _comment_start, adoc_files  # noqa: E402

# EN とこれより似ていないブロックは、取り違えとみなして直さない
_MIN_SIMILARITY = 0.5


def _load_sync_translate():
    spec = importlib.util.spec_from_file_location(
        "sync_translate", os.path.join(_TOOL_DIR, "sync-translate.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


st = _load_sync_translate()


@dataclass
class Drift:
    line: int                 # JA のページでのブロックの開始行 (1 始まり)
    kind: str                 # "whitespace" | "content" | "heading" | "mismatch"
    ja: list[str]             # JA のページにある行 (置き換える範囲)
    fixed: list[str]          # EN の行に戻したもの
    shown: list[str]          # 表示用の JA (属性行、タイトル行の順に並べたもの)

    @property
    def fixable(self) -> bool:
        return self.kind != "mismatch"


@dataclass
class Result:
    drifts: list[Drift]
    # コードブロックの数が EN と違う場合の (EN の数, JA の数)
    count_mismatch: tuple[int, int] | None = None


def _has_comment_syntax(seg: list[str]) -> bool:
    """``#`` をコメントとする言語のブロックか (``_COMMENT_LANGS``)。"""
    parts = st._split_code_block(seg)
    return bool(parts) and st._code_block_lang(parts[0]) in st._COMMENT_LANGS


def _body(seg: list[str]) -> list[str]:
    parts = st._split_code_block(seg)
    return parts[1] if parts else seg


def _code_keys(lines: list[str]) -> list[str]:
    """本文のコード行を、比べるための形にする (空行は除く)。

    空白を正規化する。``#`` をコメントとする言語では、``_merge_code_body``
    と同じくコメントの行を除き、行末のコメントを外す。それ以外の言語
    (``console`` など) の ``#`` で始まる行は、root のプロンプトや出力の
    一部なので残す。
    """
    comments = _has_comment_syntax(lines)
    keys = []
    for line in _body(lines):
        if not line.strip():
            continue
        if comments:
            if st._is_code_comment(line):
                continue
            line = st._split_inline_comment(line)[0]
        keys.append(st._norm_code(line))
    return keys


def _code_parts(seg: list[str]) -> list[str]:
    """コメント以外の部分を、引用符を見てコメントを外して並べる。

    ``#`` が引用符の中にあれば、コメントではなくコードの一部とみなす
    (``_comment_start``)。引用符の中の空白も意味を持つため、行末の空白
    以外は正規化しない。
    """
    out = []
    for line in _body(seg):
        if st._is_code_comment(line):
            continue
        c = _comment_start(line)
        out.append((line[:c] if c is not None else line).rstrip())
    return out


def _classify(ja: list[str], fixed: list[str], en: list[str], how: str) -> str:
    if how in ("lost", "unsure"):
        # 直すとコメントの訳が消える、またはコメントかどうか判断できない
        return "mismatch"
    norm = st._norm_code
    if len(ja) == len(fixed) and all(
        norm(a) == norm(b) for a, b in zip(ja, fixed)
    ):
        return "whitespace"
    if how == "kept":
        # 訳した本文は残し、属性行とデリミタだけを EN にする
        return "content"
    ratio = difflib.SequenceMatcher(
        None, _code_keys(en), _code_keys(ja), autojunk=False,
    ).ratio()
    return "mismatch" if ratio < _MIN_SIMILARITY else "content"


def _canonical_header(seg: list[str]) -> list[str]:
    """開始デリミタより前の行を、属性行、タイトル行の順に並べる。

    ブロックパーサ (``parse_blocks``) は、タイトル行を属性行の後に置いて
    ブロックを組み立てる。同期で書き出した JA のページはこの順になるため、
    EN の原文の順 (``.Title`` が先) と違っても、ずれとはみなさない。
    """
    parts = st._split_code_block(seg)
    if parts is None:
        return list(seg)
    head, body, foot = parts
    opening = head[-1:]
    lines = head[:-1]
    titles = [ln for ln in lines if st._RE_TITLE_LINE.match(ln)]
    attrs = [ln for ln in lines if not st._RE_TITLE_LINE.match(ln)]
    return attrs + titles + opening + body + foot


def _ja_comments(seg: list[str]) -> list[str]:
    """本文にある、日本語のコメント (行頭のコメント行と行末のコメント)。"""
    out: list[str] = []
    for line in _body(seg):
        if st._is_code_comment(line):
            text = line
        else:
            # タブの後の # も行末のコメント。引用符を閉じない行 (YAML の
            # Don't など) では _comment_start が見つけないため、最初の " #"
            # 以降も見る
            c = _comment_start(line)
            text = line[c:] if c is not None else st._split_inline_comment(line)[1]
        if st._RE_JA_CHAR.search(text):
            out.append(text.strip())
    return out


def _loses_ja_comment(ja_seg: list[str], fixed: list[str]) -> bool:
    """EN の行に戻すと、JA のコメントの訳が消えるか。"""
    left = list(_ja_comments(fixed))
    for text in _ja_comments(ja_seg):
        if text not in left:
            return True
        left.remove(text)
    return False


def _ascii_comment_changed(merged: list[str], en_seg: list[str]) -> bool:
    """JA から取り込んだコメントのうち、日本語がないのに EN と違うものがあるか。

    日本語のないコメントは訳ではない。EN と違えば、コメントに見える行が
    データ (Python の三重引用符の中の ``#`` の行、ヒアドキュメントなど)
    で、その値が変わったのかもしれない。``_merge_code_body`` は EN の 1 行
    に 1 行を出すため、同じ位置の EN の行と比べる (同じ値の行がほかに
    あっても見逃さない)。
    """
    norm = st._norm_code
    return any(
        norm(m) != norm(e) and not st._RE_JA_CHAR.search(m)
        for m, e in zip(_body(merged), _body(en_seg))
    )


def _expected(en_seg: list[str], ja_seg: list[str]) -> tuple[list[str], str]:
    """JA のブロックを EN の行に戻したものと、その戻し方。

    Returns:
        ``(EN の行に戻したブロック, 戻し方)``。戻し方は次のいずれか。

        - ``"kept"``: text 系のブロックで本文を意図して訳したもの
          (SYNC-SPEC 9.33)。本文は JA のまま、属性行とデリミタを EN にした
        - ``"lost"``: 戻すと日本語のコメントの訳が消える (JA のコードが EN
          とほとんど対応しない、コメントのある行が EN と違う、など)
        - ``"unsure"``: JA から取り込んだ行末の ``#`` 以降が、コメントでは
          ないかもしれない。``_merge_code_body`` は引用符を見ずに最初の
          `` #`` で行を分けるため、``echo "ticket #123"`` の ``#123"`` を JA
          から取り込むと、コマンドの違いを見逃す。引用符を見て分けた
          コメント以外の部分 (``_code_parts``) が EN と違うときと、日本語の
          ないコメントが EN と違うとき (``_ascii_comment_changed``) にこれに
          する。戻したものは EN の行だけ
        - ``"merged"``: コードを EN にし、タイトルとコメントの訳を残した
    """
    kept = st._keep_ja_text_code(en_seg, ja_seg)
    if kept is not None:
        return kept, "kept"
    plain = st._merge_code_block(en_seg, ja_seg, False) or en_seg
    if not _has_comment_syntax(en_seg):
        return plain, "merged"
    merged = None
    if st._comments_translatable(en_seg):
        merged = st._merge_code_block(en_seg, ja_seg, True)
    if merged is None:
        # EN にコメントがない、または JA のコードが EN と対応しない
        return plain, "lost" if _ja_comments(ja_seg) else "merged"
    if (_code_parts(merged) != _code_parts(en_seg)
            or _ascii_comment_changed(merged, en_seg)):
        return plain, "unsure"
    if _loses_ja_comment(ja_seg, merged):
        return merged, "lost"
    return merged, "merged"


def _setext_guard(
    en_seg: list[str], ja_seg: list[str], ja_lines: list[str], js: int,
    en_lines: list[str], es: int,
) -> list[str]:
    """EN の行に戻したブロックの前に置く ``[source,text]`` (SYNC-SPEC 9.36)。

    EN に属性行がないブロックで、次のどちらかなら ``[source,text]`` を置く。
    ないと、JA の直前の行が setext 形式の見出しになる。

    - JA に ``[source,text]`` があり、直前の行が段落の行 (同期の組み立て
      直しと同じく残す)
    - 直前の行が、開始デリミタの直前に来ると見出しになる (JA の別の属性行
      を ``--fix`` で外したとき、または JA に属性行がないとき)。ただし、
      EN でも直前の行が見出しになるものは除く (``----`` を下線にした本物の
      見出し。``_guard_setext_titles``)
    """
    guard = st._keeps_ja_attrs(en_seg, ja_seg, ja_lines[js - 1] if js > 0 else None)
    if (not guard and st._RE_DELIM_LINE.match(en_seg[0])
            and st._makes_setext_title(ja_lines, js, en_seg[0])
            and not st._makes_setext_title(en_lines, es, en_lines[es])):
        guard = [st.SETEXT_GUARD_ATTR]
    return guard


def compare(en_text: str, ja_text: str) -> Result:
    """JA のページのコードブロックを、EN の原文と比べる。"""
    en_lines = en_text.split("\n")
    ja_lines = ja_text.split("\n")
    en_ranges = st._embedded_code_ranges(en_lines)
    ja_ranges = st._embedded_code_ranges(ja_lines)
    if len(en_ranges) != len(ja_ranges):
        return Result([], (len(en_ranges), len(ja_ranges)))
    drifts: list[Drift] = []
    for (es, ee), (js, je) in zip(en_ranges, ja_ranges):
        en_seg = _canonical_header(en_lines[es:ee])
        ja_raw = ja_lines[js:je]
        ja_seg = _canonical_header(ja_raw)
        guard = _setext_guard(en_seg, ja_seg, ja_lines, js, en_lines, es)
        en_seg = guard + en_seg
        if ja_seg == en_seg:
            continue
        fixed, how = _expected(en_seg, ja_seg)
        if fixed == ja_seg and how != "unsure":
            continue
        kind = _classify(ja_seg, fixed, en_seg, how)
        if guard and fixed == guard + ja_seg:
            kind = "heading"
        drifts.append(Drift(js + 1, kind, ja_raw, fixed, ja_seg))
    return Result(drifts)


def apply_fixes(
    ja_text: str, drifts: list[Drift], crs: list[bool] | None = None
) -> str:
    """``drifts`` のうち直せるものを EN の行に戻した本文を返す。

    ``crs`` は各行が CRLF だったか (``_split_line_endings``)。直したブロック
    の行は、元のブロックの同じ位置の行の改行コードにする (最後の行は元の
    最後の行に合わせる)。ほかの行は変えない。
    """
    lines = ja_text.split("\n")
    crs = list(crs) if crs is not None else [False] * len(lines)
    for d in sorted(drifts, key=lambda d: d.line, reverse=True):
        if d.fixable:
            start = d.line - 1
            end = start + len(d.ja)
            old = crs[start:end]
            body = old[:-1] or old
            lines[start:end] = d.fixed
            crs[start:end] = [
                body[min(k, len(body) - 1)] for k in range(len(d.fixed) - 1)
            ] + old[-1:]
    return "\n".join(ln + ("\r" if cr else "") for ln, cr in zip(lines, crs))


def _line_after_fixes(d: Drift, fixed: list[Drift]) -> int:
    """``fixed`` を直した後のページでの、``d`` のブロックの開始行。

    上にあるブロックを直して行数が変わった分 (``[source,text]`` を補った、
    Markdown のフェンスを外した、など) をずらす。
    """
    return d.line + sum(len(f.fixed) - len(f.ja) for f in fixed if f.line < d.line)


def _split_line_endings(raw: str) -> tuple[str, list[bool]]:
    """``raw`` を LF の本文と、各行が CRLF だったかのリストに分ける。"""
    parts = raw.split("\n")
    crs = [p.endswith("\r") for p in parts]
    return "\n".join(p[:-1] if cr else p for p, cr in zip(parts, crs)), crs


_KIND_NOTE = {
    "whitespace": "空白だけ違う (--fix で直せる)",
    "content": "内容が違う (--fix で直せる。原文と前後の本文も確認する)",
    "heading": "直前の行が見出しとして読まれる ([source,text] がない。--fix で補う)",
    "mismatch": "自動では直せない (EN とほとんど対応しない、直すとコメントの訳が消える、"
                "または # がコメントか判断できない。手で直す)",
}


def _first_difference(a: list[str], b: list[str]) -> tuple[str, str]:
    for x, y in zip(a, b):
        if x != y:
            return x, y
    if len(a) > len(b):
        return a[len(b)], "(なし)"
    if len(b) > len(a):
        return "(なし)", b[len(a)]
    return "(違いなし)", "(違いなし)"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="日本語のページのコードブロックが、EN の原文からずれていないか調べる"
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
        "--diff", action="store_true", help="ずれたブロックの差分を表示する",
    )
    fix = parser.add_mutually_exclusive_group()
    fix.add_argument(
        "--fix", action="store_true",
        help="コードを EN の行に戻す (タイトルとコメントの訳は残す)",
    )
    fix.add_argument(
        "--fix-whitespace", action="store_true",
        help="空白だけ違うものだけを EN の行に戻す",
    )
    args = parser.parse_args(argv)

    if args.changed:
        if args.paths != ["modules"]:
            parser.error("--changed とパスは同時に指定できません")
        try:
            args.paths = changed_adoc_files(args.changed)
        except GitError as e:
            # 検査を始められない (SYNC-SPEC 7 の終了コード)
            print(f"Error: {e}", file=sys.stderr)
            return 2
        if not args.paths:
            print(f"{args.changed} から変えたページはありません")
            return 0
    missing = [p for p in args.paths if not os.path.exists(p)]
    if missing:
        parser.error("見つかりません (リポジトリのルートで実行しているか確かめる): "
                     + ", ".join(missing))
    if not adoc_files(args.paths):
        print("対象の .adoc ファイルがありません")
        return 2

    left = 0
    fixed_blocks = 0
    no_snapshot: list[str] = []
    for path in adoc_files(args.paths):
        # スナップショットはリポジトリのルートからの相対パスで探す (絶対
        # パスを os.path.join に渡すと、originals/ の部分が捨てられる)
        rel = os.path.relpath(os.path.abspath(path))
        snap = os.path.join(SNAPSHOT_DIR, rel)
        if rel.startswith(os.pardir) or not os.path.exists(snap):
            if f"{os.sep}pages{os.sep}" in os.sep + rel:
                no_snapshot.append(path)
            continue
        with open(snap, encoding="utf-8") as fh:
            en_text = fh.read()
        # 改行コードは行ごとに覚えて書き戻す (直したブロック以外を変えない)
        with open(path, encoding="utf-8", newline="") as fh:
            raw = fh.read()
        ja_text, crs = _split_line_endings(raw)
        result = compare(en_text, ja_text)
        if result.count_mismatch:
            en_n, ja_n = result.count_mismatch
            left += 1
            print(f"{path}: コードブロックの数が EN と違うため比べられない "
                  f"(EN {en_n} / JA {ja_n}。手で確認する)")
            continue
        to_fix: list[Drift] = []
        if args.fix:
            to_fix = [d for d in result.drifts if d.fixable]
        elif args.fix_whitespace:
            to_fix = [d for d in result.drifts if d.kind == "whitespace"]
        if to_fix:
            fixed_text = apply_fixes(ja_text, to_fix, crs)
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(fixed_text)
            fixed_blocks += len(to_fix)
            print(f"CODEFIX     {path} ({len(to_fix)} blocks)")
        for d in result.drifts:
            if d in to_fix:
                continue
            left += 1
            ja_line, en_line = _first_difference(d.shown, d.fixed)
            print(f"{path}:{_line_after_fixes(d, to_fix)}: {_KIND_NOTE[d.kind]}")
            if args.diff:
                for line in difflib.unified_diff(
                    d.shown, d.fixed, "JA", "EN に戻したもの", lineterm="", n=1
                ):
                    print(f"    {line}")
            else:
                print(f"    JA: {ja_line}")
                print(f"    EN: {en_line}")
    for path in no_snapshot:
        left += 1
        print(f"{path}: スナップショットがないため比べられない "
              "(リポジトリのルートで実行しているか確かめる)")
    if left:
        print(f"\n{left} 件")
        return 1
    if fixed_blocks:
        print(f"\n{fixed_blocks} ブロックを EN の行に戻しました")
    else:
        print("EN からずれたコードブロックは見つかりませんでした")
    return 0


if __name__ == "__main__":
    sys.exit(main())
