#!/usr/bin/env python3
"""用語の自動修正と検査、text 系コードブロックの訳の保持、nav.adoc の順序のテスト。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOL_ROOT not in sys.path:
    sys.path.insert(0, _TOOL_ROOT)


from .test_sync_e2e import EN, PAGE, _FakeAI, _Repos, _run_main  # noqa: E402
from .test_sync_e2e import JA_FULL as JA  # noqa: E402


def _load_sync_translate():
    spec = importlib.util.spec_from_file_location(
        "sync_translate", os.path.join(_TOOL_ROOT, "sync-translate.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


st = _load_sync_translate()


def _init(r: _Repos, en: str, ja: str) -> None:
    r.commit(r.up, {PAGE: en})
    r.commit(r.ja, {PAGE: ja})
    r.run_script("sync-init.py", PAGE)
    r.commit(r.ja, {}, "init manifest")


# 判断ツリー: JA は本文の一部を訳し、説明の行 (Use this ...) を訳に含めて省いている
TREE_EN = (
    "[source,text]\n----\n"
    "Does the VM need to run?\n"
    "├── Yes → runStrategy: Always\n"
    "│   Use this to park a VM during maintenance.\n"
    "└── No → runStrategy: Halted\n"
    "----\n"
)
TREE_JA = (
    "[source,text]\n----\n"
    "VM は常に稼働している必要がありますか? (メンテナンス中の停止にも使います)\n"
    "├── Yes → runStrategy: Always\n"
    "└── No → runStrategy: Halted\n"
    "----\n"
)


class TestKeepJaTextCode(unittest.TestCase):
    def test_kept_when_untranslated_lines_match_en(self):
        en, ja = TREE_EN.splitlines(), TREE_JA.splitlines()
        self.assertEqual(st._keep_ja_text_code(en, ja), ja)

    def test_not_kept_for_code_languages(self):
        en = TREE_EN.replace("[source,text]", "[source,bash]").splitlines()
        ja = TREE_JA.replace("[source,text]", "[source,bash]").splitlines()
        self.assertIsNone(st._keep_ja_text_code(en, ja))

    def test_not_kept_when_untranslated_line_differs(self):
        ja = TREE_JA.replace("runStrategy: Halted", "runStrategy: Manual").splitlines()
        self.assertIsNone(st._keep_ja_text_code(TREE_EN.splitlines(), ja))

    def test_not_kept_without_japanese(self):
        self.assertIsNone(st._keep_ja_text_code(TREE_EN.splitlines(), TREE_EN.splitlines()))

    def test_embedded_code_kept_only_when_asked(self):
        en = [". Decide:", "+"] + TREE_EN.splitlines()
        ja = [". 判断します:", "+"] + TREE_JA.splitlines()
        self.assertEqual(st._restore_embedded_code(en, ja, keep_text=True), ja)
        self.assertEqual(st._restore_embedded_code(en, ja), [ja[0]] + en[1:])


class TestKeepJaTextCodeInSync(unittest.TestCase):
    """同期のたびに、訳した判断ツリーやエージェントの出力が EN に戻らない。"""

    def _run(self, en_old: str, en_new: str, ja: str) -> tuple[str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, en_old, ja)
            r.commit(r.up, {PAGE: en_new})
            out = _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            return r.read(PAGE), out

    def test_synced_code_block_keeps_japanese_text(self):
        en_old = EN + "\n" + TREE_EN
        en_new = en_old.replace("Third paragraph", "Updated third paragraph")
        result, out = self._run(en_old, en_new, JA + "\n" + TREE_JA)
        self.assertIn(TREE_JA, result)
        self.assertIn("KEPT", out)

    def test_synced_list_item_keeps_japanese_text(self):
        en_old = EN + "\n. Decide:\n+\n" + TREE_EN
        en_new = en_old.replace("Third paragraph", "Updated third paragraph")
        result, out = self._run(en_old, en_new, JA + "\n. 判断します:\n+\n" + TREE_JA)
        self.assertIn(". 判断します:\n+\n" + TREE_JA, result)
        self.assertIn("KEPT", out)

    def test_changed_code_block_falls_back_to_en_with_warning(self):
        en_old = EN + "\n" + TREE_EN
        en_new = en_old.replace("runStrategy: Halted", "runStrategy: Manual")
        result, out = self._run(en_old, en_new, JA + "\n" + TREE_JA)
        self.assertIn("└── No → runStrategy: Manual", result)
        self.assertNotIn("VM は常に稼働", result)
        self.assertIn("Japanese text in the code block was replaced with EN", out)


class TestSyncNavOrder(unittest.TestCase):
    NAV_PATH = os.path.join("modules", "m", "nav.adoc")

    def _sync(self, up_nav: str, ja_nav: str) -> tuple[str, str, int]:
        cwd = os.getcwd()
        out = io.StringIO()
        stats = {"nav_synced": 0}
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                os.makedirs(os.path.dirname(self.NAV_PATH))
                with open(self.NAV_PATH, "w", encoding="utf-8") as fh:
                    fh.write(ja_nav)
                with mock.patch.object(st, "git_show", lambda ref, p: up_nav), \
                     mock.patch.object(st, "_call_ai", side_effect=AssertionError("AI call")), \
                     contextlib.redirect_stdout(out):
                    st._sync_nav(os.path.join("modules", "m"), "upstream/main",
                                 ("k", "m"), stats, [], False)
                with open(self.NAV_PATH, encoding="utf-8") as fh:
                    result = fh.read()
            finally:
                os.chdir(cwd)
        return result, out.getvalue(), stats["nav_synced"]

    UP = (
        "* xref:index.adoc[Agentic VM Management]\n"
        "** xref:vm-clone.adoc[]\n"
        "** xref:ai-vm-rebalance.adoc[]\n"
        "** xref:ai-skill-chaining.adoc[Skill Chaining]\n"
    )
    JA = (
        "* xref:index.adoc[AI エージェントによる VM 管理]\n"
        "** xref:ai-vm-rebalance.adoc[]\n"
        "** xref:vm-clone.adoc[]\n"
        "** xref:ai-skill-chaining.adoc[スキルの連携]\n"
    )

    def test_reordered_to_match_upstream(self):
        result, out, synced = self._sync(self.UP, self.JA)
        self.assertEqual(result, (
            "* xref:index.adoc[AI エージェントによる VM 管理]\n"
            "** xref:vm-clone.adoc[]\n"
            "** xref:ai-vm-rebalance.adoc[]\n"
            "** xref:ai-skill-chaining.adoc[スキルの連携]\n"
        ))
        self.assertIn("reordered to match upstream", out)
        self.assertEqual(synced, 1)

    def test_same_order_is_left_alone(self):
        ja = self.JA.replace(
            "** xref:ai-vm-rebalance.adoc[]\n** xref:vm-clone.adoc[]\n",
            "** xref:vm-clone.adoc[]\n** xref:ai-vm-rebalance.adoc[]\n",
        )
        result, out, synced = self._sync(self.UP, ja)
        self.assertEqual(result, ja)
        self.assertEqual((out, synced), ("", 0))

    def test_translated_non_xref_lines_are_kept(self):
        up = ".Agentic\n" + self.UP
        ja = ".AI エージェント\n" + self.JA
        result, _, _ = self._sync(up, ja)
        self.assertEqual(result, (
            ".AI エージェント\n"
            "* xref:index.adoc[AI エージェントによる VM 管理]\n"
            "** xref:vm-clone.adoc[]\n"
            "** xref:ai-vm-rebalance.adoc[]\n"
            "** xref:ai-skill-chaining.adoc[スキルの連携]\n"
        ))


if __name__ == "__main__":
    unittest.main()
