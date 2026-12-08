#!/usr/bin/env python3
"""Claude Code のプロジェクトフック (.claude/hooks/) のテスト。

フックには Claude Code と同じ形式の JSON を標準入力で渡し、出力を確かめる。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.dirname(os.path.dirname(_TOOL_ROOT))
_HOOKS = os.path.join(_REPO_ROOT, ".claude", "hooks")


def _run_hook(name: str, payload: dict, project: str) -> str | None:
    """フックを実行し、拒否された場合はその理由を返す (許可なら None)。"""
    r = subprocess.run(
        [sys.executable, os.path.join(_HOOKS, name)],
        input=json.dumps(payload), capture_output=True, text=True,
        env={**os.environ, "CLAUDE_PROJECT_DIR": project}, timeout=30,
    )
    if r.returncode != 0:
        raise AssertionError(f"{name} failed: {r.stderr}")
    if not r.stdout.strip():
        return None
    out = json.loads(r.stdout)["hookSpecificOutput"]
    return out["permissionDecisionReason"] if out["permissionDecision"] == "deny" else None


def _git(cwd: str, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class TestGuardGitRemote(unittest.TestCase):
    DENY = [
        "git push upstream main",
        "git push -u upstream fix/x",
        "git -C /tmp/repo push --force upstream HEAD",
        "cd foo && git push upstream",
        "git push https://github.com/RedHatQuickCourses/ocp-virt-cookbook.git x",
        "gh pr create --title t --body b",
        "gh pr create --repo RedHatQuickCourses/ocp-virt-cookbook --title t",
        "gh pr merge 3 -R RedHatQuickCourses/ocp-virt-cookbook",
        "GH_PAGER= gh pr create -t x -b y",
        "cd foo\ngit push upstream main",
        "echo $(git push upstream main)",
        "true; git push upstream x",
        "cat <<'EOF' > /tmp/x\nbody\nEOF\ngit push upstream main",
        # 行の継続、gh pr new (create の別名)、リダイレクトの後
        "git push \\\n  upstream main",
        "gh pr new --title t --body b",
        "git status 2>/dev/null && git push upstream main",
        # ヒアストリングと算術式のシフトを、ヒアドキュメントと読まない
        # (読むと後ろのコマンドが本文として消える)
        'value="$(cat <<<hello)"\ngit push upstream main',
        "n=$((1 << 2))\ngit push upstream main",
        'echo "$((1<<2))"\ngit push upstream main',
        "(( n <<= 1 ))\ngit push upstream main",
        # 終端のないヒアドキュメントの後ろの行もコマンドとして調べる
        "cat <<EOF\nno terminator\ngit push upstream main",
        # $(...) の中のコマンド
        'x="$(git push upstream main)"',
    ]
    ALLOW = [
        "git push -u origin fix/translation-sync-bugs",
        "git push origin HEAD",
        "git push",
        "git fetch upstream",
        "git log upstream/main --oneline",
        "gh pr create --repo RedHatQuickCourses/ocp-virt-cookbook_ja --title t",
        "gh pr list --repo RedHatQuickCourses/ocp-virt-cookbook",
        "gh pr view 2",
        'echo "git push upstream main"',
        "ls",
        # PR 本文やコミットメッセージに書かれたコマンド名はデータであり、拒否しない
        "gh pr create --repo RedHatQuickCourses/ocp-virt-cookbook_ja --body-file - <<'EOF'\n"
        "- Block `git push upstream` and `gh pr create` without `--repo`\n"
        "EOF",
        'gh pr create --repo RedHatQuickCourses/ocp-virt-cookbook_ja --title t '
        '--body "never run\ngit push upstream main\nhere"',
        "git commit -q -F - <<'EOF'\nfix: block git push upstream\n\ngh pr create without --repo\nEOF",
        "git commit -m \"$(cat <<'EOF'\nmention git push upstream\nEOF\n)\"",
    ]

    def _decide(self, command: str) -> str | None:
        return _run_hook("guard-git-remote.py",
                         {"tool_name": "Bash", "tool_input": {"command": command}},
                         _REPO_ROOT)

    def test_denied(self):
        for cmd in self.DENY:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self._decide(cmd))

    def test_allowed(self):
        for cmd in self.ALLOW:
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._decide(cmd))


class TestEnglishMessages(unittest.TestCase):
    """コミットメッセージと PR / Issue のメッセージは英語で書く。"""

    REPO = "--repo RedHatQuickCourses/ocp-virt-cookbook_ja"
    DENY = [
        'git commit -m "fix: 不具合を修正"',
        "git commit -q -F - <<'EOF'\nfix: sync tool\n\n日本語の説明\nEOF",
        "git commit -m \"$(cat <<'EOF'\n翻訳を更新\nEOF\n)\"",
        "git -C /tmp/wt commit --message=修正",
        f"gh pr create {REPO} --title 'fix: 修正' --body b",
        f"gh pr create {REPO} --title t --body-file - <<'EOF'\n## 概要\nEOF",
        f"gh pr comment 7 {REPO} --body 'レビューありがとう'",
        f"gh pr edit 7 {REPO} --title 'chore: 用語集'",
        f"gh issue create {REPO} -t t -b '本文'",
        # -R を先に書いても、サブコマンドを読み違えない
        "gh -R RedHatQuickCourses/ocp-virt-cookbook_ja issue create -t t -b '本文'",
        # close / reopen のコメントと、マージコミットのメッセージ
        f"gh issue close 3 {REPO} --comment '対応済みです'",
        f"gh pr reopen 3 {REPO} -c '再開します'",
        f"gh pr merge 13 {REPO} --squash --body '日本語の本文'",
        f"gh pr merge 13 {REPO} --squash -t 'マージ'",
        # git のオプションの書き方の違い、merge と tag のメッセージ
        "git commit --file=- <<'EOF'\n日本語の説明\nEOF",
        "git commit -am '修正'",
        "git commit -m修正",
        "git merge -m 'マージします' origin/main",
        "git tag -a v1 -m 'リリース'",
        # 行の継続で次の行に書いたオプション
        f"gh pr create {REPO} \\\n  --title 'fix: 修正' \\\n  --body b",
        # 2>/dev/null の後のヒアドキュメントも、そのコマンドの標準入力
        "git commit -F - 2>/dev/null <<'EOF'\n日本語の説明\nEOF",
        # パイプの前の cat / echo の出力
        "cat <<'EOF' | git commit -F -\n日本語の説明\nEOF",
        "echo '修正' | git commit -F -",
        # 同じ呼び出しで先に書き込む本文ファイル
        f"cat > /nonexistent-dir/body.md <<'EOF'\n## 概要\nEOF\n"
        f"gh pr comment 7 {REPO} --body-file /nonexistent-dir/body.md",
        # 字下げした EOF は終端ではない
        "git commit -F - <<'EOF'\nfix: x\n  EOF\n日本語\nEOF",
        # gh pr new と、短いオプションのまとまり (-a は承認、b が本文)
        f"gh pr new {REPO} --title '修正'",
        f"gh pr review 7 {REPO} -ab '修正'",
        # コードブロックの後の日本語
        f"gh pr comment 7 {REPO} --body-file - <<'EOF'\n```\nok\n```\n説明\nEOF",
        # 行末の | の後の改行でもパイプはつながる
        "echo '修正' |\n  git commit -F -",
        # 標準入力のリダイレクトは最後のものが効く
        "git commit -F - <<<English <<<'日本語'",
        # printf の書式を展開した出力
        "printf '%s\\n' '修正' | git commit -F -",
        # $(...) の中のコマンドと、$(...) を引数にしたコマンド
        f'url="$(gh pr create {REPO} --title \'修正\' --body b)"',
        f"gh pr comment $(gh pr view --json number --jq .number) {REPO} -b '修正'",
        # 1 行目のインラインの ```...``` はコードブロックの始まりではない
        f"gh pr comment 7 {REPO} --body-file - <<'EOF'\n```example```\n日本語の段落\nEOF",
    ]
    ALLOW = [
        "git commit -m 'fix: keep `bond` instead of `ボンド`'",
        "git commit -q -F - <<'EOF'\nfix: sync tool\n\nCo-Authored-By: x\nEOF",
        f"gh pr create {REPO} --title t --body-file - <<'EOF'\n## Summary\n`検証済みバージョン` block\nEOF",
        # メッセージを書かないコマンドの日本語は対象外
        "grep -rn 'ボンド' modules/",
        "cat <<'EOF' > /tmp/x.adoc\n日本語のページ\nEOF",
        "gh pr view 7 --repo RedHatQuickCourses/ocp-virt-cookbook_ja",
        "git log --oneline -3",
        # メッセージ以外 (パス、ブランチ名) の日本語は対象外
        "git commit -m 'Update glossary' -- modules/用語.adoc",
        "git checkout -b fix/用語",
        # 同じ Bash 呼び出しの、メッセージではないヒアドキュメント
        "cat <<'EOF' > /tmp/x.adoc\n日本語のページ\nEOF\ngit commit -q -F - <<'EOF'\nfix: english only\nEOF",
        # かなと漢字のない記号だけ (英文で句読点そのものを指す) は通す
        f"gh pr edit 13 {REPO} --body 'Spaces before 。 and 、 are removed; 「A」 stays'",
        # 二重バッククォートの中
        "git commit -m 'fix: keep `` `a`、`b` `` as is'",
        # gh pr review の -c はコメントではなくフラグ
        f"gh pr review 7 {REPO} -c -b 'Looks good'",
        # 引用符の中の <<EOF はヒアドキュメントではない (後のページの本文を取らない)
        "git commit -m 'Document <<EOF syntax'\ncat <<'EOF' > /tmp/x.adoc\n日本語のページ\nEOF",
        # 標準入力以外 (fd 3) のヒアドキュメント
        "git commit -F - 3<<'EOF' <<'END'\n日本語\nEOF\nfix: english\nEND",
        # ``` / ~~~ で囲んだ引用
        f"gh pr comment 7 {REPO} --body-file - <<'EOF'\nSee:\n\n```adoc\n== 概要\n```\nEOF",
        f"gh pr comment 7 {REPO} --body '~~~\n日本語\n~~~\nEnglish'",
        # カタカナの中点 (記号) だけ
        "git commit -m 'Remove spaces around ・'",
        # コメントの日本語
        "git commit -m 'fix: x'  # 日本語のコメント",
        # 行の継続 (英語)
        f"gh pr create {REPO} \\\n  --title 'fix: x' \\\n  --body b",
        "git commit -F - <<<'日本語' <<<English",
        # 展開すると日本語がバッククォートの中に入る printf
        "printf 'Use `%s`' '用語' | git commit -F -",
        # -H (head ブランチ) の値の t をタイトルと読まない
        f"gh pr create {REPO} -Htopic/用語 -t 'fix: x' -b b",
        # gh issue close の -r は理由 (値をとる)
        f"gh issue close 3 {REPO} -rcompleted -c 'Done'",
        # $(...) に渡したヒアドキュメントは、cat でなければ出力ではない
        f"gh pr comment 7 {REPO} --body \"Lines: $(wc -l <<'EOF'\n日本語\nEOF\n)\"",
        # gh pr edit の -m (マイルストーン) の値
        f"gh pr edit 7 {REPO} -mOctober/用語",
    ]

    def _decide(self, command: str, cwd: str = _REPO_ROOT) -> str | None:
        return _run_hook("guard-git-remote.py",
                         {"tool_name": "Bash", "cwd": cwd,
                          "tool_input": {"command": command}},
                         _REPO_ROOT)

    def test_denied(self):
        for cmd in self.DENY:
            with self.subTest(cmd=cmd):
                self.assertIn("英語", self._decide(cmd) or "")

    def test_allowed(self):
        for cmd in self.ALLOW:
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._decide(cmd))

    def test_message_file_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "body.md"), "w", encoding="utf-8") as fh:
                fh.write("## 概要\n")
            self.assertIsNotNone(self._decide(
                f"gh pr create {self.REPO} --title t --body-file body.md", tmp))
            with open(os.path.join(tmp, "body.md"), "w", encoding="utf-8") as fh:
                fh.write("## Summary\n")
            self.assertIsNone(self._decide(
                f"gh pr create {self.REPO} --title t --body-file body.md", tmp))

    def test_message_file_is_read_from_the_command_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "msg.txt"), "w", encoding="utf-8") as fh:
                fh.write("修正\n")
            # git -C と cd の後の相対パスは、そのディレクトリから読む
            self.assertIsNotNone(self._decide(f"git -C {tmp} commit -F msg.txt"))
            self.assertIsNotNone(self._decide(f"cd {tmp} && git commit -F msg.txt"))
            # -Fmsg.txt と、標準入力をファイルから渡すもの
            self.assertIsNotNone(self._decide("git commit -Fmsg.txt", tmp))
            self.assertIsNotNone(self._decide("git commit -F - < msg.txt", tmp))

    def test_subshell_cd_does_not_leak(self):
        # (cd sub && ...) の後は元のディレクトリから読む
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, "sub"))
            with open(os.path.join(tmp, "msg.txt"), "w", encoding="utf-8") as fh:
                fh.write("修正\n")
            with open(os.path.join(tmp, "sub", "msg.txt"), "w", encoding="utf-8") as fh:
                fh.write("fix: x\n")
            self.assertIsNotNone(self._decide("(cd sub && ls); git commit -F msg.txt", tmp))
            self.assertIsNone(self._decide("(cd sub; git commit -F msg.txt)", tmp))

    def test_file_written_earlier_is_checked_with_new_content(self):
        # 先に書き込む内容で調べる (ディスク上の古い内容ではない)
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "body.md"), "w", encoding="utf-8") as fh:
                fh.write("## Summary\n")
            write_ja = "cat > body.md <<'EOF'\n## 概要\nEOF\n"
            write_en = "cat > body.md <<'EOF'\n## Summary\nEOF\n"
            gh = f"gh pr comment 7 {self.REPO} --body-file body.md"
            self.assertIsNotNone(self._decide(write_ja + gh, tmp))
            with open(os.path.join(tmp, "body.md"), "w", encoding="utf-8") as fh:
                fh.write("## 概要\n")
            self.assertIsNone(self._decide(write_en + gh, tmp))
            # 追記は古い内容に足したもの
            self.assertIsNotNone(self._decide(
                "echo 'More' >> body.md && " + gh, tmp))
            # 内容が分からない書き込み (スクリプトの出力) は調べない
            self.assertIsNone(self._decide("python3 gen.py > body.md && " + gh, tmp))

    def test_substitution_reads_the_file(self):
        # -m "$(cat file)" はファイルの内容で調べる (コマンドの文字列ではない)
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (("ja.txt", "修正\n"), ("用語.txt", "fix: terms\n")):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                    fh.write(text)
            self.assertIsNotNone(self._decide('git commit -m "$(cat ja.txt)"', tmp))
            self.assertIsNotNone(self._decide('git commit -m "$(< ja.txt)"', tmp))
            self.assertIsNone(self._decide('git commit -m "$(cat 用語.txt)"', tmp))
            # 出力の分からないコマンドは調べない
            self.assertIsNone(self._decide('git commit -m "$(date)"', tmp))

    def test_substitution_with_quoted_name_and_here_string(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "commit message.txt"), "w", encoding="utf-8") as fh:
                fh.write("修正\n")
            self.assertIsNotNone(self._decide(
                "git commit -m \"$(cat 'commit message.txt')\"", tmp))
            self.assertIsNotNone(self._decide(
                "git commit -F - <<<\"$(cat 'commit message.txt')\"", tmp))
            # $(...) の出力をファイル名にしたもの: フックが落ちない (分からないので調べない)
            self.assertIsNone(self._decide('git commit -F "$(cat \'commit message.txt\')"', tmp))

    def test_cd_options_and_multiple_redirects(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, "sub"))
            with open(os.path.join(tmp, "sub", "msg.txt"), "w", encoding="utf-8") as fh:
                fh.write("修正\n")
            self.assertIsNotNone(self._decide("cd -- sub && git commit -F msg.txt", tmp))
            self.assertIsNotNone(self._decide("cd -P sub && git commit -F msg.txt", tmp))
            # 出力を受け取るのは最後のリダイレクトだけ (body.md は変わらない)
            with open(os.path.join(tmp, "body.md"), "w", encoding="utf-8") as fh:
                fh.write("Summary\n")
            self.assertIsNone(self._decide(
                "echo 日本語 >> body.md > log; git commit -F body.md", tmp))

    def test_gh_short_option_with_equals(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "body.md"), "w", encoding="utf-8") as fh:
                fh.write("## 概要\n")
            self.assertIsNotNone(self._decide(
                f"gh pr comment 7 {self.REPO} -F=body.md", tmp))
            self.assertIsNotNone(self._decide(
                f"gh pr comment 7 {self.REPO} -F=- < body.md", tmp))

    def test_conditional_write_keeps_the_old_content(self):
        # || の後の書き込みは行われないこともある (古い内容も調べる)
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "body.md"), "w", encoding="utf-8") as fh:
                fh.write("修正\n")
            self.assertIsNotNone(self._decide(
                "test -s body.md || echo Summary > body.md; git commit -F body.md", tmp))
            self.assertIsNone(self._decide(
                "echo Summary > body.md; git commit -F body.md", tmp))

    def test_large_files_are_not_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "big.txt"), "w", encoding="utf-8") as fh:
                fh.write("修正\n" * 300_000)
            self.assertIsNone(self._decide("git commit -F big.txt", tmp))

    def test_unreadable_message_files_are_skipped(self):
        # FIFO は開かない (フックが止まる、メッセージを先に読んでしまう)。
        # UTF-8 でないファイルでフックが落ちない
        with tempfile.TemporaryDirectory() as tmp:
            os.mkfifo(os.path.join(tmp, "fifo"))
            with open(os.path.join(tmp, "bad.txt"), "wb") as fh:
                fh.write(b"\xff\xfe fix\n")
            self.assertIsNone(self._decide("git commit -F fifo", tmp))
            self.assertIsNone(self._decide("git commit -F bad.txt", tmp))


class TestGuardMainBranch(unittest.TestCase):
    def _decide(self, project: str, path: str) -> str | None:
        return _run_hook("guard-main-branch.py",
                         {"tool_name": "Edit", "tool_input": {"file_path": path},
                          "cwd": project}, project)

    def test_main_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            _git(tmp, "init", "-q", "-b", "main")
            with open(os.path.join(tmp, ".gitignore"), "w") as fh:
                fh.write("local.json\n")
            # コミット前 (unborn) の main でも拒否する
            self.assertIsNotNone(self._decide(tmp, os.path.join(tmp, "modules/a.adoc")))
            self.assertIsNotNone(self._decide(tmp, "modules/a.adoc"))
            # git 管理外のファイルとリポジトリ外のファイルは対象外
            self.assertIsNone(self._decide(tmp, os.path.join(tmp, "local.json")))
            self.assertIsNone(self._decide(tmp, os.path.join(tempfile.gettempdir(), "x.txt")))

    def test_work_branch_and_detached_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            _git(tmp, "init", "-q", "-b", "main")
            _git(tmp, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                 "-c", "core.hooksPath=/dev/null", "commit", "-q", "--allow-empty", "-m", "i")
            self.assertIsNotNone(self._decide(tmp, os.path.join(tmp, "CLAUDE.md")))
            _git(tmp, "switch", "-q", "-c", "fix/y")
            self.assertIsNone(self._decide(tmp, os.path.join(tmp, "CLAUDE.md")))
            _git(tmp, "switch", "-q", "--detach")
            self.assertIsNone(self._decide(tmp, os.path.join(tmp, "CLAUDE.md")))


class TestFormatAdocHook(unittest.TestCase):
    """整形フックは modules/**/*.adoc にだけ _lib/formatting を適用する。"""

    def _project(self, tmp: str) -> str:
        # フックは <project>/tools/translation の _lib を使う
        os.symlink(os.path.join(_REPO_ROOT, "tools"), os.path.join(tmp, "tools"))
        return tmp

    def _edit(self, project: str, rel: str, text: str) -> str:
        path = os.path.join(project, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        self.assertIsNone(_run_hook("format-adoc.py",
                                    {"tool_name": "Edit", "tool_input": {"file_path": path}},
                                    project))
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_formats_module_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._project(tmp)
            out = self._edit(p, "modules/a/pages/x.adoc",
                             "テスト（括弧）でIPを使う\n----\nコード（そのまま）\n----\n")
            self.assertEqual(out, "テスト (括弧) で IP を使う\n----\nコード（そのまま）\n----\n")

    def test_ignores_files_outside_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._project(tmp)
            self.assertEqual(self._edit(p, "README.adoc", "テスト（括弧）\n"), "テスト（括弧）\n")
            self.assertEqual(self._edit(p, "modules/a/pages/x.txt", "テスト（括弧）\n"),
                             "テスト（括弧）\n")


if __name__ == "__main__":
    unittest.main()
