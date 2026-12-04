#!/usr/bin/env python3
"""check-diagrams.py (罫線図の右端のずれ検出) のテスト。"""

from __future__ import annotations

import importlib.util
import os
import unittest

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "check_diagrams", os.path.join(_TOOL_ROOT, "check-diagrams.py"))
cd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cd)


def _page(diagram: str) -> str:
    return f"= T\n\n....\n{diagram}\n....\n"


class TestMisalignedBoxes(unittest.TestCase):
    def test_aligned_box(self):
        self.assertEqual(cd.misaligned_boxes(_page(
            "┌──────┐\n│ VM   │\n└──────┘")), [])

    def test_side_by_side_boxes(self):
        self.assertEqual(cd.misaligned_boxes(_page(
            "  ┌────┐   ┌────┐\n  │ A  ├──►│ B  │\n  └────┘   └────┘")), [])

    def test_line_one_column_too_wide(self):
        # upstream の ovs-bridge-troubleshooting.adoc と同じずれ
        self.assertEqual(cd.misaligned_boxes(_page(
            "┌──────┐\n│ VM    │\n└──────┘")), [(4, [8, 9, 8], False)])

    def test_japanese_inside_box(self):
        issues = cd.misaligned_boxes(_page(
            "┌──────┐\n│ 仮想マシン │\n└──────┘"))
        self.assertEqual(len(issues), 1)
        self.assertTrue(issues[0][2])

    def test_full_width_counts_two_columns(self):
        self.assertEqual(cd.display_width("VM 名"), 5)
        self.assertEqual(cd.misaligned_boxes(_page(
            "┌──────┐\n│ 名前 │\n└──────┘")), [])

    def test_tree_lines_are_not_boxes(self):
        self.assertEqual(cd.misaligned_boxes(_page(
            "VM\n├── Yes ──► Always\n└── No")), [])

    def test_outside_code_blocks_is_ignored(self):
        self.assertEqual(cd.misaligned_boxes(
            "= T\n\n│ a │\n│ bb │\n"), [])


if __name__ == "__main__":
    unittest.main()
