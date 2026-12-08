#!/usr/bin/env python3
"""check-code.py (EN の原文からずれたコードブロックの検出) のテスト。"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPT = os.path.join(_TOOL_ROOT, "check-code.py")
PAGE = os.path.join("modules", "m", "pages", "p.adoc")
SNAP = os.path.join("tools", "translation", "originals", PAGE)


def _load():
    spec = importlib.util.spec_from_file_location("check_code", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod     # dataclass が自分のモジュールを参照する
    spec.loader.exec_module(mod)
    return mod


cc = _load()

BASH_EN = (
    "[source,bash]\n.Create the VM\n----\n# Create the VM\n"
    "oc apply -f vm.yaml\noc get vm\n----"
)
BASH_JA = (
    "[source,bash]\n.VM を作成する\n----\n# VM を作成します\n"
    "oc apply -f vm.yaml\noc get vm\n----"
)
TABLE_EN = (
    "[source,text]\n----\n┌──────┬───────┐\n│ Name │ Value │\n└──────┴───────┘\n----"
)
TREE_EN = (
    "[source,text]\n----\nDoes the VM need to run?\n"
    "├── Yes → runStrategy: Always\n│   Use this to park a VM.\n"
    "└── No → runStrategy: Halted\n----"
)
TREE_JA = (
    "[source,text]\n----\nVM は常に稼働している必要がありますか? (停止にも使います)\n"
    "├── Yes → runStrategy: Always\n└── No → runStrategy: Halted\n----"
)


def _page(*blocks: str, title: str = "= Title") -> str:
    return title + "\n\n" + "\n\n".join(blocks) + "\n"


class TestCompare(unittest.TestCase):
    def test_translated_title_and_comments_are_not_drift(self):
        self.assertEqual(cc.compare(_page(BASH_EN), _page(BASH_JA, title="= タイトル")).drifts, [])

    def test_whitespace_drift(self):
        ja = _page(BASH_JA.replace("oc get vm", "oc get  vm"))
        [d] = cc.compare(_page(BASH_EN), ja).drifts
        self.assertEqual(d.kind, "whitespace")
        self.assertEqual(d.line, 3)
        self.assertEqual("\n".join(d.fixed), BASH_JA)

    def test_content_drift_from_translated_or_old_code(self):
        # 訳されたコマンドと、古い版のコード (行が足りない)
        for ja_block in (
            BASH_JA.replace("oc get vm", "oc get 仮想マシン"),
            BASH_JA.replace("oc get vm\n", ""),
        ):
            [d] = cc.compare(_page(BASH_EN), _page(ja_block)).drifts
            self.assertEqual(d.kind, "content", ja_block)
            self.assertEqual("\n".join(d.fixed), BASH_JA)

    def test_unrelated_code_is_reported_as_mismatch(self):
        ja = _page("[source,bash]\n----\nvirtctl console vm1\nvirtctl stop vm1\n----")
        [d] = cc.compare(_page(BASH_EN), ja).drifts
        self.assertEqual(d.kind, "mismatch")
        self.assertFalse(d.fixable)

    def test_intentionally_translated_text_is_not_drift(self):
        self.assertEqual(cc.compare(_page(TREE_EN), _page(TREE_JA)).drifts, [])

    def test_code_inside_list_item(self):
        en = _page(". Check the status:\n+\n" + TABLE_EN)
        ja = _page(". 状態を確認します:\n+\n" + TABLE_EN.replace("──────┬───────", "──┬──"))
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.kind, "content")
        self.assertEqual(d.fixed, TABLE_EN.split("\n"))

    def test_title_and_attribute_order_is_not_drift(self):
        # parse_blocks はタイトル行を属性行の後に置くため、同期で書き出した
        # JA はこの順になる
        en = _page(".Create the VM\n" + BASH_EN.replace(".Create the VM\n", ""))
        self.assertEqual(cc.compare(en, _page(BASH_JA)).drifts, [])
        self.assertEqual(cc.compare(_page(BASH_EN), _page(
            ".VM を作成する\n" + BASH_JA.replace(".VM を作成する\n", ""))).drifts, [])

    def test_header_change_in_translated_text_block_is_drift(self):
        ja = _page(TREE_JA.replace("[source,text]", "[source,bash]"))
        [d] = cc.compare(_page(TREE_EN), ja).drifts
        self.assertEqual(d.kind, "content")
        self.assertEqual("\n".join(d.fixed), TREE_JA)

    def test_fix_that_would_drop_translated_comments_is_manual(self):
        en = _page("[source,bash]\n----\n# Check the nodes\noc get nodes\n"
                   "oc get vm\noc get vmi\noc get pods\noc get pvc\n----")
        ja = _page("[source,bash]\n----\n# ノードを確認します\noc get nodes\n"
                   "oc get vm\n----")
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.kind, "mismatch")
        self.assertFalse(d.fixable)

    def test_fix_that_would_drop_inline_comment_is_manual(self):
        # 行末のコメントを訳した行のキーが違う。直すと訳が英語に戻る
        en = _page("[source,yaml]\n----\nspec:\n  running: true  # Start the VM\n"
                   "  cores: 2  # CPU cores\n----")
        ja = _page("[source,yaml]\n----\nspec:\n  running: false  # VM を起動する\n"
                   "  cores: 2  # CPU コア数\n----")
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.kind, "mismatch")

    def test_hash_inside_quotes_is_not_taken_as_comment(self):
        en = _page("[source,bash]\n----\n# Show the ticket\necho \"ticket #123\"\n----")
        ja = _page("[source,bash]\n----\n# チケットを表示する\necho \"ticket #456 確認\"\n----")
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.kind, "mismatch")

    def test_ascii_change_after_quoted_hash_is_reported(self):
        en = _page("[source,bash]\n----\n# Show the ticket\necho \"ticket #123\"\n----")
        ja = _page("[source,bash]\n----\n# チケットを表示する\necho \"ticket #456\"\n----")
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.kind, "mismatch")

    def test_identical_block_with_quoted_hash_is_clean(self):
        block = "[source,bash]\n----\n# Show it\necho \"ticket #確認\"\n----"
        self.assertEqual(cc.compare(_page(block), _page(block)).drifts, [])

    def test_prompt_lines_count_in_similarity(self):
        # console の # はコメントではなく root のプロンプト
        en = _page("[source,console]\n----\n# oc get nodes\n----")
        ja = _page("[source,console]\n----\n# virtctl console vm1\n----")
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.kind, "mismatch")

    def test_comment_removed_upstream_is_manual(self):
        en = _page("[source,bash]\n----\noc get nodes\n----")
        ja = _page("[source,bash]\n----\n# ノードを確認します\noc get nodes\n----")
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.kind, "mismatch")

    def test_comment_after_tab_is_not_dropped(self):
        en = _page("[source,bash]\n----\n# Pods\noc get pods\t# List pods\n"
                   "oc get vm\noc get vmi\n----")
        ja = _page("[source,bash]\n----\n# Pod\noc get pods\t# Pod を一覧表示\n"
                   "oc get vm\noc get vmi\n----")
        drifts = cc.compare(en, ja).drifts
        self.assertTrue(all(not d.fixable for d in drifts), drifts)
        self.assertEqual(len(drifts), 1)

    def test_spaces_inside_quotes_after_hash_count(self):
        # 引用符の中の # はコメントではないので、行全体がコード。空白だけの
        # ずれとして報告し、--fix で引用符の中の空白も EN に戻す
        en = _page("[source,bash]\n----\n# Show\necho \"ticket #a  b\"\n----")
        ja = _page("[source,bash]\n----\n# 表示する\necho \"ticket #a b\"\n----")
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.kind, "whitespace")
        self.assertIn('echo "ticket #a  b"', d.fixed)

    def test_markdown_fences_in_translated_markdown_are_kept(self):
        en = _page("[source,markdown]\n----\nRun this:\n```bash\noc get vm\n```\n----")
        ja = _page("[source,markdown]\n----\n次を実行します:\n```bash\noc get vm\n```\n----")
        self.assertEqual(cc.compare(en, ja).drifts, [])

    def test_ascii_change_in_hash_line_inside_string_is_reported(self):
        # Python の三重引用符の中の # の行はデータ。日本語がないのに EN と違う
        en = _page('[source,python]\n----\n# Build the config\ncfg = """\n# key=1\n"""\n----')
        ja = _page('[source,python]\n----\n# 設定を作る\ncfg = """\n# key=2\n"""\n----')
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.kind, "mismatch")

    OUTPUT_EN = "Example output:\n----\nNAME   STATUS\nvm1    Running\n----"

    def test_ja_only_attribute_after_paragraph_line_is_kept(self):
        """直前が段落の行なら、JA にだけある [source,text] はずれとみなさない。

        ないと「出力例:」が setext 形式の見出しになる (SYNC-SPEC 9.36)。
        """
        ja = _page("出力例:\n[source,text]\n----\nNAME   STATUS\nvm1    Running\n----")
        self.assertEqual(cc.compare(_page(self.OUTPUT_EN), ja).drifts, [])

    def test_kept_attribute_does_not_hide_code_drift(self):
        ja = _page("出力例:\n[source,text]\n----\nNAME STATUS\nvm1 Running\n----")
        [d] = cc.compare(_page(self.OUTPUT_EN), ja).drifts
        self.assertEqual(d.kind, "whitespace")
        self.assertEqual(d.fixed, ["[source,text]", "----", "NAME   STATUS",
                                   "vm1    Running", "----"])

    def test_other_ja_only_attribute_is_drift(self):
        """[source,text] 以外の属性行は残さない。--fix で外すと見出しになる
        行の後では、代わりに [source,text] を置く。"""
        body = "----\nNAME   STATUS\nvm1    Running\n----"
        en = _page(self.OUTPUT_EN)
        [d] = cc.compare(en, _page("出力例:\n[source,bash,role=execute]\n" + body)).drifts
        self.assertEqual(d.kind, "content")
        self.assertEqual(d.fixed, ["[source,text]"] + body.split("\n"))
        # 見出しにならない長さの行の後では、属性行を外すだけ
        [d] = cc.compare(en, _page("次のように表示されます:\n[source,bash,role=execute]\n" + body)).drifts
        self.assertEqual(d.fixed, body.split("\n"))

    def test_missing_guard_is_reported_as_heading(self):
        ja = _page("出力例:\n----\nNAME   STATUS\nvm1    Running\n----")
        [d] = cc.compare(_page(self.OUTPUT_EN), ja).drifts
        self.assertEqual(d.kind, "heading")
        self.assertTrue(d.fixable)
        self.assertEqual(cc.apply_fixes(ja, [d]), _page(
            "出力例:\n[source,text]\n----\nNAME   STATUS\nvm1    Running\n----"))
        # 段落の 2 行目の後のデリミタは見出しにならない
        ja2 = _page("次のように表示されます。\n出力例:\n----\nNAME   STATUS\nvm1    Running\n----")
        self.assertEqual(cc.compare(_page("Text.\n" + self.OUTPUT_EN), ja2).drifts, [])

    def test_real_setext_headings_are_not_given_a_guard(self):
        en = "= T\n\nUsage\n-----\n\nText.\n\nSetup\n-----\n\nMore.\n"
        ja = "= T\n\n使用方法\n-----\n\n本文。\n\n設定手順\n-----\n\n続き。\n"
        self.assertEqual(cc.compare(en, ja).drifts, [])

    def test_ja_only_attribute_after_blank_line_is_drift(self):
        en = _page("Example output:", "----\nNAME   STATUS\n----")
        ja = _page("出力例:", "[source,text]\n----\nNAME   STATUS\n----")
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.fixed, ["----", "NAME   STATUS", "----"])

    def test_hash_data_changed_to_a_value_used_elsewhere_is_reported(self):
        """ヒアドキュメントの # の行は、同じ位置の EN の行と比べる。"""
        en = _page("[source,bash]\n----\n# Create the config\ncat <<EOF > cfg\n"
                   "# first\n# second\nEOF\n----")
        ja = _page("[source,bash]\n----\n# 設定ファイルを作る\ncat <<EOF > cfg\n"
                   "# first\n# first\nEOF\n----")
        [d] = cc.compare(en, ja).drifts
        self.assertEqual(d.kind, "mismatch")

    def test_different_number_of_blocks(self):
        ja = _page("テスト済みのバージョン:", "----\nOpenShift 4.20\n----", BASH_JA)
        result = cc.compare(_page(BASH_EN), ja)
        self.assertEqual(result.count_mismatch, (1, 2))


class TestApplyFixes(unittest.TestCase):
    def test_fixes_blocks_of_different_length_and_keeps_mismatch(self):
        other_en = "[source,bash]\n----\noc get nodes\n----"
        en = _page(BASH_EN, "Text.", other_en, TABLE_EN)
        ja = _page(BASH_JA.replace("oc get vm\n", ""), "本文。",
                   "[source,bash]\n----\nvirtctl console vm1\n----",
                   TABLE_EN.replace("│ Name │ Value │", "│ Name │  Value │"))
        result = cc.compare(en, ja)
        self.assertEqual([d.kind for d in result.drifts],
                         ["content", "mismatch", "whitespace"])
        fixed = cc.apply_fixes(ja, result.drifts)
        self.assertEqual(fixed, _page(BASH_JA, "本文。",
                                      "[source,bash]\n----\nvirtctl console vm1\n----",
                                      TABLE_EN))


class TestCli(unittest.TestCase):
    def _tree(self, tmp: str, en: str, ja: str) -> None:
        for rel, text in ((SNAP, en), (PAGE, ja)):
            os.makedirs(os.path.join(tmp, os.path.dirname(rel)), exist_ok=True)
            with open(os.path.join(tmp, rel), "w", encoding="utf-8") as fh:
                fh.write(text)

    def _run(self, tmp: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, _SCRIPT, *args], cwd=tmp,
                              capture_output=True, text=True)

    def test_report_then_fix(self):
        ja = _page(BASH_JA.replace("oc get vm", "oc get  vm"))
        with tempfile.TemporaryDirectory() as tmp:
            self._tree(tmp, _page(BASH_EN), ja)
            r1 = self._run(tmp)
            with open(os.path.join(tmp, PAGE), encoding="utf-8") as fh:
                unchanged = fh.read()
            r2 = self._run(tmp, "--fix")
            with open(os.path.join(tmp, PAGE), encoding="utf-8") as fh:
                fixed = fh.read()
            r3 = self._run(tmp)
        self.assertEqual(r1.returncode, 1, r1.stdout)
        self.assertIn(f"{PAGE}:3: 空白だけ違う", r1.stdout)
        self.assertEqual(unchanged, ja)
        self.assertEqual(r2.returncode, 0, r2.stdout)
        self.assertIn("CODEFIX", r2.stdout)
        self.assertEqual(fixed, _page(BASH_JA))
        self.assertEqual(r3.returncode, 0, r3.stdout)

    def test_fix_whitespace_leaves_content_drift(self):
        other_en = "[source,bash]\n----\noc get nodes\noc get pods\n----"
        en = _page(BASH_EN, other_en)
        ja = _page(BASH_JA.replace("oc get vm", "oc get  vm"),
                   other_en.replace("oc get pods", "oc get pods -A"))
        with tempfile.TemporaryDirectory() as tmp:
            self._tree(tmp, en, ja)
            r = self._run(tmp, "--fix-whitespace")
            with open(os.path.join(tmp, PAGE), encoding="utf-8") as fh:
                after = fh.read()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("内容が違う", r.stdout)
        self.assertEqual(after, _page(BASH_JA, other_en.replace("oc get pods", "oc get pods -A")))

    def test_lines_after_fix_point_to_the_fixed_page(self):
        # 上のブロックを直して行数が変わったら、残りの報告の行番号もずらす
        other_en = "[source,bash]\n----\noc get nodes\noc get pods\n----"
        other_ja = "[source,bash]\n----\nkind: Service\nmetadata: {}\n----"
        fenced = BASH_JA.replace("----\n# VM", "----\n```bash\n# VM").replace(
            "oc get vm\n----", "oc get vm\n```\n----")
        with tempfile.TemporaryDirectory() as tmp:
            self._tree(tmp, _page(BASH_EN, other_en), _page(fenced, other_ja))
            r = self._run(tmp, "--fix")
            with open(os.path.join(tmp, PAGE), encoding="utf-8") as fh:
                after = fh.read().split("\n")
        self.assertIn("CODEFIX", r.stdout)
        start = after.index("kind: Service") - 2     # [source,bash] の行 (1 始まり)
        self.assertIn(f"{PAGE}:{start + 1}: 自動では直せない", r.stdout)

    def test_fix_keeps_crlf_line_endings(self):
        ja = _page(BASH_JA.replace("oc get vm", "oc get  vm")).replace("\n", "\r\n")
        with tempfile.TemporaryDirectory() as tmp:
            self._tree(tmp, _page(BASH_EN), "")
            with open(os.path.join(tmp, PAGE), "w", encoding="utf-8", newline="") as fh:
                fh.write(ja)
            r = self._run(tmp, "--fix")
            with open(os.path.join(tmp, PAGE), encoding="utf-8", newline="") as fh:
                after = fh.read()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(after, _page(BASH_JA).replace("\n", "\r\n"))

    def test_fix_keeps_mixed_line_endings(self):
        """LF と CRLF が混ざったページでは、直したブロック以外の行を変えない。"""
        bad = BASH_JA.replace("oc get vm", "oc get  vm")
        ja = _page("本文。\r\n2 行目。", bad.replace("\n", "\r\n"))
        with tempfile.TemporaryDirectory() as tmp:
            self._tree(tmp, _page("Text.\nLine 2.", BASH_EN), "")
            with open(os.path.join(tmp, PAGE), "w", encoding="utf-8", newline="") as fh:
                fh.write(ja)
            r = self._run(tmp, "--fix")
            with open(os.path.join(tmp, PAGE), encoding="utf-8", newline="") as fh:
                after = fh.read()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(after, _page("本文。\r\n2 行目。", BASH_JA.replace("\n", "\r\n")))

    def test_block_count_mismatch_is_reported_and_not_fixed(self):
        ja = _page("----\nOpenShift 4.20\n----", BASH_JA)
        with tempfile.TemporaryDirectory() as tmp:
            self._tree(tmp, _page(BASH_EN), ja)
            r = self._run(tmp, "--fix")
            with open(os.path.join(tmp, PAGE), encoding="utf-8") as fh:
                after = fh.read()
        self.assertEqual(r.returncode, 1)
        self.assertIn("EN 1 / JA 2", r.stdout)
        self.assertEqual(after, ja)

    def test_absolute_path_uses_snapshot(self):
        ja = _page(BASH_JA.replace("oc get vm", "oc get  vm"))
        with tempfile.TemporaryDirectory() as tmp:
            self._tree(tmp, _page(BASH_EN), ja)
            r = self._run(tmp, os.path.join(os.path.realpath(tmp), PAGE))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("空白だけ違う", r.stdout)

    def test_missing_snapshot_is_not_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._tree(tmp, _page(BASH_EN), _page(BASH_JA))
            os.remove(os.path.join(tmp, SNAP))
            r = self._run(tmp)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("スナップショットがない", r.stdout)

    def test_report_shows_code_difference_not_header_order(self):
        ja = _page(".VM を作成する\n" + BASH_JA.replace(".VM を作成する\n", "")
                   .replace("oc get vm", "oc get  vm"))
        with tempfile.TemporaryDirectory() as tmp:
            self._tree(tmp, _page(BASH_EN), ja)
            r = self._run(tmp)
        self.assertIn("JA: oc get  vm", r.stdout)
        self.assertIn("EN: oc get vm", r.stdout)

    def test_missing_path_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            r1 = self._run(tmp, "modules/m/pages/typo.adoc")
            r2 = self._run(tmp)                      # modules がない
        self.assertNotEqual(r1.returncode, 0)
        self.assertIn("見つかりません", r1.stderr)
        self.assertNotEqual(r2.returncode, 0)

    def test_diff_option_prints_unified_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._tree(tmp, _page(BASH_EN),
                       _page(BASH_JA.replace("oc get vm", "oc get  vm")))
            r = self._run(tmp, "--diff")
        self.assertIn("-oc get  vm", r.stdout)
        self.assertIn("+oc get vm", r.stdout)

    def test_changed_checks_only_changed_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*a):
                subprocess.run(["git", *a], cwd=tmp, check=True, capture_output=True)
            git("init", "-q", "-b", "main")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "test")
            git("config", "commit.gpgsign", "false")
            self._tree(tmp, _page(BASH_EN), _page(BASH_JA.replace("oc get vm", "oc get  vm")))
            git("add", "-A")
            git("commit", "-q", "-m", "c")
            r0 = self._run(tmp, "--changed", "main")
            with open(os.path.join(tmp, PAGE), "a", encoding="utf-8") as fh:
                fh.write("\n追記。\n")
            r1 = self._run(tmp, "--changed", "main")
        self.assertEqual(r0.returncode, 0, r0.stdout)
        self.assertIn("変えたページはありません", r0.stdout)
        self.assertEqual(r1.returncode, 1, r1.stdout)
        self.assertIn(PAGE, r1.stdout)


if __name__ == "__main__":
    unittest.main()
