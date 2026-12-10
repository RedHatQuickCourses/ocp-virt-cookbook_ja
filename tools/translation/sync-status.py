#!/usr/bin/env python3
"""翻訳カバレッジダッシュボードスクリプト。

翻訳状況の全体ダッシュボードを表示する。管理対象ファイルのステータスサマリー、
未翻訳ファイルの一覧を出力する。各ファイルは ``sync-check.py`` と同じ版間の
対応づけ (SYNC-SPEC 5.5) で分類する。マニフェストとスナップショットは
書き換えない。

使い方:
  # フルダッシュボード
  python3 tools/translation/sync-status.py

  # サマリーのみ (ファイルの明細なし)
  python3 tools/translation/sync-status.py --summary

  # 特定ディレクトリに絞って表示
  python3 tools/translation/sync-status.py modules/networking/

  # upstream の版を指定
  python3 tools/translation/sync-status.py --upstream-ref origin/main
"""

from __future__ import annotations

import argparse
import os
import sys
import unicodedata

from _lib.common import in_scope, is_sync_target, repo_relative
from _lib.composition import SYNCED
from _lib.finalize import MigrationError, migrate_v1, verify_snapshots
from _lib.git_utils import GitError, git_ls_tree_checked, git_resolve_commit, git_show
from _lib.manifest import MANIFEST_PATH, ManifestError, load_manifest_checked
from _lib.sync_analysis import analyze_file, select_targets

_LABEL_WIDTH = 22
_PATH_WIDTH = 55


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _count_line(label: str, value: str) -> str:
    """ラベルを表示幅 22 に揃え、続けて値を書く。"""
    return label + " " * max(_LABEL_WIDTH - _width(label), 1) + value


def _error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=["modules"],
        help="範囲。デフォルト: modules",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="件数だけを表示する (ファイルの明細と未管理のパスの一覧を出さない)",
    )
    parser.add_argument(
        "--upstream-ref",
        default="upstream/main",
        help="比較する upstream の版 (ref またはコミット SHA。デフォルト: upstream/main)",
    )
    args = parser.parse_args()

    # 1. マニフェスト (ない場合は、すべて未管理として表示する)。version 1 は
    # メモリの上で version 2 に読み替える (6.4.1。書き出さない)
    if os.path.exists(MANIFEST_PATH):
        try:
            manifest = migrate_v1(load_manifest_checked(MANIFEST_PATH))
        except (ManifestError, MigrationError) as e:
            _error(str(e))
    else:
        manifest = {"version": 2, "files": {}}
    files = manifest["files"]

    # 2. 対象版の固定
    try:
        sha = git_resolve_commit(args.upstream_ref)
    except GitError as e:
        _error(str(e))

    # 3. 対象のファイル
    try:
        tree = git_ls_tree_checked(sha)
    except GitError as e:
        _error(f"cannot list files at {sha} ({e})")
    if not tree:
        print(f"Warning: no upstream files found at {sha}", file=sys.stderr)
    # 管理対象のファイルの存在は、絞り込む前のツリーで判定する (sync-check.py と同じ)
    tree_all = set(tree)
    scopes = [repo_relative(p) for p in args.paths]
    upstream_pages = sorted(p for p in tree_all if is_sync_target(p) and in_scope(p, scopes))
    managed_upstream = {entry.get("upstream_path", rel) for rel, entry in files.items()}
    targets = select_targets(files, scopes)

    # マニフェストとスナップショットの整合性 (6.4.2)。status は書き込まず、
    # 復旧した内容をメモリの上のスナップショットとして使う
    existing = [rel for rel in targets if files[rel].get("upstream_path", rel) in tree_all]
    consistency = verify_snapshots(manifest, existing, git_show, write=False)
    for message in consistency.messages:
        print(message)
    if consistency.errors:
        for message in consistency.errors:
            print(f"Error: {message}", file=sys.stderr)
        sys.exit(1)

    # 4. 分類
    synced_files: list[str] = []
    changed: list[tuple[str, str]] = []
    untranslated: list[tuple[str, str]] = []
    deleted: list[str] = []
    total_synced = 0
    total_tracked = 0

    for rel_path in targets:
        entry = files[rel_path]
        upstream_path = entry.get("upstream_path", rel_path)
        if upstream_path not in tree_all:
            deleted.append(rel_path)
            continue
        snapshot = consistency.snapshots.get(rel_path)
        if snapshot is None:
            changed.append((rel_path, "snapshot not found"))
            continue
        upstream = git_show(sha, upstream_path)
        if upstream is None:
            _error(f"cannot read {upstream_path} at {sha}")
        ja = None
        if os.path.exists(rel_path):
            with open(rel_path, encoding="utf-8") as fh:
                ja = fh.read()
        fa = analyze_file(rel_path, entry, snapshot, upstream, ja)

        total_tracked += len(fa.old_blocks)
        total_synced += sum(
            1 for i in range(len(fa.old_blocks)) if fa.states.get(i, SYNCED) == SYNCED
        )

        counts = fa.counts
        # 「要反映」は英語の変化があるページ (7.5)。英語が同じで、翻訳状態や
        # 重複 ID だけが理由の HOLD は「未訳あり」に書き添える
        if fa.has_english_change or counts["review"]:
            parts = [
                f"{counts[k]} {k}"
                for k in ("outdated", "renamed", "new", "removed", "moved", "review", "hold")
                if counts[k]
            ]
            if not parts:
                parts = fa.notes()
            n, unlabeled = fa.to_translate()
            if n == 0 and unlabeled:
                suffix = "(0 to translate: xref without label)"
            else:
                suffix = f"({n} to translate)"
            changed.append((rel_path, f"{', '.join(parts)} {suffix}"))
        summary = fa.untranslated_summary()
        held_here = counts["hold"] if not (fa.has_english_change or counts["review"]) else 0
        if summary or held_here:
            items = [f"{n} {text}" for text, n in sorted(summary.items())]
            if held_here:
                items.append(f"{held_here} hold")
            untranslated.append((rel_path, ", ".join(items)))
        if not fa.has_english_change and not summary and not counts["hold"]:
            synced_files.append(rel_path)

    # 件数は、範囲の中で対象 SHA にある管理対象 (日本語のパスで選んだものを
    # 含む) と、範囲の中の未管理のページから数える
    unmanaged = [p for p in upstream_pages if p not in managed_upstream]
    managed_count = len(targets) - len(deleted)

    # 5. 出力
    print(f"=== Translation Status ({args.upstream_ref} = {sha[:12]}) ===")
    print()
    total = managed_count + len(unmanaged)
    if total:
        print(_count_line(
            "管理対象ファイル:",
            f"{managed_count:>3,} / {total:,} upstream files ({managed_count / total * 100:.1f}%)",
        ))
    else:
        print(_count_line("管理対象ファイル:", f"{managed_count:>3,} / 0 upstream files"))
    print(_count_line("同期済み:", f"{len(synced_files):>3,}"))
    print(_count_line("要反映:", f"{len(changed):>3,}"))
    if not args.summary:
        for path, detail in changed:
            print(f"  {path:<{_PATH_WIDTH}} {detail}")
    print(_count_line("未訳あり:", f"{len(untranslated):>3,}"))
    if not args.summary:
        for path, detail in untranslated:
            print(f"  {path:<{_PATH_WIDTH}} {detail}")
    print(_count_line("upstream で削除:", f"{len(deleted):>3,}"))
    if not args.summary:
        for path in deleted:
            print(f"  {path}")
    print()
    print(_count_line("未翻訳 upstream ファイル:", f"{len(unmanaged):>3,}"))
    if not args.summary:
        for path in unmanaged:
            print(f"  {path}")
    print()
    if total_tracked:
        print(
            f"Total blocks: {total_synced:,} synced / {total_tracked:,} tracked "
            f"({total_synced / total_tracked * 100:.1f}%)"
        )
    else:
        print("Total blocks: 0 synced / 0 tracked")


if __name__ == "__main__":
    main()
