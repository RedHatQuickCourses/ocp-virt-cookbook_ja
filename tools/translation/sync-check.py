#!/usr/bin/env python3
"""upstream の変更を検知し、翻訳が必要なブロックを報告する。

スナップショットと upstream の英語を版間の対応づけ (SYNC-SPEC 5.5) で比較し、
変更があったブロックを、不変アンカー照合と合成 (5.3、5.6) で日本語ファイルの
行番号にマッピングして報告する。あわせて、訳漏れ (MISSING) と古い訳 (STALE)
を監査する。

使い方:
  # 全ファイルをチェック
  python3 tools/translation/sync-check.py

  # 特定のモジュールのみ
  python3 tools/translation/sync-check.py modules/networking/

  # upstream を先にフェッチしてからチェック
  python3 tools/translation/sync-check.py --fetch

  # ブロック単位の英語 diff を表示
  python3 tools/translation/sync-check.py --verbose
"""

from __future__ import annotations

import argparse
import difflib
import os
import sys
from collections import Counter

from _lib.block_parser import compute_block_hash, generate_block_ids, parse_blocks
from _lib.common import in_scope, is_sync_target, repo_relative
from _lib.coverage import find_missing_block_ids, find_stale_block_ids
from _lib.git_utils import (
    GitError,
    git_fetch,
    git_ls_tree_checked,
    git_resolve_commit,
    git_show,
)
from _lib.manifest import (
    MANIFEST_PATH,
    ManifestError,
    load_manifest_checked,
    save_manifest,
    update_block_status,
)
from _lib.sync_analysis import (
    COUNT_NAMES,
    LABEL_ORDER,
    FileAnalysis,
    analyze_file,
    select_targets,
)

SNAPSHOT_DIR = os.path.join("tools", "translation", "originals")

# 集計の行で使う名前 (``1 block outdated``、``2 blocks on hold`` など)
_TOTAL_NAMES = {
    "outdated": "outdated", "renamed": "renamed", "new": "new",
    "removed": "removed", "moved": "moved", "missing": "missing",
    "stale": "stale", "untranslated": "untranslated", "review": "to review",
    "hold": "on hold",
}


def _plural(n: int, singular: str, plural_form: str) -> str:
    """数値に応じた単数/複数形の文字列を返す。"""
    return f"{n} {singular}" if n == 1 else f"{n} {plural_form}"


def _error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# PR 1 の間だけ使う、旧実装と同じマニフェストの書き込み
# ---------------------------------------------------------------------------

def _legacy_updates(
    file_entry: dict,
    snapshot_content: str,
    upstream_content: str | None,
    ja_content: str | None,
) -> int:
    """非 dry-run の check で、PR 1 の前の実装と同じ内容をマニフェストに書く。

    報告は版間の対応づけで行うが、マニフェストの version 1 の状態の意味
    (``outdated`` / ``new`` / ``removed`` を ID で比べて書く) は PR 2 で
    version 2 に移行するまで変えない (SYNC-TEST-SPEC CK-11)。

    Returns:
        旧実装が保存の判断に使った件数 (0 なら保存しない)。
    """
    blocks = file_entry.get("blocks", {})
    if upstream_content is None:
        for block_id in list(blocks.keys()):
            update_block_status(file_entry, block_id, "removed")
        return len(blocks)

    upstream_blocks = parse_blocks(upstream_content)
    generate_block_ids(upstream_blocks)
    upstream_by_id = {b.block_id: i for i, b in enumerate(upstream_blocks)}

    file_outdated: list[str] = []
    file_removed: list[str] = []
    for block_id in sorted(blocks.keys()):
        info = blocks[block_id]
        if block_id in upstream_by_id:
            up_hash = compute_block_hash(upstream_blocks[upstream_by_id[block_id]].lines)
            if up_hash != info["en_hash"] and info["status"] != "new":
                file_outdated.append(block_id)
        else:
            file_removed.append(block_id)
    file_new = sorted(bid for bid in upstream_by_id if bid not in blocks)

    missing_ids = find_missing_block_ids(snapshot_content, ja_content)
    file_missing = sorted(
        bid for bid in missing_ids
        if blocks.get(bid, {}).get("status") == "synced"
        and bid not in file_outdated and bid not in file_removed
    )
    stale_ids = find_stale_block_ids(snapshot_content, ja_content)
    file_stale = sorted(
        bid for bid in stale_ids
        if blocks.get(bid, {}).get("status") == "synced"
        and bid not in file_outdated and bid not in file_removed
        and bid not in file_missing
    )

    for block_id in file_missing + file_stale:
        update_block_status(file_entry, block_id, "new")
        file_entry["blocks"][block_id]["synced_at"] = None
    for block_id in file_outdated:
        update_block_status(file_entry, block_id, "outdated")
    for block_id in file_removed:
        update_block_status(file_entry, block_id, "removed")
    for block_id in file_new:
        up_block = upstream_blocks[upstream_by_id[block_id]]
        file_entry["blocks"][block_id] = {
            "type": up_block.block_type,
            "en_hash": compute_block_hash(up_block.lines),
            "status": "new",
            "synced_at": None,
        }
    return (len(file_outdated) + len(file_new) + len(file_removed)
            + len(file_missing) + len(file_stale))


# ---------------------------------------------------------------------------
# 表示
# ---------------------------------------------------------------------------

def _print_file(fa: FileAnalysis, verbose: bool) -> None:
    counts = fa.counts
    parts = [
        f"{counts[COUNT_NAMES[label]]} {COUNT_NAMES[label]}"
        for label in LABEL_ORDER if counts[COUNT_NAMES[label]]
    ]
    if not parts:
        if fa.kept_shifted:
            print(f"{fa.rel_path}: {_plural(fa.kept_shifted, 'block kept', 'blocks kept')}"
                  " (IDs shifted)")
        elif fa.layout_only:
            print(f"{fa.rel_path}: layout only")
        else:
            print(f"{fa.rel_path}: synced")
        return
    print(f"{fa.rel_path}: {', '.join(parts)}")
    for line in fa.lines:
        print(line.render())
        if not verbose:
            continue
        if line.label in ("OUTDATED", "RENAMED") and line.old is not None and line.new is not None:
            old_lines = [ln + "\n" for ln in fa.old_blocks[line.old].lines]
            new_lines = [ln + "\n" for ln in fa.new_blocks[line.new].lines]
            for diff_line in difflib.unified_diff(
                old_lines, new_lines, fromfile="snapshot", tofile="upstream"
            ):
                print(f"    {diff_line}", end="" if diff_line.endswith("\n") else "\n")
        elif line.label in ("NEW", "REVIEW") and line.new is not None:
            for text in fa.new_blocks[line.new].lines:
                print(f"    {text}")
    if fa.kept_shifted:
        print(f"  {_plural(fa.kept_shifted, 'block kept', 'blocks kept')} (IDs shifted)")
    elif fa.layout_only:
        print("  layout only")


# ---------------------------------------------------------------------------
# メイン処理
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=["modules"],
        help="チェック範囲 (デフォルト: modules)",
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="チェック前に remote を fetch する",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="変更ブロックの英語 diff と、新しいブロックの英語を表示",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="マニフェストを更新しない (レポートのみ)",
    )
    parser.add_argument(
        "--upstream-ref",
        default="upstream/main",
        help="比較する upstream の版 (ref またはコミット SHA。デフォルト: upstream/main)",
    )
    args = parser.parse_args()

    # 1. マニフェストの読み込み
    if not os.path.exists(MANIFEST_PATH):
        _error("manifest.json not found. Run sync-init.py first.")
    try:
        manifest = load_manifest_checked()
    except ManifestError as e:
        _error(str(e))

    # 2. 対象版の固定 (以降はこの SHA だけを読む)
    if args.fetch:
        remote = args.upstream_ref.split("/")[0] if "/" in args.upstream_ref else "upstream"
        print(f"Fetching {remote}...", flush=True)
        try:
            git_fetch(remote)
        except RuntimeError as e:
            _error(str(e))
    try:
        sha = git_resolve_commit(args.upstream_ref)
    except GitError as e:
        _error(str(e))
    print(f"TARGET    {args.upstream_ref} = {sha}")

    # 3. 対象ページの列挙
    try:
        tree = git_ls_tree_checked(sha)
    except GitError as e:
        _error(f"cannot list files at {sha} ({e})")
    # 管理対象のファイルの存在は、絞り込む前のツリーで判定する (旧 sync-init が
    # 登録した pages/ 以外のファイルも、upstream にあれば削除とみなさない)
    tree_all = set(tree)
    scopes = [repo_relative(p) for p in args.paths]
    files = manifest["files"]
    managed_upstream = {entry.get("upstream_path", rel) for rel, entry in files.items()}
    targets = select_targets(files, scopes)
    new_pages = sorted(
        p for p in tree_all
        if is_sync_target(p) and p not in managed_upstream and in_scope(p, scopes)
    )

    # 4. 各ファイル
    files_with_changes = 0
    files_synced = 0
    totals: Counter = Counter()
    deleted_pages: list[str] = []
    legacy_changes = 0

    for rel_path in targets:
        file_entry = files[rel_path]
        upstream_path = file_entry.get("upstream_path", rel_path)
        snapshot_path = os.path.join(SNAPSHOT_DIR, rel_path)
        snapshot_content = None
        if os.path.exists(snapshot_path):
            with open(snapshot_path, encoding="utf-8") as fh:
                snapshot_content = fh.read()

        # upstream で削除されたページ (スナップショットがなくても報告する)
        if upstream_path not in tree_all:
            deleted_pages.append(rel_path)
            if snapshot_content is not None:
                totals["removed"] += len(parse_blocks(snapshot_content))
                # 旧実装はスナップショットのないファイルを書き換えなかった
                if not args.dry_run:
                    legacy_changes += _legacy_updates(file_entry, snapshot_content, None, None)
            else:
                totals["removed"] += len(file_entry.get("blocks", {}))
            continue

        if snapshot_content is None:
            print()
            print(f"{rel_path}: snapshot not found (skipped)")
            continue
        ja_content = None
        if os.path.exists(rel_path):
            with open(rel_path, encoding="utf-8") as fh:
                ja_content = fh.read()
        upstream_content = git_show(sha, upstream_path)
        if upstream_content is None:
            _error(f"cannot read {upstream_path} at {sha}")

        fa = analyze_file(rel_path, file_entry, snapshot_content, upstream_content, ja_content)
        print()
        _print_file(fa, args.verbose)
        if fa.lines or fa.kept_shifted or fa.layout_only:
            files_with_changes += 1
        else:
            files_synced += 1
        totals.update(fa.counts)

        # 重複する ID (3.4) があるファイルは、ID で書くと別のブロックの状態を
        # 上書きするため保存しない (HOLD として表示済み)
        if not args.dry_run and not fa.duplicates:
            legacy_changes += _legacy_updates(
                file_entry, snapshot_content, upstream_content, ja_content
            )

    # 5. 管理対象外の upstream ページと、upstream で削除されたページ
    if new_pages or deleted_pages:
        print()
        for path in new_pages:
            print(f"NEW PAGE  {path}")
        for path in deleted_pages:
            print(f"DELETED PAGE  {path}")

    # 集計
    print()
    summary: list[str] = []
    if files_with_changes:
        summary.append(_plural(files_with_changes, "file with changes", "files with changes"))
    if files_synced:
        summary.append(_plural(files_synced, "file synced", "files synced"))
    if new_pages:
        summary.append(_plural(len(new_pages), "new page", "new pages"))
    if deleted_pages:
        summary.append(_plural(len(deleted_pages), "deleted page", "deleted pages"))
    if not targets or not summary:
        summary.insert(0, "0 files checked")
    print(", ".join(summary))
    block_parts = [
        _plural(totals[key], f"block {name}", f"blocks {name}")
        for key, name in _TOTAL_NAMES.items() if totals[key]
    ]
    if block_parts:
        print(", ".join(block_parts))

    # 6. マニフェストの保存 (PR 1 の間は旧実装と同じ内容)
    if not args.dry_run and legacy_changes:
        save_manifest(manifest)


if __name__ == "__main__":
    main()
