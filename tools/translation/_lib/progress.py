"""``sync-translate.py`` のプログレスファイル (SYNC-SPEC 9.16)。

``tools/translation/.translate-progress.json`` は Git の管理外で、翻訳の途中経過
(対象 SHA、範囲、ファイルごとの段階、キャッシュ) を記録する。手動の
``sync-mark.py`` も、復旧エラーのファイルに ``mark_confirmed`` を記録するために
読み書きする (7.3 の処理フロー 2h)。書き込みはマニフェストと同じく原子的に行う。
"""

from __future__ import annotations

import hashlib
import json
import os

from . import manifest as _manifest

PROGRESS_PATH = os.path.join("tools", "translation", ".translate-progress.json")


class ProgressError(Exception):
    """プログレスファイルを読めない。"""


def text_hash(text: str) -> str:
    """ファイルの内容のハッシュ (プログレスファイルの ``ja_hash`` などに使う)。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_progress(path: str | None = None) -> dict | None:
    """プログレスファイルを読む。なければ ``None``。

    JSON として読めない、またはトップレベルがオブジェクトでなければ
    :class:`ProgressError`。
    """
    path = path or PROGRESS_PATH
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ProgressError(f"{path}: cannot read ({e})") from None
    if not isinstance(data, dict):
        raise ProgressError(f"{path}: top level is not an object")
    return data


def save_progress(data: dict, path: str | None = None) -> None:
    """プログレスファイルを原子的に書く。"""
    _manifest.atomic_write_text(path or PROGRESS_PATH, _manifest.dump_json(data))


def delete_progress(path: str | None = None) -> None:
    """プログレスファイルを消す (なければ何もしない)。"""
    path = path or PROGRESS_PATH
    if os.path.exists(path):
        os.remove(path)
