#!/usr/bin/env python3
"""PreToolUse (Bash): Git / GitHub 操作のルール (CLAUDE.md の Git Workflow) を守らせる。

- ``git push upstream ...`` (upstream は英語版 RedHatQuickCourses/ocp-virt-cookbook)
- ``gh pr create`` で ``--repo`` / ``-R`` を指定していないもの
  (CLAUDE.md: gh は upstream を既定に解決することがあるため常に --repo を付ける)
- ``gh pr|issue <書き込み系>`` で ``--repo`` に upstream を指定したもの
- 日本語 (かな・漢字) を含むコミットメッセージ (git commit / merge / tag)、
  PR / Issue のタイトル・本文・コメント (英語で書く。日本語の語句は
  バッククォートで囲めば引用できる)。調べるのはメッセージの部分 (-m や
  --body の値、-F / --body-file のファイル、標準入力に渡したヒアドキュメント)
  だけで、パスやブランチ名、ほかのヒアドキュメントの日本語は対象外

完全な防御ではなく、取り違えを防ぐためのガードレール。
"""

import json
import os
import re
import shlex
import stat
import sys
from dataclasses import dataclass, field

JA_REPO = "RedHatQuickCourses/ocp-virt-cookbook_ja"
UPSTREAM_REPO = "redhatquickcourses/ocp-virt-cookbook"
WRAPPERS = {"command", "env", "sudo", "time", "nohup", "exec"}
GIT_OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
PUSH_OPTS_WITH_ARG = {"-o", "--push-option", "--receive-pack", "--exec"}
# メッセージ (タイトル・本文・コメント) を書く gh のサブコマンドと、その
# オプション ("text": 値がメッセージ、"file": 値がメッセージのファイル)
_GH_TITLE_BODY = {"--title": "text", "-t": "text", "--body": "text", "-b": "text",
                  "--body-file": "file", "-F": "file"}
_GH_BODY = {"--body": "text", "-b": "text", "--body-file": "file", "-F": "file"}
_GH_COMMENT = {"--comment": "text", "-c": "text"}
GH_MESSAGE_OPTS = {
    ("pr", "create"): _GH_TITLE_BODY,
    ("pr", "edit"): _GH_TITLE_BODY,
    ("issue", "create"): _GH_TITLE_BODY,
    ("issue", "edit"): _GH_TITLE_BODY,
    ("pr", "comment"): _GH_BODY,
    ("issue", "comment"): _GH_BODY,
    ("pr", "review"): _GH_BODY,     # -c / --comment はコメントの種類を選ぶフラグ
    ("pr", "close"): _GH_COMMENT,
    ("pr", "reopen"): _GH_COMMENT,
    ("issue", "close"): _GH_COMMENT,
    ("issue", "reopen"): _GH_COMMENT,
    ("pr", "merge"): {"--subject": "text", "-t": "text", "--body": "text", "-b": "text",
                      "--body-file": "file", "-F": "file"},
}
# メッセージを書く git のサブコマンドと、引数を取る短いオプション
# (m: メッセージ、F: メッセージのファイル。ほかは値を読み飛ばすだけ)
GIT_MESSAGE_SHORT_OPTS = {"commit": "mFcCt", "merge": "mFsX", "tag": "mFu"}
# 日本語 (ひらがな、カタカナ、漢字、半角カタカナ)。句読点や全角記号だけのもの
# (英文で 。 や 、 そのものを指すもの) は対象外。バッククォートで囲んだ部分
# (二重バッククォートを含む) も対象外
_RE_JAPANESE = re.compile(
    r"[\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f]"
)
_RE_BACKTICK_SPAN = re.compile(r"``.+?``|`[^`\n]*`")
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


def _heredoc_bodies(command: str) -> list[str]:
    """ヒアドキュメントの本文 (コミットメッセージや PR 本文が入ることがある)。"""
    lines = command.split("\n")
    bodies: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        for _, delim in _RE_HEREDOC.findall(line):
            body: list[str] = []
            while i < len(lines) and lines[i].strip() != delim:
                body.append(lines[i])
                i += 1
            i += 1
            bodies.append("\n".join(body))
    return bodies


@dataclass
class Segment:
    """演算子で区切った 1 つのコマンド。"""
    tokens: list[str]
    # このコマンドの標準入力に渡す本文 (ヒアドキュメント、ヒアストリング)
    stdin: list[str] = field(default_factory=list)
    # このコマンドの標準入力にするファイル (< file)
    stdin_files: list[str] = field(default_factory=list)


def _segments(command: str) -> list[Segment]:
    """コマンド列を、引用符の外にある演算子 (&&, ;, |, 改行, $( など) で区切る。

    引用符の中 (PR 本文やコミットメッセージ) とヒアドキュメントの本文は
    コマンドとして扱わない。ヒアドキュメント (<<EOF)、ヒアストリング (<<<)、
    < file は、そのコマンドの標準入力として結びつける。引用符の中の
    $(cat <<EOF ...) の本文は、その引数の後ろにつなぐ。
    """
    bodies = _heredoc_bodies(command)
    lex = shlex.shlex(_strip_heredocs(command), posix=True, punctuation_chars=_OPERATOR_CHARS)
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:  # 引用符が閉じていない
        tokens = command.split()
    tokens.append(";")
    result: list[Segment] = []
    current = Segment([])
    k = 0       # 次のヒアドキュメントの本文 (コマンド列に現れる順)
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tok == "<<":     # 次のトークンは終端の語
            if k < len(bodies):
                current.stdin.append(bodies[k])
                k += 1
            i += 2
            continue
        if tok in ("<<<", "<"):
            (current.stdin if tok == "<<<" else current.stdin_files).append(nxt)
            i += 2
            continue
        if tok and all(c in _OPERATOR_CHARS for c in tok):
            if current.tokens:
                result.append(current)
            current = Segment([])
            i += 1
            continue
        n = len(_RE_HEREDOC.findall(tok))
        if n:
            tok = "\n".join([tok, *bodies[k:k + n]])
            k += n
        tok = tok.lstrip("`") if not current.tokens else tok
        i += 1
        if not current.tokens and (tok == "$" or not tok):
            continue  # $( の $
        current.tokens.append(tok)
    cleaned = []
    for seg in result:
        while seg.tokens and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", seg.tokens[0])
                              or seg.tokens[0] in WRAPPERS):
            seg.tokens = seg.tokens[1:]
        if seg.tokens:
            cleaned.append(seg)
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


def _gh_command(tokens: list[str]) -> tuple[str | None, str | None, str | None]:
    """``gh`` の ``(グループ, 動作, --repo の値)``。``-R`` の位置は問わない。"""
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
        return None, None, repo
    return positional[0], positional[1], repo


def _check_gh(tokens: list[str]) -> str | None:
    group, action, repo = _gh_command(tokens)
    if group is None or action not in GH_WRITE.get(group, set()):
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


@dataclass
class Messages:
    """コマンドが書くメッセージの出どころ。"""
    texts: list[str] = field(default_factory=list)     # -m や --body の値
    files: list[str] = field(default_factory=list)     # メッセージのファイル (絶対パス)
    stdin: bool = False                                # 標準入力から読む (-F - など)


def _git_messages(tokens: list[str], cwd: str) -> Messages | None:
    """``git commit`` / ``merge`` / ``tag`` が書くメッセージ。ほかは None。"""
    base = cwd
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        if tokens[i] == "-C" and i + 1 < len(tokens):
            base = os.path.join(base, os.path.expanduser(tokens[i + 1]))
        i += 2 if tokens[i] in GIT_OPTS_WITH_ARG else 1
    if i >= len(tokens) or tokens[i] not in GIT_MESSAGE_SHORT_OPTS:
        return None
    short_with_arg = GIT_MESSAGE_SHORT_OPTS[tokens[i]]
    args = tokens[i + 1:]
    msgs = Messages()

    def add(kind: str, value: str) -> None:
        if kind == "m":
            msgs.texts.append(value)
        elif kind == "F":
            if value == "-":
                msgs.stdin = True
            else:
                msgs.files.append(os.path.join(base, os.path.expanduser(value)))

    j = 0
    while j < len(args):
        a = args[j]
        j += 1
        if a == "--":
            break       # 以降はパス
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            kind = {"--message": "m", "--file": "F", "--trailer": "m"}.get(name)
            if kind:
                if not eq and j < len(args):
                    value = args[j]
                    j += 1
                add(kind, value)
            continue
        if not a.startswith("-") or a == "-":
            continue
        # 短いオプションのまとまり (-am、-mメッセージ、-Ffile)
        for pos, ch in enumerate(a[1:], 1):
            if ch in short_with_arg:
                value = a[pos + 1:]
                if not value and j < len(args):
                    value = args[j]
                    j += 1
                add(ch, value)
                break
    return msgs


def _gh_messages(tokens: list[str], cwd: str) -> Messages | None:
    """``gh pr|issue <書き込み系>`` が書くメッセージ。ほかは None。"""
    group, action, _ = _gh_command(tokens)
    opts = GH_MESSAGE_OPTS.get((group, action))
    if opts is None:
        return None
    msgs = Messages()
    i = 1
    while i < len(tokens):
        t = tokens[i]
        i += 1
        if t.startswith("--"):
            name, eq, value = t.partition("=")
        elif t.startswith("-") and len(t) > 2:
            name, eq, value = t[:2], "=", t[2:]     # -tTitle
        else:
            name, eq, value = t, "", ""
        kind = opts.get(name)
        if kind is None:
            continue
        if not eq and i < len(tokens):
            value = tokens[i]
            i += 1
        if kind == "text":
            msgs.texts.append(value)
        elif value == "-":
            msgs.stdin = True
        else:
            msgs.files.append(os.path.join(cwd, os.path.expanduser(value)))
    return msgs


def _read_message_file(path: str) -> str | None:
    """メッセージのファイルの内容。普通のファイルでない (FIFO など)、読めない、
    UTF-8 でないものは None (開かない・調べない。コマンドが受け取る内容を
    フックが変えないため)。"""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return None


def _check_language(seg: Segment, cwd: str) -> str | None:
    name = seg.tokens[0].rsplit("/", 1)[-1]
    msgs = (_git_messages(seg.tokens, cwd) if name == "git"
            else _gh_messages(seg.tokens, cwd) if name == "gh" else None)
    if msgs is None:
        return None
    texts = list(msgs.texts)
    files = list(msgs.files)
    if msgs.stdin:
        texts += seg.stdin
        files += [os.path.join(cwd, os.path.expanduser(f)) for f in seg.stdin_files]
    texts += [t for t in map(_read_message_file, files) if t is not None]
    for text in texts:
        if _RE_JAPANESE.search(_RE_BACKTICK_SPAN.sub("", text)):
            return (
                "コミットメッセージと、PR / Issue のタイトル・本文・コメントは"
                "英語で書いてください (CLAUDE.md の Git Workflow)。"
                "日本語の語句を引用するときはバッククォートで囲んでください。"
            )
    return None


def main() -> None:
    data = json.load(sys.stdin)
    command = (data.get("tool_input") or {}).get("command") or ""
    cwd = data.get("cwd") or os.getcwd()
    for seg in _segments(command):
        tokens = seg.tokens
        name = tokens[0].rsplit("/", 1)[-1]
        if name == "cd":
            # 後のコマンドの相対パス (メッセージのファイル) は移動先から読む
            target = tokens[1] if len(tokens) > 1 else "~"
            cwd = os.path.normpath(os.path.join(cwd, os.path.expanduser(target)))
            continue
        reason = _check_git(tokens) if name == "git" else _check_gh(tokens) if name == "gh" else None
        reason = reason or _check_language(seg, cwd)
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
