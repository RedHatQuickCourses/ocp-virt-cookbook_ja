#!/usr/bin/env python3
"""翻訳同期マニフェストの初期化スクリプト。

日本語ファイルを翻訳同期管理の対象として登録する。upstream の英語原文を
取得し、スナップショットとして保存し、ブロックハッシュを計算して
マニフェストに登録する。

日本語ファイルの内容を英語と照合し、日本語に対応するブロックがある
英語ブロックだけを ``synced``、欠落しているブロックを ``untranslated``
(``reason: missing``) として登録する (SYNC-SPEC 7.1)。

使い方:
  # 特定ファイルの初期化
  python3 tools/translation/sync-init.py modules/networking/pages/linux-bridges.adoc

  # ディレクトリ内の全 .adoc を初期化
  python3 tools/translation/sync-init.py modules/networking/

  # 全モジュールを初期化 (デフォルト)
  python3 tools/translation/sync-init.py

  # プレビュー
  python3 tools/translation/sync-init.py --dry-run

  # 既存エントリも再初期化
  python3 tools/translation/sync-init.py --force
"""

from __future__ import annotations

import argparse
import os
import sys

from _lib.block_parser import compute_block_hash, generate_block_ids, parse_blocks
from _lib.common import _collect_files, repo_relative
from _lib.coverage import find_missing_block_ids
from _lib.finalize import MigrationError, migrate_v1, snapshot_path
from _lib.git_utils import GitError, git_remote_exists, git_resolve_commit, git_show
from _lib.manifest import (
    MANIFEST_PATH,
    ManifestError,
    _utc_now_iso,
    add_file_entry,
    atomic_write_text,
    get_file_entry,
    load_manifest,
    load_manifest_checked,
    save_manifest,
)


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
        help="日本語ファイルまたはディレクトリ (デフォルト: modules)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="変更せずに結果を表示",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="既にマニフェストに存在するファイルも再初期化",
    )
    parser.add_argument(
        "--upstream-ref",
        default="upstream/main",
        help="upstream の git ref (デフォルト: upstream/main)",
    )
    args = parser.parse_args()

    # 1. remote の確認と、ref の解決 (完全なコミット SHA)
    remote_name = args.upstream_ref.split("/")[0] if "/" in args.upstream_ref else "upstream"
    try:
        has_remote = git_remote_exists(remote_name)
    except GitError as e:
        _error(str(e))
    if not has_remote:
        _error(
            f"remote '{remote_name}' not found. "
            "Run: git remote add upstream "
            "https://github.com/RedHatQuickCourses/ocp-virt-cookbook.git"
        )
    try:
        upstream_commit = git_resolve_commit(args.upstream_ref)
    except GitError as e:
        _error(str(e))

    # 2. 対象ファイルの収集
    files = _collect_files(args.paths)
    if not files:
        print("No .adoc files found.", file=sys.stderr)
        sys.exit(0)

    # マニフェスト (version 1 はメモリの上で読み替え、書き出すときに version 2 になる)
    if os.path.exists(MANIFEST_PATH):
        try:
            manifest = migrate_v1(load_manifest_checked(MANIFEST_PATH))
        except (ManifestError, MigrationError) as e:
            _error(str(e))
    else:
        manifest = load_manifest()

    files_initialized = 0
    total_blocks = 0
    total_missing = 0

    for filepath in files:
        # パスはリポジトリからの相対パスに直してから判定する (絶対パスや ./ も受け付ける)
        rel_path = repo_relative(filepath)

        # a. modules/ 配下か
        if not rel_path.startswith("modules/"):
            print(f"Warning: '{rel_path}' is not under modules/, skipping", file=sys.stderr)
            continue

        # b. 既にマニフェストにあるか
        if get_file_entry(manifest, rel_path) is not None and not args.force:
            print(f"{rel_path}: already in manifest (use --force to re-initialize)",
                  file=sys.stderr)
            continue

        # c-e. upstream の英語 (同じ相対パス)
        upstream_path = rel_path
        en_content = git_show(upstream_commit, upstream_path)
        if en_content is None:
            print(f"Warning: '{upstream_path}' not found in {args.upstream_ref}, skipping",
                  file=sys.stderr)
            continue

        # g. ブロック解析とハッシュ
        blocks = parse_blocks(en_content)
        generate_block_ids(blocks)
        block_data = [(b.block_id, b.block_type, compute_block_hash(b.lines)) for b in blocks]
        num_blocks = len(block_data)

        # h. 日本語に訳がないブロック (日本語ファイルがなければ全ブロック)
        ja_content = None
        if os.path.exists(rel_path):
            with open(rel_path, encoding="utf-8") as f:
                ja_content = f.read()
        missing_ids = find_missing_block_ids(en_content, ja_content)

        if not args.dry_run:
            # f. スナップショット、h-i. マニフェストのエントリ。ファイルごとに書き、
            # 途中で中断しても、マニフェストとスナップショットが食い違わないようにする。
            # 登録済みのファイル (--force) は、確定処理 (7.3) と同じくマニフェストを
            # 先に書く (間で中断したら、整合性の復旧 6.4.2 がスナップショットを書く)。
            # 新しいファイルはスナップショットを先に書く (エントリのないスナップショット
            # は、次の初期化で上書きされるだけ)。version 1 のマニフェストは、最初の
            # 書き込みで version 2 として保存する
            registered = get_file_entry(manifest, rel_path) is not None
            if not registered:
                atomic_write_text(snapshot_path(rel_path), en_content)
            add_file_entry(
                manifest, rel_path, upstream_path, upstream_commit,
                block_data, missing_ids=missing_ids, now=_utc_now_iso(),
            )
            manifest["version"] = 2
            save_manifest(manifest)
            if registered:
                atomic_write_text(snapshot_path(rel_path), en_content)

        if missing_ids:
            print(f"{rel_path}: initialized ({num_blocks} blocks, "
                  f"{len(missing_ids)} untranslated)")
            total_missing += len(missing_ids)
        else:
            print(f"{rel_path}: initialized ({num_blocks} blocks)")
        files_initialized += 1
        total_blocks += num_blocks

    # 4. マニフェストは、初期化したファイルごとに書き出し済み (上の f-i)

    if files_initialized > 0:
        print()
        print(f"{files_initialized} file{'s' if files_initialized != 1 else ''} initialized, "
              f"{total_blocks} blocks tracked")
        if total_missing:
            print(
                f"{total_missing} block{'s' if total_missing != 1 else ''} not found in JA "
                "files were registered as untranslated (run sync-translate.py to translate them)"
            )


if __name__ == "__main__":
    main()
