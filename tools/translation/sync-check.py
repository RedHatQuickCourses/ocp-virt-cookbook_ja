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

from _lib.block_parser import parse_blocks
from _lib.common import in_scope, is_sync_target, repo_relative
from _lib.finalize import MigrationError, migrate_v1, verify_snapshots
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
)
from _lib.sync_analysis import (
    FileAnalysis,
    analyze_file,
    select_targets,
    write_audit,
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
# 表示
# ---------------------------------------------------------------------------

def _print_file(fa: FileAnalysis, verbose: bool) -> None:
    if not verbose or not fa.lines:
        for text in fa.report():
            print(text)
        return
    print(fa.summary())
    for line in fa.lines:
        print(line.render())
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
    for note in fa.notes():
        print(f"  {note}")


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

    # 1. マニフェストの読み込み (version 1 はメモリの上で version 2 に読み替える。6.4.1)
    if not os.path.exists(MANIFEST_PATH):
        _error("manifest.json not found. Run sync-init.py first.")
    try:
        manifest = migrate_v1(load_manifest_checked(MANIFEST_PATH))
    except (ManifestError, MigrationError) as e:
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

    # マニフェストとスナップショットの整合性 (6.4.2)。対象 SHA にないファイル
    # (削除するもの) は確かめない。--dry-run では復旧した内容をメモリの上だけで使う
    existing = [rel for rel in targets
                if files[rel].get("upstream_path", rel) in tree_all]
    consistency = verify_snapshots(manifest, existing, git_show, write=not args.dry_run)
    for message in consistency.messages:
        print(message)
    if consistency.errors:
        for message in consistency.errors:
            print(f"Error: {message}", file=sys.stderr)
        sys.exit(1)

    # 4. 各ファイル
    files_with_changes = 0
    files_synced = 0
    totals: Counter = Counter()
    deleted_pages: list[str] = []
    audit_changes = 0

    for rel_path in targets:
        file_entry = files[rel_path]
        upstream_path = file_entry.get("upstream_path", rel_path)

        # upstream で削除されたページ (スナップショットがなくても報告する)
        if upstream_path not in tree_all:
            deleted_pages.append(rel_path)
            snapshot_path = os.path.join(SNAPSHOT_DIR, rel_path)
            if os.path.exists(snapshot_path):
                with open(snapshot_path, encoding="utf-8") as fh:
                    totals["removed"] += len(parse_blocks(fh.read()))
            else:
                totals["removed"] += len(file_entry.get("blocks", {}))
            continue

        snapshot_content = consistency.snapshots.get(rel_path)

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
        if fa.lines or fa.notes():
            files_with_changes += 1
        else:
            files_synced += 1
        totals.update(fa.counts)

        # 重複する ID (3.4) があるファイルは、ID で書くと別のブロックの状態を
        # 上書きするため保存しない (HOLD として表示済み)
        if not args.dry_run and not fa.duplicates:
            audit_changes += write_audit(file_entry, fa)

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
    # 報告できた管理対象 (分析したファイルと削除ページ) がなければ 0 件と書く
    if files_with_changes + files_synced + len(deleted_pages) == 0:
        summary.insert(0, "0 files checked")
    print(", ".join(summary))
    block_parts = [
        _plural(totals[key], f"block {name}", f"blocks {name}")
        for key, name in _TOTAL_NAMES.items() if totals[key]
    ]
    if block_parts:
        print(", ".join(block_parts))

    # 6. マニフェストの保存 (監査の結果だけ。英語の変化は保存しない)
    if not args.dry_run and audit_changes:
        save_manifest(manifest)


if __name__ == "__main__":
    main()
