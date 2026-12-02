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

from .anchor_matching import find_unmatched_en_blocks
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
