#!/usr/bin/env python3
"""PreToolUse (Bash): Git / GitHub 操作のルール (CLAUDE.md の Git Workflow) を守らせる。

- ``git push upstream ...`` (upstream は英語版 RedHatQuickCourses/ocp-virt-cookbook)
- ``gh pr create`` で ``--repo`` / ``-R`` を指定していないもの
  (CLAUDE.md: gh は upstream を既定に解決することがあるため常に --repo を付ける)
- ``gh pr|issue <書き込み系>`` で ``--repo`` に upstream を指定したもの
- 日本語 (かな・漢字) を含むコミットメッセージ (git commit / merge / tag)、
  PR / Issue のタイトル・本文・コメント (英語で書く。日本語の語句は
  バッククォートやコードブロック (``` / ~~~) で囲めば引用できる)。調べるのは
  メッセージの部分 (-m や --body の値、その中の $(cat file) のファイル、
  -F / --body-file のファイル、標準入力に渡したヒアドキュメントや、パイプの前の
  cat / echo / printf の出力) だけで、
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
    r"^[ \t]*(?:(`{3,})[^`\n]*|(~{3,})[^\n]*)\n.*?(?:^[ \t]*(?:\1`*|\2~*)[ \t]*$|\Z)",
    re.M | re.S,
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
# $(cat file) / $(< file) の代わりに語に入れる印。メッセージを調べるときに、
# そのファイルの内容に置き換える
_FILE_MARK = "\x00{}\x00"
_RE_FILE_MARK = re.compile(r"\x00([^\x00]*)\x00")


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


def _skip_parens(s: str, i: int) -> int:
    """``s[i]`` の ``(`` に対応する ``)`` の後ろの位置 (算術式を読み飛ばす)。"""
    depth = 0
    n = len(s)
    while i < n:
        depth += (s[i] == "(") - (s[i] == ")")
        i += 1
        if depth == 0:
            return i
    return n


class _Lexer:
    """Bash のコマンド列を、語・制御演算子・リダイレクトに分ける。

    引用符、バックスラッシュ (行の継続を含む)、コメント、算術式
    (``$((1 << 2))``)、ヒアドキュメント (終端は行全体が一致するものだけ。
    <<- は先頭のタブを除いて比べる) をシェルと同じように扱う。引用符の中の
    ``<<`` はヒアドキュメントではない。終端の行がないヒアドキュメントは、
    残りを本文として渡すが、後ろの行もコマンドとして調べる (読み違いで後の
    コマンドを見逃さないため)。

    ``$(...)`` は語の一部として、出力として分かるもの (``cat`` に渡した
    ヒアドキュメントの本文、``cat file`` のファイルの印) に置き換え、中の
    コマンドは ``nested`` に集めて別に調べる。引用符の外の ``(`` ``)`` と
    バッククォートは、中のコマンドも調べるため区切りとして扱う。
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
        self.nested: list[str] = []     # $(...) の中のコマンド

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
                j = s.find("\n", i)     # コメント
                i = n if j < 0 else j
            elif s.startswith("$((", i) or (s.startswith("((", i) and not self.in_word):
                # 算術式 ($((1 << 2))、(( n++ ))) は 1 つの語として読み飛ばす
                j = _skip_parens(s, i + (c == "$"))
                self.buf.append(s[i:j])
                self.in_word = True
                i = j
            elif s.startswith("$(", i):
                self.in_word = True
                i = self._substitution(i + 2)
            elif c == "`":
                self._end_word()
                self.tokens.append(_Token("op", "`"))
                i += 1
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
        """改行の直後 i から、待っているヒアドキュメントの本文を順に読む。

        終端の行が見つからないときは、残りを本文として渡したうえで i に戻る
        (後ろの行もコマンドとして調べる)。
        """
        s, n = self.s, self.n
        start = i
        pending, self.pending = self.pending, []
        for delim, strip_tabs, sink in pending:
            lines: list[str] = []
            found = False
            while i < n:
                end = s.find("\n", i)
                end = n if end < 0 else end
                line = s[i:end]
                i = end + 1
                if (line.lstrip("\t") if strip_tabs else line) == delim:
                    found = True
                    break
                lines.append(line)
            sink("\n".join(lines))
            if not found:
                return start
        return min(i, n)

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
            elif s.startswith("$((", i):
                j = _skip_parens(s, i + 1)
                self.buf.append(s[i:j])
                i = j
            elif s.startswith("$(", i):
                i = self._substitution(i + 2)
            elif c == "\n":
                self.buf.append(c)
                i += 1
                if self.pending:
                    i = self._read_bodies(i)
            else:
                self.buf.append(c)
                i += 1
        return n

    def _substitution(self, i: int) -> int:
        """$( の後ろ i から、対応する ) の後ろまで。

        中のコマンド (ヒアドキュメントの本文を含む) は ``nested`` に加え、語には
        その出力として分かるものを入れる (``_substitution_output``)。
        """
        s, n = self.s, self.n
        start = i
        end = n
        src: list[str] = []
        bodies: list[str] = []      # 本文は読み飛ばすだけ (中のコマンドとして別に読む)
        depth = 1
        while i < n:
            c = s[i]
            if c == "\\" and i + 1 < n:
                src.append(s[i:i + 2])
                i += 2
            elif c in "'\"":
                j = i + 1
                while j < n and s[j] != c:
                    j += 2 if c == '"' and s[j] == "\\" else 1
                src.append(s[i:j + 1])
                i = j + 1
            elif s.startswith("$((", i) or s.startswith("((", i):
                j = _skip_parens(s, i + (c == "$"))
                src.append(s[i:j])
                i = j
            elif s.startswith("<<<", i):
                src.append("<<<")
                i += 3
            elif s.startswith("<<", i):
                strip = s.startswith("<<-", i)
                delim, j = _read_delimiter(s, i + (3 if strip else 2))
                src.append(s[i:j])
                i = j
                if delim:
                    self.pending.append((delim, strip, bodies.append))
            elif c == "\n":
                src.append(c)
                i += 1
                if self.pending:
                    i = self._read_bodies(i)
            else:
                depth += (c == "(") - (c == ")")
                i += 1
                if depth == 0:
                    end = i - 1
                    break
                src.append(c)
        inner = s[start:end]
        self.nested.append(inner)
        self.buf.append(_substitution_output(inner))
        return i


def _substitution_output(inner: str) -> str:
    """``$(inner)`` の出力として分かるもの。

    ``cat`` に渡したヒアドキュメント・ヒアストリングの本文と、``cat file`` /
    ``< file`` のファイルの印 (引用符で囲んだファイル名を含む)。ほかのコマンド
    の出力は分からないので空 (``wc -l <<EOF`` の本文は出力ではない)。
    """
    lexer = _Lexer(inner)
    toks = lexer.run()
    if lexer.nested or any(t.kind == "op" and t.text != "\n" for t in toks):
        return ""
    words = [t.text for t in toks if t.kind == "word"]
    redirs = [t for t in toks if t.kind == "redir" and t.fd in (None, "0")]
    if words == ["cat"] and len(redirs) == 1 or not words and redirs:
        r = redirs[-1]
        if r.text in ("<<", "<<-"):
            return r.body or ""
        if r.text == "<<<":
            return r.target
        if r.text == "<":
            return _FILE_MARK.format(r.target)
    if len(words) == 2 and words[0] == "cat" and not redirs and "\x00" not in words[1]:
        return _FILE_MARK.format(words[1])
    return ""


@dataclass
class Segment:
    """制御演算子で区切った 1 つのコマンド。"""
    tokens: list[str]
    # 標準入力のリダイレクト (("text", 本文) / ("file", パス))。最後のものが効く
    stdin: list[tuple[str, str]] = field(default_factory=list)
    # 標準出力の書き込み先 ((ファイル, 追記か)。> file、>> file)
    stdout_files: list[tuple[str, bool]] = field(default_factory=list)
    # 標準入力が前のコマンドのパイプ (|) から来る
    piped: bool = False
    # || の後 (前のコマンドが失敗したときだけ実行する)
    after_or: bool = False
    # このコマンドの前にある ( と ) (サブシェルの出入り。$( も ( として数える)
    parens: str = ""


def _add_redirect(seg: Segment, tok: _Token) -> None:
    if tok.text in ("<<", "<<-", "<<<", "<", "<>"):
        if tok.fd not in (None, "0"):
            return              # 標準入力以外 (3<<EOF など)
        if tok.text in ("<", "<>"):
            seg.stdin.append(("file", tok.target))
        else:
            seg.stdin.append(("text", tok.target if tok.text == "<<<" else tok.body or ""))
    elif tok.text in ("&>", "&>>") or (tok.text in (">", ">>", ">|") and tok.fd in (None, "1")):
        seg.stdout_files.append((tok.target, tok.text.endswith(">>")))


def _segments(command: str) -> tuple[list[Segment], list[str]]:
    """コマンド列を、制御演算子 (&&, ;, |, 改行, ( など) で区切る。

    引用符の中 (PR 本文やコミットメッセージ) とヒアドキュメントの本文は
    コマンドとして扱わない。リダイレクトは、そのコマンドに結びつける。

    Returns:
        ``(コマンドの列, $(...) の中のコマンド列)``。
    """
    result: list[Segment] = []
    current = Segment([])
    parens = ""
    lexer = _Lexer(command)
    for tok in lexer.run() + [_Token("op", ";")]:
        if tok.kind == "word":
            current.tokens.append(tok.text)
            continue
        if tok.kind == "redir":
            _add_redirect(current, tok)
            continue
        if tok.text == "\n" and not (current.tokens or current.stdin or current.stdout_files):
            continue        # | や || の後の改行は、前の演算子を引き継ぐ
        while current.tokens and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", current.tokens[0])
                                  or current.tokens[0] in WRAPPERS):
            current.tokens.pop(0)
        if current.tokens:
            current.parens, parens = parens, ""
            result.append(current)
        current = Segment([], piped=tok.text in ("|", "|&"), after_or=tok.text == "||")
        if tok.text in ("(", ")"):
            parens += tok.text
    return result, lexer.nested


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


# 値をとる gh の短いオプション (メッセージ以外。-R はすべてのコマンド)。
# 短いオプションのまとまりの中でこれに当たったら、残りはその値
# (-Htopic/branch の t をタイトルのオプションと読まない)
_GH_VALUE_SHORT = {
    ("pr", "create"): "BHTalmpr",
    ("issue", "create"): "Talmp",
    ("pr", "edit"): "Bm",
    ("issue", "edit"): "m",
    ("pr", "merge"): "A",
    ("issue", "close"): "r",
}
# これより大きいファイルは読まない (メッセージではない。フックを遅くしない)
_MAX_MESSAGE_FILE = 1 << 20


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
    value_short = "R" + _GH_VALUE_SHORT.get((group, action), "")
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
        elif t.startswith("-") and len(t) > 1:
            # 短いオプションのまとまり (-ab '本文'、-tTitle、-F=body.md)。値を
            # とるオプションに当たったら、残り (なければ次の引数) がその値
            for pos, ch in enumerate(t[1:], 1):
                kind = opts.get("-" + ch)
                if kind is None and ch not in value_short:
                    continue        # 値をとらないフラグ (-d など)
                value = t[pos + 1:]
                if value.startswith("="):
                    value = value[1:]
                if not value and i < len(tokens):
                    value = tokens[i]
                    i += 1
                if kind:
                    add(kind, value)
                break
    return msgs


def _read_message_file(path: str, written: dict[str, str | None]) -> str | None:
    """メッセージのファイルの内容。

    同じ呼び出しの中で先に書き込むファイルは、書き込む内容 (``written``。
    分からないものは None)。普通のファイルでない (FIFO など)、大きすぎる、
    読めない、UTF-8 でないものは None (開かない・調べない。コマンドが
    受け取る内容をフックが変えないため)。
    """
    if path in written:
        return written[path]
    if "\x00" in path:
        return None     # $(...) の出力をパスにしたもの (分からない)
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_MESSAGE_FILE:
            return None
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _resolve_file_marks(text: str, cwd: str, written: dict[str, str | None]) -> str:
    """``$(cat file)`` の印を、そのファイルの内容に置き換える (読めなければ空)。"""
    return _RE_FILE_MARK.sub(
        lambda m: _read_message_file(_abspath(cwd, m.group(1)), written) or "", text)


def _no_output() -> str | None:
    return None


def _stdin_text(seg: Segment, cwd: str, written: dict[str, str | None],
                piped_in) -> list[str | None]:
    """コマンドが標準入力から読む内容 (分からないものは None)。リダイレクトが
    あれば最後のもの、なければパイプの前のコマンドの出力 (``piped_in()``)。"""
    if seg.stdin:
        kind, value = seg.stdin[-1]
        return [_resolve_file_marks(value, cwd, written) if kind == "text"
                else _read_message_file(_abspath(cwd, value), written)]
    return [piped_in()] if seg.piped else []


def _printf(args: list[str]) -> str | None:
    """printf の出力。書式が %s と %% だけのもの以外は None。"""
    if not args:
        return ""
    fmt, values = args[0], args[1:]
    pieces = re.split(r"(%%|%s)", fmt)
    if any("%" in p for p in pieces[::2]):
        return None
    n = pieces.count("%s")

    def unescape(text: str) -> str:
        return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "\\": "\\"}.get(
            m.group(1), m.group(0)), text)

    chunks = [values[k:k + n] for k in range(0, len(values), n)] if n and values else [[]]
    out = []
    for chunk in chunks:
        it = iter(chunk)
        for p in pieces:
            out.append("%" if p == "%%" else next(it, "") if p == "%s" else unescape(p))
    return "".join(out)


def _literal_output(seg: Segment, cwd: str, written: dict[str, str | None],
                    piped_in) -> str | None:
    """cat / echo / printf が出力する内容 (引数、ヒアドキュメント、ファイルから
    分かるもの)。ほかのコマンドや、分からないものは None。"""
    name = seg.tokens[0].rsplit("/", 1)[-1]
    args = seg.tokens[1:]
    if name == "cat":
        files = [a for a in args if a == "-" or not a.startswith("-")] or ["-"]
        parts: list[str | None] = []
        for f in files:
            parts += (_stdin_text(seg, cwd, written, piped_in) if f == "-"
                      else [_read_message_file(_abspath(cwd, f), written)])
        return None if None in parts else "\n".join(parts)  # type: ignore[arg-type]
    args = [_resolve_file_marks(a, cwd, written) for a in args] if name != "cat" else args
    if name == "echo":
        while args and re.fullmatch(r"-[neE]+", args[0]):
            args = args[1:]
        return " ".join(args) + "\n"
    if name == "printf":
        return _printf(args)
    return None


def _check_language(seg: Segment, cwd: str, written: dict[str, str | None],
                    piped_in) -> str | None:
    name = seg.tokens[0].rsplit("/", 1)[-1]
    msgs = (_git_messages(seg.tokens, cwd) if name == "git"
            else _gh_messages(seg.tokens, cwd) if name == "gh" else None)
    if msgs is None:
        return None
    texts: list[str | None] = [_resolve_file_marks(t, cwd, written) for t in msgs.texts]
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


def _record_writes(seg: Segment, cwd: str, written: dict[str, str | None], output) -> None:
    """``> file`` / ``>> file`` で書き込む内容を ``written`` に記録する。"""
    out = output()
    for k, (path, append) in enumerate(seg.stdout_files):
        path = _abspath(cwd, path)
        if "\x00" in path:
            continue
        old = (written[path] if path in written
               else _read_message_file(path, written) if os.path.exists(path) else "")
        if k < len(seg.stdout_files) - 1:
            new = old if append else ""     # 開くだけ (> は空にする)
        else:
            new = (None if old is None or out is None else old + out) if append else out
        if seg.after_or:
            # || の後は書き込まれないこともある: 古い内容も候補として調べる
            known = [x for x in (old, new) if x is not None]
            new = "\n".join(known) if known else None
        written[path] = new


def _check_command(command: str, cwd: str, depth: int = 0) -> str | None:
    """コマンド列を調べ、拒否する理由を返す (許可なら None)。

    ``$(...)`` の中のコマンドも、同じ作業ディレクトリで調べる。
    """
    segments, nested = _segments(command)
    if depth < 8:
        for inner in nested:
            reason = _check_command(inner, cwd, depth + 1)
            if reason:
                return reason
    dirs: list[str] = []                    # サブシェルに入る前の作業ディレクトリ
    written: dict[str, str | None] = {}     # この呼び出しで先に書き込むファイルの内容
    prev_output = _no_output                # 前のコマンドの出力を求める関数 (パイプ用)
    for seg in segments:
        for p in seg.parens:
            if p == "(":
                dirs.append(cwd)
            elif dirs:
                cwd = dirs.pop()            # サブシェルの中の cd は外に影響しない
        tokens = seg.tokens
        name = tokens[0].rsplit("/", 1)[-1]
        piped_in = prev_output if seg.piped else _no_output
        prev_output = _no_output
        if name == "cd":
            # 後のコマンドの相対パス (メッセージのファイル) は移動先から読む
            args = tokens[1:]
            while args and args[0].startswith("-") and args[0] != "-":
                opt = args.pop(0)       # -P、-L、--
                if opt == "--":
                    break
            target = args[0] if args else "~"
            if target != "-":
                cwd = _abspath(cwd, target)
            continue
        reason = _check_git(tokens) if name == "git" else _check_gh(tokens) if name == "gh" else None
        reason = reason or _check_language(seg, cwd, written, piped_in)
        if reason:
            return reason
        # 出力は、後のコマンドが必要とするときだけ求める (cat large.log | head
        # で大きなファイルを読まない)

        def output(seg=seg, cwd=cwd, piped_in=piped_in) -> str | None:
            return _literal_output(seg, cwd, written, piped_in)

        if seg.stdout_files:
            _record_writes(seg, cwd, written, output)
        else:
            prev_output = output
    return None


def main() -> None:
    data = json.load(sys.stdin)
    command = (data.get("tool_input") or {}).get("command") or ""
    reason = _check_command(command, data.get("cwd") or os.getcwd())
    if reason:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }, ensure_ascii=False))


if __name__ == "__main__":
    main()
