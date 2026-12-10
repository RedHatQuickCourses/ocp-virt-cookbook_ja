#!/usr/bin/env python3
"""翻訳反映済みマークスクリプト。

翻訳者が日本語ファイルを upstream の対象版に合わせて更新した後、ファイルを
「反映済み」としてマークする。スナップショットを対象版の英語に進め、
マニフェストのブロックを対象版の ID で作り直す (確定処理。SYNC-SPEC 7.3)。
各ブロックの状態は、対象版の英語と日本語の監査で決める。マークはファイル単位。

日本語の内容が対象版に合っているかは確認しない (監査で分かるのは、訳の有無と、
属性参照・URL の欠けだけ)。日本語を更新してから実行する。

使い方:
  # ファイルをマーク (sync-check.py が表示した SHA を渡すと、check と同じ版でマークする)
  python3 tools/translation/sync-mark.py modules/networking/pages/linux-bridges.adoc \\
    --upstream-ref 9070170b8d74a9f327fa7b90bdc7262254b7267b

  # 全管理対象ファイルをマーク
  python3 tools/translation/sync-mark.py --all

  # プレビュー
  python3 tools/translation/sync-mark.py --dry-run
"""

from __future__ import annotations

import argparse
import os
import sys

from _lib.common import in_scope, repo_relative
from _lib.finalize import (
    FinalizeError,
    FinalizeResult,
    MigrationError,
    finalize_file,
    migrate_v1,
    read_text,
    verify_snapshots,
)
from _lib.git_utils import (
    GitError,
    git_current_branch,
    git_ls_tree_checked,
    git_resolve_commit,
    git_show,
)
from _lib.manifest import MANIFEST_PATH, ManifestError, _utc_now_iso, load_manifest_checked
from _lib.progress import ProgressError, load_progress, save_progress, text_hash
from _lib.sync_analysis import ReportLine


def _now() -> str:
    """確定の時刻 (テストで差し替えて固定する)。"""
    return _utc_now_iso()


def _checkpoint(name: str, path: str) -> None:
    """中断点 (通常は何もしない。テストが差し替えて中断を注入する)。"""


def _error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def _plural(n: int, singular: str, plural_form: str) -> str:
    return f"{n} {singular}" if n == 1 else f"{n} {plural_form}"


def _print_result(result: FinalizeResult) -> None:
    if result.layout_only:
        print(f"{result.rel_path}: marked (layout only)")
        return
    print(f"{result.rel_path}: marked ({_plural(result.block_count, 'block', 'blocks')})")
    for block_id, detail in result.synced:
        print(ReportLine("SYNCED", block_id, (detail,)).render())
    for block_id in result.removed:
        print(ReportLine("REMOVED", block_id).render())
    for block_id, reason in result.untranslated:
        print(ReportLine("UNTRANSLATED", block_id, (reason,)).render())
    for block_id in result.stale:
        print(ReportLine("STALE", block_id).render())
    if result.kept:
        kept = _plural(result.kept, "block kept", "blocks kept")
        if result.shifted:
            kept += f" ({_plural(result.shifted, 'ID shifted', 'IDs shifted')})"
        print(f"  {kept}")


def _confirm_recovery_errors(progress: dict | None, marked: dict[str, str], sha: str) -> None:
    """プログレスファイルに復旧エラーがあるファイルに ``mark_confirmed`` を記録する (2h)。

    プログレスファイルは Git の管理外で、ブランチを切り替えても残る。記録するのは、
    中断した翻訳のブランチにいるときだけ (別のブランチのマニフェストを確定しても、
    再開する翻訳の確定にはならない)。
    """
    if not progress:
        return
    files = progress.get("files")
    if not isinstance(files, dict):
        return
    errors = [rel for rel in marked
              if isinstance(files.get(rel), dict) and files[rel].get("error")]
    if not errors:
        return
    branch = progress.get("branch")
    try:
        current = git_current_branch()
    except GitError:
        current = None
    if branch and current != branch:
        for rel in errors:
            print(f"NOTE      {rel} is not confirmed for --resume: the interrupted "
                  f"translation is on '{branch}'; run sync-mark.py on that branch")
        return
    changed = False
    for rel in errors:
        ja_text = marked[rel]
        files[rel]["mark_confirmed"] = {"target_sha": sha, "ja_hash": text_hash(ja_text)}
        changed = True
    if changed:
        save_progress(progress)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="対象ファイルまたはディレクトリ (デフォルト: modules)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="全管理対象ファイルを対象にする (paths とは一緒に指定できない)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="変更せずに結果を表示",
    )
    parser.add_argument(
        "--upstream-ref",
        default="upstream/main",
        help="マークする upstream の版 (ref またはコミット SHA。デフォルト: upstream/main)",
    )
    args = parser.parse_args()
    if args.all and args.paths:
        parser.error("--all cannot be used with paths")

    # 1. マニフェスト (version 1 はメモリの上で読み替え、確定の書き込みで version 2 になる)
    if not os.path.exists(MANIFEST_PATH):
        _error("manifest.json not found. Run sync-init.py first.")
    try:
        manifest = migrate_v1(load_manifest_checked(MANIFEST_PATH))
    except (ManifestError, MigrationError) as e:
        _error(str(e))
    files = manifest["files"]

    if args.all:
        targets = list(files)
    else:
        scopes = [repo_relative(p) for p in (args.paths or ["modules"])]
        targets = sorted(rel for rel in files if in_scope(rel, scopes))
    if not targets:
        print("No managed files found.", file=sys.stderr)
        sys.exit(0)

    # 対象版の固定 (以降はこの SHA だけを読む)
    try:
        sha = git_resolve_commit(args.upstream_ref)
    except GitError as e:
        _error(str(e))
    print(f"TARGET    {args.upstream_ref} = {sha}")
    try:
        tree = set(git_ls_tree_checked(sha))
    except GitError as e:
        _error(f"cannot list files at {sha} ({e})")

    # マニフェストとスナップショットの整合性 (6.4.2)
    existing = [rel for rel in targets if files[rel].get("upstream_path", rel) in tree]
    consistency = verify_snapshots(manifest, existing, git_show, write=not args.dry_run)
    for message in consistency.messages:
        print(message)
    if consistency.errors:
        for message in consistency.errors:
            print(f"Error: {message}", file=sys.stderr)
        sys.exit(1)

    progress = None
    if not args.dry_run:
        try:
            progress = load_progress()
        except ProgressError as e:
            _error(str(e))

    # 2. 各ファイルの確定処理
    failures = 0
    files_updated = 0
    totals = {"synced": 0, "removed": 0, "untranslated": 0, "stale": 0}
    marked: dict[str, str] = {}
    for rel_path in targets:
        entry = files[rel_path]
        upstream_path = entry.get("upstream_path", rel_path)
        if upstream_path not in tree:
            print(f"Warning: '{upstream_path}' not found at {sha}; not marked "
                  "(sync-translate.py deletes it)", file=sys.stderr)
            failures += 1
            continue
        ja_text = read_text(rel_path)
        if ja_text is None:
            print(f"ERROR     {rel_path} (JA file not found)")
            failures += 1
            continue
        old_text = consistency.snapshots.get(rel_path)
        if old_text is None:
            # 旧側を空とするのは新規ページだけ (7.3 の 2a)。管理対象なのにスナップショットが
            # ないファイルを空として確定すると、全ブロックを追加として扱い、synced_at を失う
            print(f"ERROR     {rel_path} (snapshot not found)")
            failures += 1
            continue
        new_text = git_show(sha, upstream_path)
        if new_text is None:
            _error(f"cannot read {upstream_path} at {sha}")
        try:
            result = finalize_file(
                manifest, rel_path,
                upstream_path=upstream_path, target_sha=sha,
                old_text=old_text, new_text=new_text,
                ja_text=ja_text, now=_now(),
                dry_run=args.dry_run, skip_unchanged=True,
                checkpoint=lambda name, path: _checkpoint(name, path),
            )
        except FinalizeError as e:
            print(f"ERROR     {e}")
            failures += 1
            continue
        marked[rel_path] = ja_text
        if result.unchanged:
            continue
        _print_result(result)
        files_updated += 1
        totals["synced"] += len(result.synced)
        totals["removed"] += len(result.removed)
        totals["untranslated"] += len(result.untranslated)
        totals["stale"] += len(result.stale)

    if not args.dry_run:
        _confirm_recovery_errors(progress, marked, sha)

    if files_updated:
        print()
        parts = [
            _plural(files_updated, "file updated", "files updated"),
            _plural(totals["synced"], "block synced", "blocks synced"),
        ]
        for key in ("removed", "untranslated", "stale"):
            if totals[key]:
                parts.append(_plural(totals[key], f"block {key}", f"blocks {key}"))
        print(", ".join(parts))
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
