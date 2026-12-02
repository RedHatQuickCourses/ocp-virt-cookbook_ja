#!/usr/bin/env python3
"""PreToolUse (Edit|Write|NotebookEdit): main ブランチ上でのリポジトリ内ファイル編集を拒否する。

CLAUDE.md の Git Workflow: すべての変更は作業ブランチで行う (main への push は
サイト公開と PDF コミットを伴うため)。リポジトリ外のファイルと、git 管理外
(.gitignore 対象) のファイルは対象外。
"""

import json
import os
import subprocess
import sys


def main() -> None:
    data = json.load(sys.stdin)
    tool_input = data.get("tool_input") or {}
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    project = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd")
    if not path or not project:
        return

    project = os.path.realpath(project)
    target = os.path.realpath(os.path.join(project, path))
    if os.path.commonpath([project, target]) != project:
        return  # リポジトリ外

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", project, *args], capture_output=True, text=True
        )

    branch = git("branch", "--show-current").stdout.strip()
    if branch != "main":
        return
    if git("check-ignore", "-q", target).returncode == 0:
        return  # git 管理外 (例: .claude/settings.local.json)

    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "現在のブランチは main です。CLAUDE.md の Git Workflow に従い、"
                "編集の前に作業ブランチを作成してください "
                "(例: git switch -c fix/<topic>)。"
            ),
        }
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
