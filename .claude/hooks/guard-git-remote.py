#!/usr/bin/env python3
"""PreToolUse (Bash): 英語版 upstream リポジトリへの書き込みを拒否する。

- ``git push upstream ...`` (upstream は英語版 RedHatQuickCourses/ocp-virt-cookbook)
- ``gh pr create`` で ``--repo`` / ``-R`` を指定していないもの
  (CLAUDE.md: gh は upstream を既定に解決することがあるため常に --repo を付ける)
- ``gh pr|issue <書き込み系>`` で ``--repo`` に upstream を指定したもの

完全な防御ではなく、取り違えを防ぐためのガードレール。
"""

import json
import re
import shlex
import sys

JA_REPO = "RedHatQuickCourses/ocp-virt-cookbook_ja"
UPSTREAM_REPO = "redhatquickcourses/ocp-virt-cookbook"
WRAPPERS = {"command", "env", "sudo", "time", "nohup", "exec"}
GIT_OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
PUSH_OPTS_WITH_ARG = {"-o", "--push-option", "--receive-pack", "--exec"}
GH_WRITE = {
    "pr": {"create", "merge", "close", "edit", "comment", "review", "ready", "reopen"},
    "issue": {"create", "close", "edit", "comment", "reopen", "delete", "transfer"},
}


_OPERATOR_CHARS = "();<>|&\n"
_RE_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _strip_heredocs(command: str) -> str:
    """ヒアドキュメントの本文を取り除く (本文はコマンドではなくデータのため)。"""
    lines = command.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for _, delim in _RE_HEREDOC.findall(line):
            while i < len(lines) and lines[i].strip() != delim:
                i += 1
            i += 1  # 終端行
    return "\n".join(out)


def _segments(command: str) -> list[list[str]]:
    """コマンド列を、引用符の外にある演算子 (&&, ;, |, 改行, $( など) で区切る。

    引用符の中 (PR 本文やコミットメッセージ) とヒアドキュメントの本文は
    コマンドとして扱わない。
    """
    lex = shlex.shlex(_strip_heredocs(command), posix=True, punctuation_chars=_OPERATOR_CHARS)
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:  # 引用符が閉じていない
        tokens = command.split()
    result: list[list[str]] = []
    current: list[str] = []
    for tok in tokens + [";"]:
        if tok and all(c in _OPERATOR_CHARS for c in tok):
            if current:
                result.append(current)
            current = []
            continue
        tok = tok.lstrip("`") if not current else tok
        if not current and (tok == "$" or not tok):
            continue  # $( の $
        current.append(tok)
    cleaned = []
    for tokens in result:
        while tokens and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]) or tokens[0] in WRAPPERS):
            tokens = tokens[1:]
        if tokens:
            cleaned.append(tokens)
    return cleaned


def _is_upstream_target(value: str) -> bool:
    v = value.lower().rstrip("/")
    v = re.sub(r"\.git$", "", v)
    v = re.sub(r"^(https?://|git@)github\.com[/:]", "", v)
    return v == "upstream" or v == UPSTREAM_REPO


def _check_git(tokens: list[str]) -> str | None:
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        i += 2 if tokens[i] in GIT_OPTS_WITH_ARG else 1
    if i >= len(tokens) or tokens[i] != "push":
        return None
    args = tokens[i + 1:]
    j = 0
    while j < len(args):
        a = args[j]
        if a.startswith("--repo="):
            if _is_upstream_target(a.split("=", 1)[1]):
                break
        elif a.startswith("-"):
            j += 2 if a in PUSH_OPTS_WITH_ARG else 1
            continue
        else:
            if _is_upstream_target(a):
                break
            return None  # 最初の位置引数 (リモート) が upstream 以外
        j += 1
    else:
        return None
    return (
        "upstream は英語版リポジトリ (RedHatQuickCourses/ocp-virt-cookbook) です。"
        "このリポジトリの変更は origin (ocp-virt-cookbook_ja) に push してください。"
    )


def _check_gh(tokens: list[str]) -> str | None:
    repo = None
    positional = []
    i = 1
    while i < len(tokens):
        t = tokens[i]
        if t in ("-R", "--repo") and i + 1 < len(tokens):
            repo = tokens[i + 1]
            i += 2
            continue
        if t.startswith("--repo="):
            repo = t.split("=", 1)[1]
        elif t.startswith("-R") and len(t) > 2:
            repo = t[2:]
        elif not t.startswith("-"):
            positional.append(t)
        i += 1
    if len(positional) < 2:
        return None
    group, action = positional[0], positional[1]
    if action not in GH_WRITE.get(group, set()):
        return None
    if repo is not None and _is_upstream_target(repo):
        return (
            f"gh {group} {action} の対象が英語版 upstream になっています。"
            f"--repo {JA_REPO} を指定してください。"
        )
    if group == "pr" and action == "create" and repo is None:
        return (
            "gh pr create には --repo を付けてください (CLAUDE.md の Git Workflow)。"
            f"例: gh pr create --repo {JA_REPO} ..."
        )
    return None


def main() -> None:
    data = json.load(sys.stdin)
    command = (data.get("tool_input") or {}).get("command") or ""
    for tokens in _segments(command):
        name = tokens[0].rsplit("/", 1)[-1]
        reason = _check_git(tokens) if name == "git" else _check_gh(tokens) if name == "gh" else None
        if reason:
            print(json.dumps({
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }, ensure_ascii=False))
            return


if __name__ == "__main__":
    main()
