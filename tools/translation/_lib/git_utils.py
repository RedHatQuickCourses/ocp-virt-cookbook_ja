#!/usr/bin/env python3
"""Git 操作ラッパーモジュール。

翻訳同期ツールが使用する Git コマンドのラッパー関数を提供する。
すべての関数は subprocess を使用して Git コマンドを実行し、
リポジトリルートから操作を行う。
"""

from __future__ import annotations

import os
import subprocess


class GitError(RuntimeError):
    """Git コマンドの失敗。メッセージに Git の標準エラーを含む。"""


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def _fail(cmd: list[str], result: subprocess.CompletedProcess) -> GitError:
    detail = (result.stderr or result.stdout or "").strip() or f"exit code {result.returncode}"
    return GitError(f"{' '.join(cmd)} failed: {detail}")


def git_show(ref: str, path: str) -> str | None:
    """指定された Git ref のファイル内容をテキストとして取得する。

    ``git show <ref>:<path>`` を実行し、ファイル内容を文字列で返す。

    Args:
        ref: Git の参照 (ブランチ名、コミット SHA 等)。
        path: リポジトリルートからの相対パス。

    Returns:
        ファイル内容の文字列。ファイルが存在しない場合は None。
    """
    try:
        result = subprocess.run(
            ["git", "show", f"{ref}:{path}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return result.stdout
    except subprocess.CalledProcessError:
        return None


def git_show_binary(ref: str, path: str) -> bytes | None:
    """指定された Git ref のファイル内容をバイナリとして取得する。

    ``git show <ref>:<path>`` を実行し、ファイル内容を生バイトで返す。
    画像などのバイナリファイルに使用する。

    Args:
        ref: Git の参照 (ブランチ名、コミット SHA 等)。
        path: リポジトリルートからの相対パス。

    Returns:
        ファイル内容のバイト列。ファイルが存在しない場合は None。
    """
    try:
        result = subprocess.run(
            ["git", "show", f"{ref}:{path}"],
            capture_output=True,
            check=True,
        )
        return result.stdout
    except subprocess.CalledProcessError:
        return None


def git_fetch(remote: str = "upstream") -> None:
    """指定されたリモートから最新の情報をフェッチする (``git fetch <remote>``)。

    Raises:
        GitError: フェッチに失敗した場合 (Git の標準エラーを含む)。
    """
    cmd = ["git", "fetch", remote]
    result = _run(cmd)
    if result.returncode != 0:
        raise GitError(f"git fetch {remote} failed: {result.stderr.strip()}")


def git_rev_parse(ref: str) -> str:
    """指定された参照のフルコミット SHA を取得する。

    ``git rev-parse <ref>`` を実行し、完全な SHA を返す。

    Args:
        ref: Git の参照 (ブランチ名、タグ名、短縮 SHA 等)。

    Returns:
        フルコミット SHA 文字列。

    Raises:
        RuntimeError: 参照の解決に失敗した場合。
    """
    result = subprocess.run(
        ["git", "rev-parse", ref],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git rev-parse {ref} failed: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def git_ls_tree(ref: str, path: str = "modules/") -> list[str]:
    """指定された ref のファイル一覧を取得する。

    ``git ls-tree -r -z --name-only <ref> <path>`` を実行し、
    ファイルパスのリストを返す。

    ``-z`` (NUL 区切り) を使う。改行区切りの出力では、core.quotePath が
    既定の true のとき日本語などの非 ASCII 文字を含むパスが
    ``"modules/x/\\346\\247\\213.png"`` のように引用・エスケープされ、
    実際のパスと一致しなくなるため。

    Args:
        ref: Git の参照。
        path: 一覧を取得するディレクトリパス。デフォルトは ``"modules/"``。

    Returns:
        ファイルパスの文字列リスト。該当ファイルがない場合は空リスト。
    """
    result = subprocess.run(
        ["git", "ls-tree", "-r", "-z", "--name-only", ref, path],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode != 0:
        return []
    return [p for p in result.stdout.split("\0") if p]


def git_ls_tree_checked(ref: str, path: str | None = None) -> list[str]:
    """``ref`` のツリーのファイルの一覧 (``path`` を省くとツリー全体)。

    失敗したら :class:`GitError`。空の一覧として扱うと、全ページが削除された
    と誤判定するため、読めない場合はエラーにする (SYNC-SPEC 7.2 の処理
    フロー 3)。管理対象の ``upstream_path`` は ``modules/`` の外のこともある
    ため、存在の判定にはツリー全体を使う。
    """
    cmd = ["git", "ls-tree", "-r", "-z", "--name-only", ref]
    if path is not None:
        cmd.append(path)
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode != 0:
        where = f" {path}" if path is not None else ""
        raise GitError(
            f"git ls-tree {ref}{where} failed: {result.stderr.strip()}"
        )
    return [p for p in result.stdout.split("\0") if p]


def git_resolve_commit(ref: str) -> str:
    """参照を完全なコミット SHA に解決する (``git rev-parse --verify <ref>^{commit}``)。

    Raises:
        GitError: 解決できない場合 (Git の標準エラーを含む)。
    """
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        detail = result.stderr.strip() or "not a commit"
        raise GitError(f"cannot resolve {ref}: {detail}")
    return result.stdout.strip()


def git_remote_exists(remote: str) -> bool:
    """指定された名前の Git リモートが存在するか (``git remote``)。

    Raises:
        GitError: ``git remote`` が失敗した場合 (「リモートがない」と区別する)。
    """
    cmd = ["git", "remote"]
    result = _run(cmd)
    if result.returncode != 0:
        raise _fail(cmd, result)
    return remote in result.stdout.split()


def git_status_clean(ignore: tuple[str, ...] = ()) -> bool:
    """作業ディレクトリがクリーン (未コミットの変更なし) か (``git status --porcelain``)。

    Args:
        ignore: 変更があっても無視するパス (リポジトリのルートからの相対パス)。

    Raises:
        GitError: ``git status`` が失敗した場合 (「変更がある」と区別する)。
    """
    cmd = ["git", "status", "--porcelain"]
    result = _run(cmd)
    if result.returncode != 0:
        raise _fail(cmd, result)
    ignored = {p.replace(os.sep, "/") for p in ignore}
    return all(line[3:] in ignored for line in result.stdout.splitlines() if line.strip())


def git_switch_create_branch(branch: str, start_point: str = "main") -> None:
    """新しいブランチを作成して切り替える (``git switch -c <branch> <start_point>``)。

    Raises:
        GitError: ブランチの作成・切り替えに失敗した場合。
    """
    cmd = ["git", "switch", "-c", branch, start_point]
    result = _run(cmd)
    if result.returncode != 0:
        raise _fail(cmd, result)


def git_switch(branch: str) -> None:
    """既存のブランチに切り替える (``git switch <branch>``)。

    Raises:
        GitError: 切り替えに失敗した場合。
    """
    cmd = ["git", "switch", branch]
    result = _run(cmd)
    if result.returncode != 0:
        raise _fail(cmd, result)


def git_branch_exists(branch: str) -> bool:
    """指定された名前のローカルブランチが存在するか。

    ``git rev-parse --verify --quiet refs/heads/<branch>`` は、ブランチがなければ
    終了コード 1 を返す。それ以外の失敗 (リポジトリでないなど) は区別する。

    Raises:
        GitError: Git コマンドが失敗した場合。
    """
    cmd = ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"]
    result = _run(cmd)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise _fail(cmd, result)


def git_current_branch() -> str:
    """現在のブランチ名 (``git rev-parse --abbrev-ref HEAD``)。

    Raises:
        GitError: Git コマンドが失敗した場合。
    """
    cmd = ["git", "rev-parse", "--abbrev-ref", "HEAD"]
    result = _run(cmd)
    if result.returncode != 0 or not result.stdout.strip():
        raise _fail(cmd, result)
    return result.stdout.strip()


def changed_adoc_files(base: str) -> list[str]:
    """``base`` から変えた ``modules/`` 配下の .adoc (未追跡の新規ページを含む)。

    パスは NUL 区切りで読む (改行区切りだと、日本語を含むパスが引用符で
    囲まれてエスケープされ、実際のパスと一致しない)。削除したページは
    含まない。Git の実行に失敗したら :class:`GitError` (Git の標準エラーを含む)。
    """
    out: set[str] = set()
    for cmd in (
        ["git", "diff", "--name-only", "-z", base, "--", "modules"],
        ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", "modules"],
    ):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        except OSError as e:
            raise GitError(f"{' '.join(cmd)} could not be run: {e}") from None
        if r.returncode != 0:
            raise _fail(cmd, r)
        out.update(p for p in r.stdout.split("\0") if p.endswith(".adoc"))
    return sorted(p for p in out if os.path.isfile(p))
