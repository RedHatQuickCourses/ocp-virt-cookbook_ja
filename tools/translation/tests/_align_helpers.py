"""版間の対応づけと合成のテストで使う道具 (SYNC-TEST-SPEC 3.2)。"""

from __future__ import annotations

import os
import sys

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOL_ROOT not in sys.path:
    sys.path.insert(0, _TOOL_ROOT)

from _lib.block_parser import Block, generate_block_ids, parse_blocks  # noqa: E402


def page(tokens: list[tuple]) -> str:
    """ブロックの表記の列を AsciiDoc のテキストにする (文書見出しは付けない)。

    表記:
        ("P", text)               段落
        ("L", text)               リスト項目 ``* text``
        ("L", text, xref)         ``xref:<xref>.adoc[]`` を含むリスト項目
        ("H2", title) / ("H3", title)  見出し
        ("A", id)                 次の行の見出しのアンカー ``[[id]]``
        ("C", title, body)        タイトル付きのコードブロック。body は文字列か行のリスト
        ("C", title, body, id)    ``[#id]`` 付きのコードブロック (``[source]`` なし)
        ("N", text)               ``NOTE: text``
    """
    chunks: list[str] = []
    pending_anchor: str | None = None
    for tok in tokens:
        kind = tok[0]
        if kind == "A":
            pending_anchor = f"[[{tok[1]}]]"
            continue
        if kind == "P":
            text = tok[1]
        elif kind == "L":
            text = f"* {tok[1]}"
            if len(tok) > 2:
                text += f" xref:{tok[2]}.adoc[]"
        elif kind in ("H2", "H3", "H4"):
            text = "=" * int(kind[1]) + " " + tok[1]
        elif kind == "C":
            body = tok[2] if isinstance(tok[2], list) else [tok[2]]
            # パーサは区切り行の前の属性行を 1 行だけまとめる (2.4.1) ため、
            # アンカー付きでは [source,bash] を付けない
            if len(tok) > 3:
                lines = [f"[#{tok[3]}]", f".{tok[1]}"]
            else:
                lines = [f".{tok[1]}", "[source,bash]"]
            lines += ["----", *body, "----"]
            text = "\n".join(lines)
        elif kind == "N":
            text = f"NOTE: {tok[1]}"
        else:
            raise ValueError(f"unknown token: {tok!r}")
        if pending_anchor is not None:
            text = pending_anchor + "\n" + text
            pending_anchor = None
        chunks.append(text)
    if pending_anchor is not None:
        chunks.append(pending_anchor)
    return "\n\n".join(chunks) + "\n"


def blocks(tokens: list[tuple]) -> list[Block]:
    result = parse_blocks(page(tokens))
    generate_block_ids(result)
    return result


def view(result) -> dict:
    """対応づけの結果を、比べやすい形にそのまま並べる (集合にまとめない)。"""
    return {
        "pairs": [(p.old, p.new, p.kind, p.moved, p.step) for p in result.pairs],
        "added": list(result.added),
        "deleted": list(result.deleted),
        "skeleton": list(result.skeleton),
        "intervals": [
            (iv.old_start, iv.old_end, iv.new_start, iv.new_end) for iv in result.intervals
        ],
        "sections": dict(result.sections),
        "ambiguous": [(list(o), list(n)) for o, n in result.ambiguous],
        "excluded_old": sorted(result.excluded_old),
        "excluded_new": sorted(result.excluded_new),
        "old_ids": [b.block_id for b in result.old_blocks],
        "new_ids": [b.block_id for b in result.new_blocks],
    }
