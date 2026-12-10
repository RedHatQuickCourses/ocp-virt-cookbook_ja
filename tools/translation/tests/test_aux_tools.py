#!/usr/bin/env python3
"""補助ツールの変更 (SYNC-TEST-SPEC 4.8 の BC-24 から BC-29、BC-31) のテスト。

検査ツールの終了コード、validate-structure.py、check-diagrams.py、
find-duplicates.py、書式整形の規則、見出しの用語集の照合を確かめる。
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _TOOL_ROOT)

PAGE = "modules/x/pages/a.adoc"
SNAP = f"tools/translation/originals/{PAGE}"
MANIFEST = "tools/translation/manifest.json"


def _load(script: str, name: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_TOOL_ROOT, script))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod     # dataclass が自分のモジュールを参照する
    spec.loader.exec_module(mod)
    return mod


def _git(cwd: str, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def _init_repo(path: str) -> None:
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "test")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "config", "core.hooksPath", "/dev/null")


def _commit(path: str) -> None:
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "c")


def _write(root: str, rel: str, content: str) -> None:
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


def _run(cwd: str, script: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, os.path.join(_TOOL_ROOT, script), *args],
        cwd=cwd, capture_output=True, text=True, env=env,
    )


def _env_without_git(tmp: str) -> dict:
    """git を起動できない環境 (PATH に git のない空のディレクトリだけを置く)。"""
    empty = os.path.join(tmp, "empty-bin")
    os.makedirs(empty, exist_ok=True)
    return {**os.environ, "PATH": empty}


def _manifest(root: str, *paths: str) -> None:
    _write(root, MANIFEST, json.dumps(
        {"version": 2, "files": {p: {"blocks": {}} for p in paths}}))


EN = "= Title\n\n== Section\n\nFirst paragraph.\n\nSecond paragraph.\n"
JA_OK = "= タイトル\n\n== セクション\n\n最初の段落。\n\n2 つ目の段落。\n"
JA_MERGED = "= タイトル\n\n== セクション\n\n最初の段落。2 つ目の段落。\n"


# ---------------------------------------------------------------------------
# BC-24 検査ツールの終了コード
# ---------------------------------------------------------------------------

class TestCheckerExitCodes(unittest.TestCase):
    """検査を始められなければ 2、問題があれば 1、なければ 0。"""

    def _repo(self, tmp: str, ja: str = JA_OK) -> None:
        _init_repo(tmp)
        _write(tmp, PAGE, ja)
        _write(tmp, SNAP, EN)
        _commit(tmp)

    @staticmethod
    def _c_locale() -> dict:
        # Git のメッセージを英語にする (翻訳されたメッセージの環境でも同じ結果に)
        return {**os.environ, "LC_ALL": "C"}

    def _assert_git_error(self, r: subprocess.CompletedProcess) -> None:
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("Error:", r.stderr)
        self.assertIn("fatal: bad revision", r.stderr)    # Git の標準エラーを含める
        self.assertNotIn("Traceback", r.stderr)

    def test_check_terms_and_check_code(self):
        for script in ("check-terms.py", "check-code.py"):
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                self._repo(tmp)
                self._assert_git_error(_run(tmp, script, "--changed", "no-such-ref",
                                            env=self._c_locale()))
                _write(tmp, "other/readme.txt", "x\n")
                r = _run(tmp, script, "other")
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("対象の .adoc ファイルがありません", r.stdout)
                self.assertEqual(_run(tmp, script, "modules").returncode, 0)

    def test_git_that_cannot_be_started(self):
        for script, args in (("check-terms.py", ("--changed", "main")),
                             ("check-code.py", ("--changed", "main")),
                             ("find-duplicates.py", ()),
                             ("check-diagrams.py", ("--upstream-ref", "HEAD"))):
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                self._repo(tmp)
                r = _run(tmp, script, *args, env=_env_without_git(tmp))
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("could not be run", r.stderr)
                self.assertNotIn("Traceback", r.stderr)

    def test_check_terms_finding_is_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp, JA_OK.replace("最初の段落。", "ワーカーノードの段落。"))
            self.assertEqual(_run(tmp, "check-terms.py").returncode, 1)

    def test_check_code_finding_is_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            _write(tmp, SNAP, EN + "\n----\noc get vm\n----\n")
            _write(tmp, PAGE, JA_OK + "\n----\noc get vms\n----\n")
            self.assertEqual(_run(tmp, "check-code.py").returncode, 1)

    def test_validate_structure_without_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            r = _run(tmp, "validate-structure.py")
            self.assertEqual(r.returncode, 2)
            self.assertIn("manifest.json not found", r.stderr)
            _write(tmp, MANIFEST, "{not json")
            r = _run(tmp, "validate-structure.py")
            self.assertEqual(r.returncode, 2)
            self.assertIn("not valid JSON", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
            _write(tmp, MANIFEST, json.dumps({"version": 2, "files": {}}))
            r = _run(tmp, "validate-structure.py")
            self.assertEqual(r.returncode, 2)
            self.assertIn("manifest contains no file entries", r.stderr)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read any file")
    def test_validate_structure_with_unreadable_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            _manifest(tmp, PAGE)
            path = os.path.join(tmp, MANIFEST)
            os.chmod(path, 0)
            try:
                if os.access(path, os.R_OK):
                    self.skipTest("chmod cannot deny reads on this platform")
                r = _run(tmp, "validate-structure.py")
            finally:
                os.chmod(path, 0o644)
        self.assertEqual(r.returncode, 2)
        self.assertIn("manifest.json: cannot be read", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_validate_structure_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp, JA_MERGED)
            _manifest(tmp, PAGE)
            self.assertEqual(_run(tmp, "validate-structure.py").returncode, 0)
            self.assertEqual(_run(tmp, "validate-structure.py", "--strict").returncode, 1)
            _write(tmp, PAGE, JA_OK)
            self.assertEqual(_run(tmp, "validate-structure.py", "--strict").returncode, 0)

    def test_find_duplicates(self):
        line = "これは重複して挿入された十分に長い日本語の文です。"
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            self._assert_git_error(_run(tmp, "find-duplicates.py", "--base", "no-such-ref",
                                        env=self._c_locale()))
            r = _run(tmp, "find-duplicates.py", "modules/no-such")
            self.assertEqual(r.returncode, 2)
            self.assertIn("Error: modules/no-such not found", r.stderr)
            self.assertEqual(_run(tmp, "find-duplicates.py").returncode, 0)
            _write(tmp, PAGE, JA_OK + f"\n{line}\n\n{line}\n")
            r = _run(tmp, "find-duplicates.py")
            self.assertEqual(r.returncode, 1)
            self.assertIn(f"{PAGE}:9,11:", r.stdout)
            # pathspec の記号を使った引数は、存在を確かめずに Git に渡す
            for spec in (":(glob)modules/*/pages/*.adoc", "modules/*/pages/a.adoc"):
                with self.subTest(spec=spec):
                    r = _run(tmp, "find-duplicates.py", spec)
                    self.assertEqual(r.returncode, 1, r.stderr)
                    self.assertIn(f"{PAGE}:9,11:", r.stdout)


# ---------------------------------------------------------------------------
# BC-25 validate-structure.py
# ---------------------------------------------------------------------------

class TestValidateStructureCli(unittest.TestCase):
    PAGE_B = "modules/x/pages/b.adoc"
    PAGE_C = "modules/x/pages/c.adoc"
    PAGE_OTHER = "modules/xy/pages/a.adoc"

    def _repo(self, tmp: str) -> None:
        _write(tmp, PAGE, JA_MERGED)
        _write(tmp, SNAP, EN)
        _write(tmp, self.PAGE_OTHER, JA_OK)
        _write(tmp, f"tools/translation/originals/{self.PAGE_OTHER}", EN)
        _manifest(tmp, PAGE, self.PAGE_OTHER)

    def test_path_forms_give_the_same_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            outs = [_run(tmp, "validate-structure.py", p).stdout
                    for p in ("modules/x", "./modules/x/", os.path.join(tmp, "modules", "x"))]
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(outs[0], outs[2])
        self.assertIn(PAGE, outs[0])
        self.assertNotIn(self.PAGE_OTHER, outs[0])     # modules/xy は範囲の外

    def test_missing_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            r = _run(tmp, "validate-structure.py", "modules/no-such")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stderr.strip(), "Error: modules/no-such not found")

    def test_managed_path_without_ja_file_is_not_an_error(self):
        # 作業ツリーにないがマニフェストにあるパスは検査不能として扱う
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            _write(tmp, f"tools/translation/originals/{self.PAGE_B}", EN)
            _manifest(tmp, PAGE, self.PAGE_B)
            r = _run(tmp, "validate-structure.py", self.PAGE_B)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"{self.PAGE_B}: not checked (JA file not found)", r.stdout)

    def test_not_checked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            _write(tmp, PAGE, JA_OK)
            _write(tmp, self.PAGE_B, JA_OK)              # スナップショットがない
            _write(tmp, f"tools/translation/originals/{self.PAGE_C}", EN)  # 日本語がない
            _manifest(tmp, PAGE, self.PAGE_B, self.PAGE_C)
            r = _run(tmp, "validate-structure.py")
            strict = _run(tmp, "validate-structure.py", "--strict")
        self.assertEqual(r.returncode, 0)
        self.assertIn(f"{self.PAGE_B}: not checked (snapshot not found)\n\n", r.stdout)
        self.assertIn(f"{self.PAGE_C}: not checked (JA file not found)\n\n", r.stdout)
        self.assertTrue(r.stdout.rstrip().endswith("1 file OK, 2 files not checked"), r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertEqual(strict.returncode, 1)

    def test_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            r = _run(tmp, "validate-structure.py")
        self.assertIn(f"{PAGE}: 1 violations\n", r.stdout)
        self.assertTrue(r.stdout.rstrip().endswith("1 file with violations, 1 file OK"),
                        r.stdout)


class TestValidateStructureRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vs = _load("validate-structure.py", "validate_structure_aux")

    def test_ja_only_anchor_before_heading_is_not_counted(self):
        en = "= Title\n\n== A\n\nText.\n\n== B\n\nMore.\n"
        ja = "= タイトル\n\n== A\n\nテキスト。\n\n[[b-anchor]]\n== B\n\nさらに。\n"
        self.assertEqual(self.vs._validate_file(en, ja, PAGE), [])
        ja = ja.replace("[[b-anchor]]", "[#b-anchor]")
        self.assertEqual(self.vs._validate_file(en, ja, PAGE), [])

    def test_ja_only_anchor_before_the_first_heading(self):
        en = "== A\n\nText A.\n\n== B\n\nText B.\n"
        ja = "[[a]]\n== A\n\nテキスト A。\n\n== B\n\nテキスト B。\n"
        self.assertEqual(self.vs._validate_file(en, ja, PAGE), [])
        # 段落が別の見出しの下に移ったものは見つける
        ja = "[[a]]\n== A\n\nテキスト A。\n\nテキスト B。\n\n== B\n"
        self.assertEqual(len(self.vs._validate_file(en, ja, PAGE)), 2)

    def test_root_sections_are_compared_with_each_other(self):
        # EN の _root はアンカーだけ (除くと空)。JA の _root にだけ段落がある
        en = "[[a]]\n== A\n\nText A.\n"
        ja = "余分な段落。\n\n[[a]]\n== A\n\nテキスト A。\n"
        violations = self.vs._validate_file(en, ja, PAGE)
        self.assertEqual(len(violations), 1)
        self.assertIn('section "_root": EN has 0 prose, JA has 1', violations[0])
        # どちらの _root も空なら、見出しの区間どうしを比べる
        self.assertEqual(self.vs._validate_file(en, ja.replace("余分な段落。\n\n", ""), PAGE), [])

    def test_attribute_line_with_more_than_an_anchor_is_counted(self):
        en = "= Title\n\n== A\n\nText.\n"
        for extra in ("[[b]]\n[.role]", "[#b.warning]", "[#b%collapsible]"):
            with self.subTest(extra=extra):
                ja = f"= タイトル\n\n== A\n\nテキスト。\n\n{extra}\n"
                self.assertTrue(any("block_attribute" in v
                                    for v in self.vs._validate_file(en, ja, PAGE)))

    def test_code_block_contents_are_not_compared(self):
        en = "= Title\n\n== A\n\n.Create the VM\n[source,bash]\n----\noc apply -f vm.yaml  # apply\n----\n"
        ja = "= タイトル\n\n== A\n\n.VM を作成する\n[source,bash]\n----\noc apply -f vm.yaml  # 適用\n----\n"
        self.assertEqual(self.vs._validate_file(en, ja, PAGE), [])

    def test_violation_label_is_the_ja_slug(self):
        violations = self.vs._validate_file(EN, JA_MERGED, PAGE)
        self.assertEqual(len(violations), 1)
        self.assertIn('section "セクション": EN has 2 prose, JA has 1', violations[0])
        self.assertIn("paragraph may have been merged", violations[0])


# ---------------------------------------------------------------------------
# BC-26 check-diagrams.py
# ---------------------------------------------------------------------------

class TestCheckDiagramsDelimiters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cd = _load("check-diagrams.py", "check_diagrams_aux")

    def test_other_delimiter_shapes_are_diagram_lines(self):
        text = "----\n....\n┌──┐\n-----\n----\nafter\n"
        self.assertEqual(self.cd._code_blocks(text),
                         [[(2, "...."), (3, "┌──┐"), (4, "-----")]])

    def test_box_after_a_dotted_line_keeps_its_line_numbers(self):
        text = ("----\n"
                "....\n"
                "┌──────┐\n"
                "│ あい │\n"
                "└──────┘\n"
                "----\n")
        boxes = self.cd.box_issues(text)
        self.assertEqual(len(boxes), 1)
        self.assertEqual(boxes[0].line, 3)
        self.assertIn("4 行", self.cd.format_box(boxes[0]))

    def test_dotted_line_inside_a_box_breaks_the_left_side(self):
        # 飛ばすと上下の行が隣り合い、閉じた枠に見えてしまう
        text = ("----\n"
                "┌──────┐\n"
                "│ abcd │\n"
                "....\n"
                "│ abcd │\n"
                "└──────┘\n"
                "----\n")
        self.assertEqual([b for b in self.cd.find_boxes(text) if not b.bad_rows], [])


# ---------------------------------------------------------------------------
# BC-27 find-duplicates.py
# ---------------------------------------------------------------------------

class TestFindDuplicatesFences(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fd = _load("find-duplicates.py", "find_duplicates_aux")

    def test_other_delimiter_inside_a_block_does_not_close_it(self):
        inside = "oc get vm -n my-namespace --show-labels"
        dup = "これは重複して挿入された十分に長い日本語の文です。"
        lines = ["----", inside, "....", inside, "----", dup, "", dup]
        self.assertEqual(self.fd.duplicated_added_lines(lines, {inside, dup}),
                         {dup: [6, 8]})

    def test_opening_delimiter_with_trailing_space(self):
        inside = "oc get vm -n my-namespace --show-labels"
        dup = "これは重複して挿入された十分に長い日本語の文です。"
        lines = ["---- ", inside, inside, "----", dup, dup]
        self.assertEqual(self.fd.duplicated_added_lines(lines, {inside, dup}),
                         {dup: [5, 6]})


# ---------------------------------------------------------------------------
# BC-28、BC-29 書式整形
# ---------------------------------------------------------------------------

class TestFormattingRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sp = _load("add-jp-lat-spaces.py", "add_jp_lat_spaces_aux")
        cls.fw = _load("convert-fullwidth-parens.py", "convert_fullwidth_parens_aux")

    def _space(self, line: str) -> str:
        return self.sp.process_lines([line + "\n"])[0][0].rstrip("\n")

    def test_jp_lat_spaces(self):
        for line in ("API・CLI", "シングルノード・Hosted Cluster", "「サイズ」(説明)",
                     "『本』(説明)", "【注】(説明)", "|_(デフォルト)_", "*(太字)*"):
            with self.subTest(line=line):
                self.assertEqual(self._space(line), line)
        self.assertEqual(self._space("foo(bar)"), "foo (bar)")
        self.assertEqual(self._space("仮想マシン(VM)を管理"), "仮想マシン (VM) を管理")
        self.assertEqual(self._space("値(例)_x"), "値 (例)_x")

    def test_jp_lat_spaces_is_idempotent(self):
        for line in ("API・CLI と foo(bar)", "「サイズ」(説明) と_(デフォルト)_",
                     "仮想マシン(VM)を管理"):
            with self.subTest(line=line):
                once = self._space(line)
                self.assertEqual(self._space(once), once)

    def test_url_before_nakaguro_keeps_its_boundary(self):
        from _lib.formatting import format_text
        cases = {
            # 別の URL が続く (それぞれの URL が自分の [説明] を持つ)
            "https://one.example・https://two.example":
                "https://one.example ・ https://two.example",
            "https://one.example・https://two.example[Two]":
                "https://one.example ・ https://two.example[Two]",
            "https://a.example・https://b.example・https://c.example":
                "https://a.example ・ https://b.example ・ https://c.example",
            "https://a.example・link:https://b.example[Two]":
                "https://a.example ・ link:https://b.example[Two]",
            "https://one.example・ https://two.example":
                "https://one.example ・ https://two.example",
            "https://one.example・": "https://one.example ・",
            # URL が続く (以前の規則と同じく、自動でリンクになるように)
            "資料・https://example.org/wiki/仮想化": "資料・ https://example.org/wiki/仮想化",
            # 日本語が続く
            "https://a.example・ほか": "https://a.example ・ほか",
            "詳細は https://example.org/wiki/Red・ハット を参照":
                "詳細は https://example.org/wiki/Red ・ハット を参照",
            # 変えないもの
            "検索は https://example.org/?q=・ で": None,
            "link:https://example.org/wiki/レッド・ハット[資料]": None,
            "link:https://example.org/wiki/Red・ハット[資料]": None,
            "https://a.example/x?q=a・b": None,
            "詳細は https://one.example・API・CLI を参照": None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                once = format_text(text + "\n")
                self.assertEqual(once, (expected or text) + "\n")
                self.assertEqual(format_text(once), once)

    def test_fullwidth_parens_outside_backticks_only(self):
        line = "値（例）は `a（b）` と ``c（d）`` です（注）"
        out = self.fw.process_lines([line + "\n"])[0][0].rstrip("\n")
        self.assertEqual(out, "値(例)は `a（b）` と ``c（d）`` です(注)")

    def test_cli_collects_each_file_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, PAGE, "消費（消去）\n")
            r = _run(tmp, "convert-fullwidth-parens.py", "--dry-run", "modules", PAGE)
        self.assertEqual(r.returncode, 0)
        self.assertIn("1 files would be modified, 1 lines changed", r.stdout)


# ---------------------------------------------------------------------------
# BC-31 見出しの用語集の照合
# ---------------------------------------------------------------------------

class TestHeadingGlossaryCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.st = _load("sync-translate.py", "sync_translate_aux")

    def test_lookup_ignores_case(self):
        self.assertEqual(self.st._apply_heading_glossary(["== Additional resources"]),
                         ["== 追加リソース"])
        self.assertEqual(self.st._apply_heading_glossary(["=== SEE ALSO [[see_also]]"]),
                         ["=== 参照 [[see_also]]"])
        self.assertIsNone(self.st._apply_heading_glossary(["== Additional resource"]))

    def test_issue_for_lowercase_english_heading(self):
        en = "= T\n\n== Additional resources\n\nText.\n"
        ja = "= T\n\n== その他のリソース\n\nテキスト。\n"
        self.assertEqual(self.st._heading_glossary_issues(ja, en),
                         [(3, "その他のリソース", "追加リソース")])
        self.assertEqual(self.st._heading_glossary_issues(ja.replace("その他の", "追加"), en),
                         [])


if __name__ == "__main__":
    unittest.main()
