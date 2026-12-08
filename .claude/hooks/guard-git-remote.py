#!/usr/bin/env python3
"""PreToolUse (Bash): Git / GitHub 操作のルール (CLAUDE.md の Git Workflow) を守らせる。

- ``git push upstream ...`` (upstream は英語版 RedHatQuickCourses/ocp-virt-cookbook)
- ``gh pr create`` で ``--repo`` / ``-R`` を指定していないもの
  (CLAUDE.md: gh は upstream を既定に解決することがあるため常に --repo を付ける)
- ``gh pr|issue <書き込み系>`` で ``--repo`` に upstream を指定したもの
- 日本語 (かな・漢字) を含むコミットメッセージ (git commit / merge / tag)、
  PR / Issue のタイトル・本文・コメント (英語で書く。日本語の語句は
  バッククォートやコードブロック (``` / ~~~) で囲めば引用できる)。調べるのは
  メッセージの部分 (-m や --body の値、-F / --body-file のファイル、標準入力に
  渡したヒアドキュメントや、パイプの前の cat / echo / printf の出力) だけで、
  パスやブランチ名、ほかのヒアドキュメントの日本語は対象外。同じ呼び出しの中で
  先にファイルへ書き込む内容 (cat > body.md <<EOF) は、書き込み後の内容として
  調べる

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
# 日本語 (ひらがな、カタカナ、漢字、半角カタカナ、々 〆 〇)。句読点や記号だけの
# もの (英文で 。 、 ・ そのものを指すもの) は対象外。バッククォートで囲んだ部分
# (二重バッククォート、``` / ~~~ で囲んだ複数行のコードを含む) も対象外
_RE_JAPANESE = re.compile(
    r"[\u3005-\u3007\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fc-\u30ff"
    r"\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f]"
)
_RE_CODE_FENCE = re.compile(
    r"^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*\1[`~]*[ \t]*$|\Z)", re.M | re.S
)
_RE_BACKTICK_SPAN = re.compile(r"``.+?``|`[^`\n]*`")
GH_WRITE = {
    "pr": {"create", "merge", "close", "edit", "comment", "review", "ready", "reopen"},
    "issue": {"create", "close", "edit", "comment", "reopen", "delete", "transfer"},
}


# リダイレクトと制御演算子 (長いものから順に照合する)
_REDIRECTS = ("<<<", "<<-", "&>>", "<<", "<>", "<&", "&>", ">>", ">&", ">|", "<", ">")
_OPERATORS = sorted(
    _REDIRECTS + ("&&", "||", ";;", "|&", ";", "|", "&", "(", ")", "\n"),
    key=len, reverse=True,
)
_WORD_END = " \t\r\n;&|()<>"


@dataclass
class _Token:
    kind: str                   # "word" / "op" / "redir"
    text: str                   # 語、演算子、リダイレクトの記号
    fd: str | None = None       # リダイレクトの前の数字 (2>/dev/null の 2)
    target: str = ""            # リダイレクトの対象 (ヒアドキュメントは終端の語)
    body: str | None = None     # ヒアドキュメントの本文


def _read_delimiter(s: str, i: int) -> tuple[str, int]:
    """ヒアドキュメントの終端の語 (引用符を外したもの) と、その後ろの位置。"""
    n = len(s)
    while i < n and s[i] in " \t":
        i += 1
    out: list[str] = []
    while i < n and s[i] not in _WORD_END:
        c = s[i]
        if c in "'\"":
            j = s.find(c, i + 1)
            j = n if j < 0 else j
            out.append(s[i + 1:j])
            i = j + 1
        elif c == "\\" and i + 1 < n:
            out.append(s[i + 1])
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out), i


class _Lexer:
    """Bash のコマンド列を、語・制御演算子・リダイレクトに分ける。

    引用符、バックスラッシュ (行の継続を含む)、コメント、ヒアドキュメント
    (終端は行全体が一致するものだけ。<<- は先頭のタブを除いて比べる) を
    シェルと同じように扱う。引用符の中の ``<<`` はヒアドキュメントではない。
    二重引用符の中の ``$(...)`` は語の一部として残し、その中のヒアドキュメント
    (``"$(cat <<'EOF' ... EOF)"``) の本文を語の後ろにつなぐ。引用符の外の
    ``$(`` ``(`` ``)`` と バッククォートは、中のコマンドも調べるため区切りとして
    扱う。
    """

    def __init__(self, s: str) -> None:
        self.s = s
        self.n = len(s)
        self.tokens: list[_Token] = []
        self.buf: list[str] = []
        self.in_word = False
        self.target_of: _Token | None = None    # 次の語を対象にとるリダイレクト
        # 本文を待っているヒアドキュメント (終端の語, タブを除くか, 本文の渡し先)
        self.pending: list[tuple[str, bool, object]] = []

    def run(self) -> list[_Token]:
        s, n = self.s, self.n
        i = 0
        while i < n:
            c = s[i]
            if c == "\\":
                if not s.startswith("\\\n", i):     # \ と改行は行の継続
                    self.buf.append(s[i + 1:i + 2])
                    self.in_word = True
                i += 2
            elif c == "'":
                j = s.find("'", i + 1)
                j = n if j < 0 else j
                self.buf.append(s[i + 1:j])
                self.in_word = True
                i = j + 1
            elif c == '"':
                self.in_word = True
                i = self._double_quoted(i + 1)
            elif c in " \t\r":
                self._end_word()
                i += 1
            elif c == "#" and not self.in_word:
                j = s.find("\n", i)    # コメント
                i = n if j < 0 else j
            elif c == "`" or s.startswith("$(", i):
                self._end_word()
                self.tokens.append(_Token("op", "`" if c == "`" else "("))
                i += 1 if c == "`" else 2
            else:
                op = next((o for o in _OPERATORS if s.startswith(o, i)), None)
                if op is None:
                    self.buf.append(c)
                    self.in_word = True
                    i += 1
                else:
                    i = self._operator(op, i)
        self._end_word()
        return self.tokens

    def _end_word(self) -> None:
        if not self.in_word:
            return
        word = "".join(self.buf)
        self.buf.clear()
        self.in_word = False
        if self.target_of is not None:
            self.target_of.target = word
            self.target_of = None
        else:
            self.tokens.append(_Token("word", word))

    def _operator(self, op: str, i: int) -> int:
        fd = None
        if op in _REDIRECTS and self.in_word and "".join(self.buf).isdigit():
            fd = "".join(self.buf)      # 2>/dev/null の 2
            self.buf.clear()
            self.in_word = False
        else:
            self._end_word()
        i += len(op)
        if op not in _REDIRECTS:
            self.target_of = None
            self.tokens.append(_Token("op", op))
            return self._read_bodies(i) if op == "\n" and self.pending else i
        tok = _Token("redir", op, fd)
        self.tokens.append(tok)
        if op in ("<<", "<<-"):
            tok.target, i = _read_delimiter(self.s, i)
            self.pending.append(
                (tok.target, op == "<<-", lambda body: setattr(tok, "body", body)))
        else:
            self.target_of = tok
        return i

    def _read_bodies(self, i: int) -> int:
        """改行の直後 i から、待っているヒアドキュメントの本文を順に読む。"""
        s, n = self.s, self.n
        for delim, strip_tabs, sink in self.pending:
            lines: list[str] = []
            while i < n:
                end = s.find("\n", i)
                end = n if end < 0 else end
                line = s[i:end]
                i = end + 1
                if (line.lstrip("\t") if strip_tabs else line) == delim:
                    break
                lines.append(line)
            sink("\n".join(lines))
        self.pending.clear()
        return min(i, n)

    def _newline_in_word(self, i: int) -> int:
        self.buf.append("\n")
        return self._read_bodies(i + 1) if self.pending else i + 1

    def _double_quoted(self, i: int) -> int:
        """二重引用符の開きの後ろ i から、閉じの後ろまで。"""
        s, n = self.s, self.n
        while i < n:
            c = s[i]
            if c == '"':
                return i + 1
            if c == "\\" and i + 1 < n:
                if s[i + 1] != "\n":
                    self.buf.append(s[i + 1] if s[i + 1] in '"\\$`' else s[i:i + 2])
                i += 2
            elif s.startswith("$(", i):
                i = self._substitution(i + 2)
            elif c == "\n":
                i = self._newline_in_word(i)
            else:
                self.buf.append(c)
                i += 1
        return n

    def _substitution(self, i: int) -> int:
        """二重引用符の中の $( の後ろ i から、対応する ) の後ろまでを語に加える。"""
        s, n = self.s, self.n
        self.buf.append("$(")
        depth = 1
        while i < n:
            c = s[i]
            if c == "\\" and i + 1 < n:
                self.buf.append(s[i:i + 2])
                i += 2
            elif c in "'\"":
                j = i + 1
                while j < n and s[j] != c:
                    j += 2 if c == '"' and s[j] == "\\" else 1
                self.buf.append(s[i:j + 1])
                i = j + 1
            elif s.startswith("<<", i) and not s.startswith("<<<", i):
                strip = s.startswith("<<-", i)
                delim, j = _read_delimiter(s, i + (3 if strip else 2))
                self.buf.append(s[i:j])
                i = j
                if delim:
                    self.pending.append(
                        (delim, strip, lambda body: self.buf.append("\n" + body)))
            elif c == "\n":
                i = self._newline_in_word(i)
            else:
                depth += (c == "(") - (c == ")")
                self.buf.append(c)
                i += 1
                if depth == 0:
                    return i
        return n


@dataclass
class Segment:
    """制御演算子で区切った 1 つのコマンド。"""
    tokens: list[str]
    # 標準入力に渡す本文 (ヒアドキュメント、ヒアストリング)
    stdin: list[str] = field(default_factory=list)
    # 標準入力にするファイル (< file)
    stdin_files: list[str] = field(default_factory=list)
    # 標準出力の書き込み先 ((ファイル, 追記か)。> file、>> file)
    stdout_files: list[tuple[str, bool]] = field(default_factory=list)
    # 標準入力が前のコマンドのパイプ (|) から来る
    piped: bool = False
    # このコマンドの前にある ( と ) (サブシェルの出入り。$( も ( として数える)
    parens: str = ""


def _add_redirect(seg: Segment, tok: _Token) -> None:
    if tok.text in ("<<", "<<-", "<<<", "<", "<>"):
        if tok.fd not in (None, "0"):
            return              # 標準入力以外 (3<<EOF など)
        if tok.text == "<<<":
            seg.stdin.append(tok.target)
        elif tok.text in ("<", "<>"):
            seg.stdin_files.append(tok.target)
        elif tok.body is not None:
            seg.stdin.append(tok.body)
    elif tok.text in ("&>", "&>>") or (tok.text in (">", ">>", ">|") and tok.fd in (None, "1")):
        seg.stdout_files.append((tok.target, tok.text.endswith(">>")))


def _segments(command: str) -> list[Segment]:
    """コマンド列を、制御演算子 (&&, ;, |, 改行, ( など) で区切る。

    引用符の中 (PR 本文やコミットメッセージ) とヒアドキュメントの本文は
    コマンドとして扱わない。リダイレクトは、そのコマンドに結びつける。
    """
    result: list[Segment] = []
    current = Segment([])
    parens = ""
    for tok in _Lexer(command).run() + [_Token("op", ";")]:
        if tok.kind == "word":
            current.tokens.append(tok.text)
            continue
        if tok.kind == "redir":
            _add_redirect(current, tok)
            continue
        while current.tokens and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", current.tokens[0])
                                  or current.tokens[0] in WRAPPERS):
            current.tokens.pop(0)
        if current.tokens:
            current.parens, parens = parens, ""
            result.append(current)
        current = Segment([], piped=tok.text in ("|", "|&"))
        if tok.text in ("(", ")"):
            parens += tok.text
    return result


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
    action = {"new": "create"}.get(positional[1], positional[1])   # gh pr new
    return positional[0], action, repo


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


def _abspath(cwd: str, path: str) -> str:
    return os.path.normpath(os.path.join(cwd, os.path.expanduser(path)))


def _git_messages(tokens: list[str], cwd: str) -> Messages | None:
    """``git commit`` / ``merge`` / ``tag`` が書くメッセージ。ほかは None。"""
    base = cwd
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        if tokens[i] == "-C" and i + 1 < len(tokens):
            base = _abspath(base, tokens[i + 1])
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
                msgs.files.append(_abspath(base, value))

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

    def add(kind: str, value: str) -> None:
        if kind == "text":
            msgs.texts.append(value)
        elif value == "-":
            msgs.stdin = True
        else:
            msgs.files.append(_abspath(cwd, value))

    i = 1
    while i < len(tokens):
        t = tokens[i]
        i += 1
        if t == "--":
            break
        if t.startswith("--"):
            name, eq, value = t.partition("=")
            kind = opts.get(name)
            if kind:
                if not eq and i < len(tokens):
                    value = tokens[i]
                    i += 1
                add(kind, value)
        elif t.startswith("-"):
            # 短いオプションのまとまり (-ab '本文'、-tTitle)。メッセージの
            # オプションに当たったら、残り (なければ次の引数) がその値
            for pos, ch in enumerate(t[1:], 1):
                if ch == "R":
                    break       # -R の値はリポジトリ
                kind = opts.get("-" + ch)
                if kind:
                    value = t[pos + 1:]
                    if not value and i < len(tokens):
                        value = tokens[i]
                        i += 1
                    add(kind, value)
                    break
    return msgs


def _read_message_file(path: str, written: dict[str, str | None]) -> str | None:
    """メッセージのファイルの内容。

    同じ呼び出しの中で先に書き込むファイルは、書き込む内容 (``written``。
    分からないものは None)。普通のファイルでない (FIFO など)、読めない、
    UTF-8 でないものは None (開かない・調べない。コマンドが受け取る内容を
    フックが変えないため)。
    """
    if path in written:
        return written[path]
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return None


def _stdin_text(seg: Segment, cwd: str, written: dict[str, str | None],
                piped_in: str | None) -> list[str | None]:
    """コマンドが標準入力から読む内容 (分からないものは None)。"""
    if seg.stdin or seg.stdin_files:
        return seg.stdin + [_read_message_file(_abspath(cwd, f), written)
                            for f in seg.stdin_files]
    return [piped_in] if seg.piped else []


def _literal_output(seg: Segment, cwd: str, written: dict[str, str | None],
                    piped_in: str | None) -> str | None:
    """cat / echo / printf が出力する内容 (引数とヒアドキュメントから分かる
    もの)。ほかのコマンドや、分からないものは None。"""
    name = seg.tokens[0].rsplit("/", 1)[-1]
    args = seg.tokens[1:]
    if name == "cat":
        files = [a for a in args if a == "-" or not a.startswith("-")] or ["-"]
        parts: list[str | None] = []
        for f in files:
            parts += (_stdin_text(seg, cwd, written, piped_in) if f == "-"
                      else [_read_message_file(_abspath(cwd, f), written)])
        return None if None in parts else "".join(p + "\n" for p in parts)
    if name == "echo":
        while args and re.fullmatch(r"-[neE]+", args[0]):
            args = args[1:]
        return " ".join(args) + "\n"
    if name == "printf":
        return " ".join(args)
    return None


def _check_language(seg: Segment, cwd: str, written: dict[str, str | None],
                    piped_in: str | None) -> str | None:
    name = seg.tokens[0].rsplit("/", 1)[-1]
    msgs = (_git_messages(seg.tokens, cwd) if name == "git"
            else _gh_messages(seg.tokens, cwd) if name == "gh" else None)
    if msgs is None:
        return None
    texts: list[str | None] = list(msgs.texts)
    texts += [_read_message_file(f, written) for f in msgs.files]
    if msgs.stdin:
        texts += _stdin_text(seg, cwd, written, piped_in)
    for text in texts:
        if text is None:
            continue
        if _RE_JAPANESE.search(_RE_BACKTICK_SPAN.sub("", _RE_CODE_FENCE.sub("", text))):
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
    dirs: list[str] = []                    # サブシェルに入る前の作業ディレクトリ
    written: dict[str, str | None] = {}     # この呼び出しで先に書き込むファイルの内容
    prev_output: str | None = None          # 前のコマンドの出力 (パイプ用)
    for seg in _segments(command):
        for p in seg.parens:
            if p == "(":
                dirs.append(cwd)
            elif dirs:
                cwd = dirs.pop()            # サブシェルの中の cd は外に影響しない
        tokens = seg.tokens
        name = tokens[0].rsplit("/", 1)[-1]
        piped_in = prev_output if seg.piped else None
        prev_output = None
        if name == "cd":
            # 後のコマンドの相対パス (メッセージのファイル) は移動先から読む
            target = tokens[1] if len(tokens) > 1 else "~"
            if target != "-":
                cwd = _abspath(cwd, target)
            continue
        reason = _check_git(tokens) if name == "git" else _check_gh(tokens) if name == "gh" else None
        reason = reason or _check_language(seg, cwd, written, piped_in)
        if reason:
            print(json.dumps({
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }, ensure_ascii=False))
            return
        # 後のコマンドのため、書き込むファイルの内容とパイプの出力を覚える
        output = _literal_output(seg, cwd, written, piped_in)
        for path, append in seg.stdout_files:
            path = _abspath(cwd, path)
            if append and output is not None:
                old = (written[path] if path in written
                       else _read_message_file(path, written) if os.path.exists(path)
                       else "")
                written[path] = None if old is None else old + output
            else:
                written[path] = output
        if not seg.stdout_files:
            prev_output = output


if __name__ == "__main__":
    main()
