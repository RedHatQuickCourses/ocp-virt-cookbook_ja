#!/usr/bin/env python3
"""PostToolUse (Edit|Write): 編集した modules/**/*.adoc に日本語整形を適用する。

sync-translate.py の step 10 と同じ関数 (tools/translation/_lib/formatting.py)
を、編集したファイルだけに適用する。整形でファイルが変わったことは
Claude Code 自身が検知して通知するため、このフックからは何も出力しない。
"""

import json
import os
import sys


def main() -> None:
    data = json.load(sys.stdin)
    path = (data.get("tool_input") or {}).get("file_path")
    project = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd")
    if not path or not project:
        return

    project = os.path.realpath(project)
    target = os.path.realpath(os.path.join(project, path))
    rel = os.path.relpath(target, project)
    if not (rel.startswith("modules" + os.sep) and rel.endswith(".adoc")):
        return
    if not os.path.isfile(target):
        return

    sys.path.insert(0, os.path.join(project, "tools", "translation"))
    from _lib.formatting import format_file

    format_file(target)


if __name__ == "__main__":
    main()
