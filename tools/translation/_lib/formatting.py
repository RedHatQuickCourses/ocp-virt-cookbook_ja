#!/usr/bin/env python3
"""日本語の書式整形 (全角括弧の半角化 → 和欧間スペース → URL の link:)。

``sync-translate.py`` (今回訳したブロックだけ。``format_text``)、
``check-terms.py --fix``、``.claude/hooks/format-adoc.py`` がこのモジュールを使う
(SYNC-SPEC 7.9)。整形の順序はここでだけ定義する。全角括弧を半角にしてから
括弧前後のスペースを入れる必要がある (逆順だと「消費（消去）」が
「消費(消去)」のままスペースなしで残る)。URL の link: は最後に付ける
(和欧間スペースが入って自動でリンクになるものには付けない)。

各整形の中身は ``convert-fullwidth-parens.py``、``add-jp-lat-spaces.py``、
``add-link-macro.py`` (どれも単体で CLI として実行できる) にある。
"""

from __future__ import annotations

import functools
import glob
import importlib.util
import io
import os
from types import ModuleType

FORMATTER_SCRIPTS = ("convert-fullwidth-parens.py", "add-jp-lat-spaces.py", "add-link-macro.py")

_TOOL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@functools.cache
def _load(script: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        script.removesuffix(".py").replace("-", "_"),
        os.path.join(_TOOL_DIR, script),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def format_text(text: str) -> str:
    """テキストに 3 つの整形を順に当てた結果を返す (SYNC-SPEC 7.9)。

    保護する範囲は、渡したテキストの中だけで判定する (先頭はどのブロックの
    中でもないとみなす)。改行コードは行ごとに保つ。翻訳のブロックは、
    デリミタで始まるブロックをその中で閉じるため、ブロック単位で整形した結果は
    ファイル全体を整形した結果のそのブロックの部分と同じになる。
    """
    # ファイルの読み込み (newline="") と同じ行の分け方にする (str.splitlines は
    # \x0c や \u2028 でも分けるため使わない)
    lines = io.StringIO(text, newline="").readlines()
    for script in FORMATTER_SCRIPTS:
        lines, _ = _load(script).process_lines(lines)
    return "".join(lines)


def format_file(path: str) -> bool:
    """1 ファイルを整形する。変更があれば True。"""
    changed = False
    for script in FORMATTER_SCRIPTS:
        if _load(script).process_file(path):
            changed = True
    return changed


def format_paths(paths: list[str]) -> list[str]:
    """ファイル、またはディレクトリ配下の .adoc を整形し、変更したファイルを返す。"""
    files: list[str] = []
    for p in paths:
        if os.path.isdir(p):
            files.extend(sorted(glob.glob(os.path.join(p, "**", "*.adoc"), recursive=True)))
        elif os.path.isfile(p):
            files.append(p)
    return [f for f in files if format_file(f)]
