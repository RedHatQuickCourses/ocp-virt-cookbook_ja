#!/usr/bin/env python3
"""日本語ファイルの翻訳カバレッジ判定。

英語 (スナップショットまたは upstream) のブロックのうち、日本語ファイルに
対応するブロックがないものを検出する。マニフェストに「翻訳済み (synced)」と
登録してよいかを、日本語ファイルの実際の内容から判断するために使う。

判定には ``sync-translate.py`` の既存ファイル更新処理と同じ照合
(:func:`anchor_matching.find_unmatched_en_blocks`) を使うため、ここで欠落と
判定したブロックは、更新処理でも翻訳対象として扱われる。
"""

from __future__ import annotations

import re

from .anchor_matching import find_unmatched_en_blocks, match_blocks
from .block_parser import generate_block_ids, parse_blocks
from .manifest import update_block_status


def find_missing_block_ids(en_content: str, ja_content: str | None) -> set[str]:
    """日本語ファイルに欠落している英語ブロックの ID を返す。

    Args:
        en_content: 英語ファイルの内容 (日本語が対応している版)。
        ja_content: 日本語ファイルの内容。ファイルが存在しない場合は None。

    Returns:
        欠落しているブロック ID の集合。``ja_content`` が None なら全ブロック。
    """
    en_blocks = parse_blocks(en_content)
    generate_block_ids(en_blocks)
    if ja_content is None:
        return {b.block_id for b in en_blocks}
    ja_blocks = parse_blocks(ja_content)
    generate_block_ids(ja_blocks)
    return {
        en_blocks[i].block_id
        for i in find_unmatched_en_blocks(en_blocks, ja_blocks)
    }


def audit_file_entry(
    file_entry: dict, snapshot_content: str, ja_content: str | None
) -> list[str]:
    """``synced`` なのに日本語ファイルに欠落しているブロックを ``new`` に戻す。

    Args:
        file_entry: マニフェストのファイルエントリ (インプレースで更新する)。
        snapshot_content: 英語スナップショットの内容。
        ja_content: 日本語ファイルの内容。ファイルが存在しない場合は None。

    Returns:
        ``new`` に戻したブロック ID のリスト (昇順)。
    """
    missing = find_missing_block_ids(snapshot_content, ja_content)
    changed: list[str] = []
    for block_id in sorted(missing):
        info = file_entry["blocks"].get(block_id)
        if info is not None and info["status"] == "synced":
            update_block_status(file_entry, block_id, "new")
            info["synced_at"] = None
            changed.append(block_id)
    return changed


# 翻訳しても変わらないはずの記述。英語にあって日本語にない場合、日本語は
# 古い版の英語を訳したまま更新されていない (例: 英語は ``{ocp-min-version}``
# に置き換わったが、日本語は ``4.18`` のまま)。
_RE_ATTR_REF = re.compile(r"(?<!\\)\{([a-z][a-z0-9_-]*)\}")
_RE_URL = re.compile(r"https?://[^\s\[\]]+")
# Asciidoctor の組み込みの文字参照 (日本語では不要になることがある)
_BUILTIN_ATTRS = frozenset({
    "nbsp", "zwsp", "wj", "sp", "empty", "blank", "startsb", "endsb",
    "vbar", "caret", "asterisk", "tilde", "apos", "apostrophe", "backslash",
    "backtick", "two-colons", "two-semicolons", "cpp", "pp", "amp", "lt",
    "gt", "plus", "quot", "deg", "ldquo", "rdquo", "lsquo", "rsquo",
})
# 日本語訳を持つが、不変の記述を比べても意味のないブロック
_STALE_CHECK_SKIP = frozenset({"code_block", "literal_block", "block_attribute"})


def stale_refs(en_lines: list[str], ja_lines: list[str]) -> set[str]:
    """英語にあって日本語にない属性参照と URL を返す。"""
    en_text = "\n".join(en_lines)
    ja_text = "\n".join(ja_lines)
    missing = {
        "{" + name + "}"
        for name in set(_RE_ATTR_REF.findall(en_text))
        - set(_RE_ATTR_REF.findall(ja_text))
        if name not in _BUILTIN_ATTRS
    }
    missing |= set(_RE_URL.findall(en_text)) - set(_RE_URL.findall(ja_text))
    return missing


def find_stale_block_ids(en_content: str, ja_content: str | None) -> set[str]:
    """日本語の訳が英語より古い (不変の記述が欠けている) ブロックの ID を返す。

    照合できた英語・日本語のブロックの組のうち、英語にある属性参照
    (``{ocp-min-version}`` など) や URL が日本語にないものを返す。
    """
    if ja_content is None:
        return set()
    en_blocks = parse_blocks(en_content)
    generate_block_ids(en_blocks)
    ja_blocks = parse_blocks(ja_content)
    generate_block_ids(ja_blocks)
    stale: set[str] = set()
    for e, j in match_blocks(en_blocks, ja_blocks):
        en_b = en_blocks[e]
        if en_b.block_type in _STALE_CHECK_SKIP:
            continue
        if stale_refs(en_b.lines, ja_blocks[j].lines):
            stale.add(en_b.block_id)
    return stale


def audit_stale_blocks(
    file_entry: dict, snapshot_content: str, ja_content: str | None
) -> list[str]:
    """``synced`` なのに訳が英語より古いブロックを ``new`` に戻す。

    ``new`` に戻したブロックは、``sync-translate.py`` が現在の日本語訳を
    もとに英語に合わせて訳し直す。

    Returns:
        ``new`` に戻したブロック ID のリスト (昇順)。
    """
    changed: list[str] = []
    for block_id in sorted(find_stale_block_ids(snapshot_content, ja_content)):
        info = file_entry["blocks"].get(block_id)
        if info is not None and info["status"] == "synced":
            update_block_status(file_entry, block_id, "new")
            info["synced_at"] = None
            changed.append(block_id)
    return changed
