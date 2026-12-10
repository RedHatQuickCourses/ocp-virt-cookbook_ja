#!/usr/bin/env python3
"""構造一致バリデーションスクリプト。

英語スナップショットと日本語ファイルのブロック構造が 1:1 で対応していることを
検証する。運用ルール (段落の統合・分割・並べ替え禁止) の違反を検出する。

使い方:
  # 全管理対象ファイルを検証
  python3 tools/translation/validate-structure.py

  # 特定ファイルのみ
  python3 tools/translation/validate-structure.py modules/networking/pages/linux-bridges.adoc

  # CI用: 違反か検査不能のファイルがあれば非ゼロ終了
  python3 tools/translation/validate-structure.py --strict

コードブロックの内容は比べない (check-code.py で調べる)。
マニフェストがない・読めない場合と、作業ツリーにもマニフェストにもないパスを
指定した場合は、終了コード 2。
"""

import argparse
import os
import re
import sys
from collections import defaultdict

from _lib.block_parser import _RE_ANCHOR_BRACKET, generate_block_ids, parse_blocks
from _lib.common import in_scope, repo_relative
from _lib.manifest import MANIFEST_PATH, ManifestError, load_manifest_checked

ORIGINALS_DIR = "tools/translation/originals"

# ID だけの省略形 ([#id])。ロールやオプションを含むもの ([#id.role]、[#id%opt]) は除く
_RE_BARE_ID_SHORTHAND = re.compile(r"^\[#[^\].%,\s]+\]\s*$")


def _files_in_scope(manifest: dict, paths: list[str]) -> list[str]:
    """マニフェストのキー (日本語のパス) のうち、範囲に入るものをパス順に返す。

    範囲は :func:`repo_relative` で直してから、パスの成分の境界で比べる
    (SYNC-SPEC 7「パスの正規化と範囲の判定」)。``paths`` が空なら全部。
    """
    all_files = sorted(manifest.get("files", {}).keys())
    if not paths:
        return all_files
    scopes = [repo_relative(p) for p in paths]
    return [f for f in all_files if in_scope(f, scopes)]


def _missing_paths(manifest: dict, paths: list[str]) -> list[str]:
    """作業ツリーにもマニフェストにもないパス (引数のまま返す)。"""
    keys = list(manifest.get("files", {}))
    missing = []
    for p in paths:
        rel = repo_relative(p)
        if os.path.exists(p) or any(in_scope(k, [rel]) for k in keys):
            continue
        missing.append(p)
    return missing


def _is_anchor_only(block) -> bool:
    """アンカーだけの ``block_attribute`` (すべての行が ``[[id]]`` か ``[#id]``)。

    JA にだけあるアンカー (SYNC-SPEC 9.29) は見出しの直前の行にあり、前の区間の
    ブロックになるため、数えると違反になる。英日とも数えない。ロールや
    オプションも付ける ``[#id.role]`` は、アンカーだけではないので数える。
    """
    return block.block_type == "block_attribute" and all(
        _RE_ANCHOR_BRACKET.match(line) or _RE_BARE_ID_SHORTHAND.match(line)
        for line in block.lines
    )


def _section_level(line: str) -> int:
    """セクションヘッダー行の階層レベルを返す。

    ``== Title`` -> 2, ``=== Title`` -> 3, etc.
    """
    m = re.match(r"^(={2,5})\s", line)
    if m:
        return len(m.group(1))
    return 0


def _group_by_section(blocks: list) -> dict[str, list]:
    """ブロックリストをセクションパスごとにグルーピングする。

    Returns:
        セクションパスをキー、ブロックリストを値とする辞書。
    """
    groups: dict[str, list] = defaultdict(list)
    for block in blocks:
        groups[block.section_path].append(block)
    return dict(groups)


def _count_types(blocks: list) -> dict[str, int]:
    """ブロックリスト内のブロック種別ごとの出現回数を返す。"""
    counts: dict[str, int] = defaultdict(int)
    for block in blocks:
        if _is_anchor_only(block):
            continue
        counts[block.block_type] += 1
    return dict(counts)


def _split_by_section_order(blocks: list) -> list[tuple[str, list]]:
    """ブロックリストをセクション境界で分割し、出現順のリストで返す。

    Returns:
        ``(section_label, blocks_in_section)`` のリスト (出現順)。
    """
    sections: list[tuple[str, list]] = []
    current_label = "_root"
    current_blocks: list = []
    for b in blocks:
        if b.block_type == "section_header":
            if current_blocks:
                sections.append((current_label, current_blocks))
            current_label = b.section_path
            current_blocks = [b]
        else:
            current_blocks.append(b)
    if current_blocks:
        sections.append((current_label, current_blocks))
    return sections


def _root_and_sections(blocks: list) -> tuple[list, list[tuple[str, list]]]:
    """最初の見出しより前のブロック (``_root``) と、見出しで始まる区間の列。"""
    secs = _split_by_section_order(blocks)
    if secs and secs[0][1][0].block_type != "section_header":
        return secs[0][1], secs[1:]
    return [], secs


def _validate_file(en_content: str, ja_content: str, rel_path: str) -> list[str]:
    """1ファイルの構造一致を検証し、違反メッセージのリストを返す。

    EN と JA のセクションはスラッグが異なる (英語 vs 日本語) ため、
    セクション名ではなく **出現順** で1:1に対応づけて比較する。

    Args:
        en_content: 英語スナップショットのテキスト。
        ja_content: 日本語ファイルのテキスト。
        rel_path: 表示用の相対パス。

    Returns:
        違反メッセージのリスト (空なら OK)。
    """
    en_blocks = parse_blocks(en_content)
    generate_block_ids(en_blocks)
    ja_blocks = parse_blocks(ja_content)
    generate_block_ids(ja_blocks)
    # アンカーだけのブロックは、区間に分ける前に除く (最初の見出しの直前に
    # JA にだけあるアンカーが、JA にだけ _root の区間を作らないように)
    en_blocks = [b for b in en_blocks if not _is_anchor_only(b)]
    ja_blocks = [b for b in ja_blocks if not _is_anchor_only(b)]

    violations: list[str] = []

    # --- (e) セクション見出しの順序と階層レベルが一致するか検証 ---
    en_headers = [b for b in en_blocks if b.block_type == "section_header"]
    ja_headers = [b for b in ja_blocks if b.block_type == "section_header"]

    if len(en_headers) != len(ja_headers):
        violations.append(
            f"  WARNING  section heading count: "
            f"EN has {len(en_headers)}, JA has {len(ja_headers)}"
        )
    else:
        for idx, (en_h, ja_h) in enumerate(zip(en_headers, ja_headers)):
            en_level = _section_level(en_h.lines[0]) if en_h.lines else 0
            ja_level = _section_level(ja_h.lines[0]) if ja_h.lines else 0
            if en_level != ja_level:
                violations.append(
                    f"  WARNING  section heading #{idx + 1}: "
                    f"EN level {en_level}, JA level {ja_level}\n"
                    f"           (ja: L{ja_h.start_line})"
                )

    # --- (d) セクションごとにブロック種別の数を比較 ---
    # _root の区間は _root どうしで比べ (片方になければ空とみなす)、見出しで
    # 始まる区間はその後に出現順に組にする
    en_root, en_secs = _root_and_sections(en_blocks)
    ja_root, ja_secs = _root_and_sections(ja_blocks)
    pairs = [(("_root", en_root), ("_root", ja_root))] if en_root or ja_root else []
    pairs += list(zip(en_secs, ja_secs))

    for (en_label, en_group), (ja_label, ja_group) in pairs:
        display_label = ja_label if ja_label != "_root" else en_label

        en_counts = _count_types(en_group)
        ja_counts = _count_types(ja_group)

        all_types = sorted(set(list(en_counts.keys()) + list(ja_counts.keys())))
        for btype in all_types:
            if btype == "section_header":
                continue
            en_n = en_counts.get(btype, 0)
            ja_n = ja_counts.get(btype, 0)
            if en_n != ja_n:
                ja_type_blocks = [b for b in ja_group
                                  if b.block_type == btype and not _is_anchor_only(b)]
                if ja_type_blocks:
                    ja_start = ja_type_blocks[0].start_line
                    ja_end = ja_type_blocks[-1].end_line
                    line_info = f"L{ja_start}-{ja_end}"
                else:
                    line_info = "N/A"

                hint = ""
                if ja_n > en_n:
                    hint = " -- paragraph may have been split"
                elif ja_n < en_n:
                    hint = " -- paragraph may have been merged"

                violations.append(
                    f'  WARNING  section "{display_label}": '
                    f"EN has {en_n} {btype}, JA has {ja_n}\n"
                    f"           (ja: {line_info}{hint})"
                )

    # コードブロックの内容は比べない。タイトルとコメントの訳、意図して訳した図、
    # JA にだけある [source,text] を区別して比べるのは check-code.py (SYNC-SPEC 9.35)

    return violations


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=["modules"],
        help="検証対象のファイルまたはディレクトリ (デフォルト: modules)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="違反か検査不能のファイルがあれば終了コード 1 で終了 (CI 用)",
    )
    args = parser.parse_args()

    # 1. マニフェスト (検査を始められなければ終了コード 2。SYNC-SPEC 7 の終了コード)
    if not os.path.exists(MANIFEST_PATH):
        _error(f"{MANIFEST_PATH} not found. "
               "Run sync-init.py first to initialize the manifest.")
    try:
        manifest = load_manifest_checked(MANIFEST_PATH)
    except ManifestError as e:
        _error(str(e))
    except OSError as e:
        _error(f"{MANIFEST_PATH}: cannot be read ({e.strerror or e})")
    if not manifest["files"]:
        _error("manifest contains no file entries. "
               "Run sync-init.py first to register files.")

    for path in _missing_paths(manifest, args.paths):
        _error(f"{path} not found")

    # マニフェスト内のファイルを指定パスでフィルタリング
    target_files = _files_in_scope(manifest, args.paths)

    if not target_files:
        print("No managed files found for the specified paths.", file=sys.stderr)
        sys.exit(0)

    files_ok = 0
    files_with_violations = 0
    files_not_checked = 0

    for rel_path in target_files:
        snapshot_path = os.path.join(ORIGINALS_DIR, rel_path)
        if not os.path.isfile(snapshot_path):
            files_not_checked += 1
            print(f"{rel_path}: not checked (snapshot not found)")
            print()
            continue
        if not os.path.isfile(rel_path):
            files_not_checked += 1
            print(f"{rel_path}: not checked (JA file not found)")
            print()
            continue

        with open(snapshot_path, encoding="utf-8") as f:
            en_content = f.read()
        with open(rel_path, encoding="utf-8") as f:
            ja_content = f.read()

        violations = _validate_file(en_content, ja_content, rel_path)

        if violations:
            files_with_violations += 1
            print(f"{rel_path}: {len(violations)} violations")
            for v in violations:
                print(v)
        else:
            files_ok += 1
            print(f"{rel_path}: OK ({len(parse_blocks(ja_content))} blocks)")
        print()

    # サマリー出力 (0 の項目は省く)
    parts = []
    for n, text in ((files_with_violations, "with violations"),
                    (files_ok, "OK"),
                    (files_not_checked, "not checked")):
        if n:
            parts.append(f"{n} file{'s' if n != 1 else ''} {text}")
    if parts:
        print(", ".join(parts))

    # --strict: 違反か検査不能のファイルがあれば終了コード 1
    if args.strict and (files_with_violations or files_not_checked):
        sys.exit(1)


def _error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
