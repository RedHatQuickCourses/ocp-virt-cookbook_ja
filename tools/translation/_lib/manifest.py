#!/usr/bin/env python3
"""翻訳同期マニフェスト JSON 読み書きモジュール。

マニフェストファイル (manifest.json) の読み込み・書き出し・エントリ操作を提供する。
マニフェストはブロック単位の翻訳状況を管理する唯一の情報源である。
"""

from __future__ import annotations

import datetime
import json
import os
import tempfile

MANIFEST_PATH = "tools/translation/manifest.json"
MANIFEST_VERSION = 2

# version 2 のブロックの状態 (SYNC-SPEC 6.3)
STATUSES = ("synced", "untranslated", "stale")
REASONS = ("missing", "failed")
# version 1 の状態 (6.4.1 の移行でだけ読む)
_V1_STATUSES = ("synced", "new", "outdated", "removed")


def _utc_now_iso() -> str:
    """現在の UTC タイムスタンプを ISO 8601 形式で返す。

    末尾は ``+00:00`` ではなく ``Z`` とする。
    """
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def load_manifest() -> dict:
    """マニフェストをディスクから読み込む。

    ファイルが存在しない場合は空の初期マニフェストを返す。

    Returns:
        マニフェスト辞書。
    """
    if not os.path.exists(MANIFEST_PATH):
        return {
            "version": MANIFEST_VERSION,
            "upstream_remote": "upstream",
            "upstream_branch": "main",
            "files": {},
        }
    with open(MANIFEST_PATH, encoding="utf-8") as f:
        return json.load(f)


class ManifestError(Exception):
    """マニフェストを読めない (UTF-8 や JSON でない、必須のキーがない、型が違う)。"""


def load_manifest_checked(path: str = MANIFEST_PATH) -> dict:
    """マニフェストを読み込み、形を検査する。

    ファイルがない場合は :class:`FileNotFoundError`。UTF-8 や JSON として
    読めない、``version`` か ``files`` がない、ファイルに ``blocks`` がない、
    ブロックに ``status`` か ``en_hash`` がない、値の型が違う場合は、ファイル名と理由を含む
    :class:`ManifestError` (SYNC-SPEC 7「マニフェストの読み込みの失敗」)。
    version が 1 でも 2 でもない場合、version 2 のブロックの状態や ``reason`` が
    6.3 の値でない場合も :class:`ManifestError`。version 1 の読み替えは
    ``_lib/finalize.py`` の ``migrate_v1`` が行う (6.4.1)。
    """
    with open(path, "rb") as f:
        raw = f.read()
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as e:
        raise ManifestError(f"{path}: not valid UTF-8 ({e})") from None
    except json.JSONDecodeError as e:
        raise ManifestError(f"{path}: not valid JSON ({e})") from None
    if not isinstance(data, dict):
        raise ManifestError(f"{path}: top level is not an object")
    for key in ("version", "files"):
        if key not in data:
            raise ManifestError(f"{path}: missing '{key}'")
    if not isinstance(data["version"], int) or isinstance(data["version"], bool):
        raise ManifestError(f"{path}: 'version' is not an integer")
    if data["version"] not in (1, MANIFEST_VERSION):
        raise ManifestError(f"{path}: unsupported version {data['version']}")
    statuses = STATUSES if data["version"] == MANIFEST_VERSION else _V1_STATUSES
    if not isinstance(data["files"], dict):
        raise ManifestError(f"{path}: 'files' is not an object")
    for rel, entry in data["files"].items():
        if not isinstance(entry, dict):
            raise ManifestError(f"{path}: files['{rel}'] is not an object")
        if "blocks" not in entry:
            raise ManifestError(f"{path}: files['{rel}'] has no blocks")
        blocks = entry["blocks"]
        if not isinstance(blocks, dict):
            raise ManifestError(f"{path}: files['{rel}'].blocks is not an object")
        for bid, info in blocks.items():
            if not isinstance(info, dict):
                raise ManifestError(f"{path}: files['{rel}'].blocks['{bid}'] is not an object")
            for field in ("status", "en_hash"):
                if not isinstance(info.get(field), str):
                    raise ManifestError(
                        f"{path}: files['{rel}'].blocks['{bid}'] has no {field}"
                    )
            if info["status"] not in statuses:
                raise ManifestError(
                    f"{path}: files['{rel}'].blocks['{bid}'] has an unknown status "
                    f"'{info['status']}'"
                )
            if (data["version"] == MANIFEST_VERSION and info["status"] == "untranslated"
                    and info.get("reason") not in REASONS):
                raise ManifestError(
                    f"{path}: files['{rel}'].blocks['{bid}'] has no valid reason"
                )
        if "upstream_path" in entry and not isinstance(entry["upstream_path"], str):
            raise ManifestError(f"{path}: files['{rel}'].upstream_path is not a string")
    return data


def atomic_write_text(path: str, text: str) -> None:
    """テキストを原子的に書く (同じディレクトリの一時ファイルに書いてから置き換える)。

    置き換え (``os.replace``) の前に中断・失敗しても、元のファイルは元の内容の
    まま残る (SYNC-SPEC 6.4)。親ディレクトリがなければ作る。一時ファイルは
    失敗したら消す。ファイルのモードは元のファイル (なければ 0644) に
    合わせる (``mkstemp`` は 0600 で作るため)。
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    try:
        mode = os.stat(path).st_mode & 0o777
    except FileNotFoundError:
        mode = 0o644
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def dump_json(data: dict) -> str:
    """マニフェストとプログレスファイルの JSON の書式 (6.4)。

    キーをソートし、2 スペースでインデントし、日本語は ``\\uXXXX`` にしない。
    末尾に改行を 1 つ付ける。
    """
    return json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def save_manifest(data: dict, path: str | None = None) -> None:
    """マニフェストを原子的に書き出す (6.4)。

    version 1 から読み替えたマニフェストは、読み替えの時点で ``version`` が
    2 になっているため、そのまま version 2 で書かれる (6.4.1)。
    ``path`` を省略すると ``MANIFEST_PATH`` (呼び出しの時点の値) に書く。
    """
    atomic_write_text(path or MANIFEST_PATH, dump_json(data))


def add_file_entry(
    data: dict,
    rel_path: str,
    upstream_path: str,
    upstream_commit: str,
    blocks: list[tuple[str, str, str]],
    missing_ids: set[str] | None = None,
    now: str | None = None,
) -> None:
    """マニフェストにファイルエントリを追加する。

    Args:
        data: マニフェスト辞書。
        rel_path: 日本語ファイルの相対パス (キー)。
        upstream_path: upstream 側の相対パス。
        upstream_commit: upstream の Git コミット SHA。
        blocks: ``(block_id, block_type, en_hash)`` タプルのリスト。
        missing_ids: 日本語ファイルに翻訳が存在しないブロック ID の集合
            (``coverage.find_missing_block_ids`` で求める)。これに含まれる
            ブロックは ``status: "untranslated"`` (``reason: "missing"``)、
            それ以外は ``status: "synced"`` で登録される (SYNC-SPEC 7.1)。
            日本語の有無を確認せずに全ブロックを ``synced`` にすると、訳漏れを
            sync-check で検出できなくなるため、呼び出し側は必ず日本語ファイルを
            確認してから渡すこと。
        now: 登録の時刻 (``initialized_at`` と全ブロックの ``synced_at``)。
            省略時は現在時刻。
    """
    now = now or _utc_now_iso()
    missing = missing_ids or set()
    blocks_dict: dict[str, dict] = {}
    for block_id, block_type, en_hash in blocks:
        if block_id in missing:
            blocks_dict[block_id] = {
                "type": block_type,
                "en_hash": en_hash,
                "status": "untranslated",
                "reason": "missing",
                "synced_at": None,
            }
        else:
            blocks_dict[block_id] = {
                "type": block_type,
                "en_hash": en_hash,
                "status": "synced",
                "synced_at": now,
            }
    data["files"][rel_path] = {
        "upstream_path": upstream_path,
        "upstream_commit": upstream_commit,
        "initialized_at": now,
        "blocks": blocks_dict,
    }


def get_file_entry(data: dict, rel_path: str) -> dict | None:
    """マニフェストからファイルエントリを取得する。

    Args:
        data: マニフェスト辞書。
        rel_path: 日本語ファイルの相対パス。

    Returns:
        ファイルエントリ辞書。未登録の場合は ``None``。
    """
    return data["files"].get(rel_path)


def update_block_status(
    file_entry: dict,
    block_id: str,
    status: str,
    en_hash: str | None = None,
    reason: str | None = None,
) -> None:
    """ブロックのステータスを更新する。

    ``status`` が ``"synced"`` の場合は ``synced_at`` も現在時刻に更新する。
    ``untranslated`` / ``stale`` の場合は ``synced_at`` を変えない (一度 synced に
    なったブロックはその時刻を残す。SYNC-SPEC 6.2)。``reason`` は
    ``untranslated`` のときだけ書き (省略時は ``missing``)、それ以外では消す。
    ``en_hash`` が指定された場合はハッシュも更新する。

    Args:
        file_entry: ファイルエントリ辞書。
        block_id: 更新対象のブロック ID。
        status: 新しいステータス値 (``synced`` / ``untranslated`` / ``stale``)。
        en_hash: 新しい英語原文ハッシュ (省略時は更新しない)。
        reason: ``untranslated`` の理由 (``missing`` / ``failed``)。
    """
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status}")
    block = file_entry["blocks"][block_id]
    block["status"] = status
    if status == "untranslated":
        block["reason"] = reason or "missing"
    else:
        block.pop("reason", None)
    if en_hash is not None:
        block["en_hash"] = en_hash
    if status == "synced":
        block["synced_at"] = _utc_now_iso()


def remove_file_entry(data: dict, rel_path: str) -> None:
    """マニフェストからファイルエントリを削除する。

    Args:
        data: マニフェスト辞書。
        rel_path: 削除するファイルの相対パス。
    """
    data["files"].pop(rel_path, None)


def remove_block_entry(file_entry: dict, block_id: str) -> None:
    """ファイルエントリからブロックを削除する。

    Args:
        file_entry: ファイルエントリ辞書。
        block_id: 削除するブロック ID。
    """
    file_entry["blocks"].pop(block_id, None)
