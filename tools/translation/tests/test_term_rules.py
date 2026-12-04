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
