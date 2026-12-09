#!/usr/bin/env python3
"""翻訳同期ツール共通ユーティリティモジュール。

ファイル収集やその他の共有ヘルパー関数を提供する。
"""

from __future__ import annotations

import glob
import os
import re
import sys


def _collect_files(paths: list[str]) -> list[str]:
    """指定されたパスから .adoc ファイルを収集する。

    各パスについて:
    - ディレクトリの場合: ``**/*.adoc`` を再帰的に検索しソートして追加
    - ファイルの場合: そのまま追加
    - それ以外: 標準エラー出力に警告を表示

    Returns:
        収集されたファイルパスのリスト。
    """
    files: list[str] = []
    seen: set[str] = set()

    def _add(path: str) -> None:
        # 同じファイルが複数の引数から集まった場合は、最初の 1 回だけにする
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            files.append(path)

    for p in paths:
        if os.path.isdir(p):
            for f in sorted(glob.glob(os.path.join(p, "**", "*.adoc"), recursive=True)):
                _add(f)
        elif os.path.isfile(p):
            _add(p)
        else:
            print(f"Warning: '{p}' is not a valid file or directory", file=sys.stderr)
    return files


def repo_relative(path: str, root: str | None = None) -> str:
    """パスをリポジトリのルート (既定は作業ディレクトリ) からの相対パスにする。

    絶対パス、``./`` で始まるパス、末尾の ``/`` を含むパスを、``/`` 区切りの
    相対パスに直す (SYNC-SPEC 7「パスの正規化と範囲の判定」)。
    """
    root = os.path.abspath(root or os.getcwd())
    full = os.path.normpath(path if os.path.isabs(path) else os.path.join(root, path))
    rel = os.path.relpath(full, root)
    if rel.startswith(".."):
        # シンボリックリンクを含む絶対パス (macOS の /var と /private/var など)
        rel = os.path.relpath(os.path.realpath(full), os.path.realpath(root))
    return rel.replace(os.sep, "/")


def in_scope(path: str, scopes: list[str]) -> bool:
    """``path`` (リポジトリからの相対パス) が範囲のどれかに入るか。

    パスの成分の境界で比べる。``modules/foo`` は ``modules/foo`` 自身と
    その配下に一致し、``modules/foobar`` には一致しない。範囲も
    :func:`repo_relative` で直したものを渡す。``.`` は全体に一致する。
    """
    for scope in scopes:
        scope = scope.rstrip("/")
        if scope in ("", "."):
            return True
        if path == scope or path.startswith(scope + "/"):
            return True
    return False


_RE_SYNC_TARGET = re.compile(r"^modules/[^/]+/(?:pages/.+\.adoc|nav\.adoc)$")


def is_sync_target(path: str) -> bool:
    """upstream のファイルが同期の対象 (ページか nav.adoc) か。

    ``modules/<module>/pages/`` 配下の ``.adoc`` と、モジュール直下の
    ``nav.adoc`` だけを対象にする。``attachments/`` や ``images/`` にある
    ``.adoc`` はアセットとして扱う (SYNC-SPEC 7「同期の対象になる upstream の
    ファイル」)。
    """
    return bool(_RE_SYNC_TARGET.match(path))
