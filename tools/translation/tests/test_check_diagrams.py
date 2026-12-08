#!/usr/bin/env python3
"""check-diagrams.py (罫線図のずれの検出) のテスト。"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "check_diagrams", os.path.join(_TOOL_ROOT, "check-diagrams.py"))
cd = importlib.util.module_from_spec(_spec)
sys.modules["check_diagrams"] = cd     # dataclass が自分のモジュールを引くため
_spec.loader.exec_module(cd)


def _page(diagram: str) -> str:
    # 図の 1 行目は 4 行目
    return f"= T\n\n....\n{diagram}\n....\n"


def _rows(box) -> list[tuple[int, str, int | None]]:
    return [(r.line, r.side, r.actual) for r in box.bad]


class TestBoxIssues(unittest.TestCase):
    def test_aligned_box(self):
        self.assertEqual(cd.box_issues(_page(
            "┌──────┐\n│ VM   │\n└──────┘")), [])

    def test_side_by_side_boxes(self):
        self.assertEqual(cd.box_issues(_page(
            "  ┌────┐   ┌────┐\n  │ A  ├──►│ B  │\n  └────┘   └────┘")), [])

    def test_line_one_column_too_wide(self):
        # upstream の ovs-bridge-troubleshooting.adoc と同じずれ
        [box] = cd.box_issues(_page("┌──────┐\n│ VM    │\n└──────┘"))
        self.assertEqual((box.line, box.right), (4, 8))
        self.assertEqual(_rows(box), [(5, "right", 9)])
        self.assertFalse(box.wide)

    def test_bottom_border_misaligned(self):
        [box] = cd.box_issues(_page("┌──────┐\n│ VM   │\n└───────┘"))
        self.assertEqual(_rows(box), [(6, "right", 9)])

    def test_japanese_inside_box(self):
        [box] = cd.box_issues(_page("┌──────┐\n│ 仮想マシン │\n└──────┘"))
        self.assertEqual(_rows(box), [(5, "right", 14)])
        self.assertTrue(box.wide)

    def test_second_column_of_wide_character_is_not_a_border(self):
        # 右端の桁が全角文字の 2 桁目に当たる行
        [box] = cd.box_issues(_page("┌────┐\n│ 名前 │\n│ 仮想 │\n└────┘"))
        self.assertEqual(_rows(box), [(5, "right", 8), (6, "right", 8)])

    def test_japanese_is_reported_even_when_widths_match(self):
        # 全角文字は 2 桁として数えると揃っているが、ブラウザでは崩れる
        self.assertEqual(cd.display_width("VM 名"), 5)
        [box] = cd.box_issues(_page("┌──────┐\n│ 名前 │\n└──────┘"))
        self.assertEqual(box.bad, [])
        self.assertTrue(box.wide)
        self.assertTrue(box.needs_fix)

    def test_japanese_after_the_right_border_is_fine(self):
        self.assertEqual(cd.box_issues(_page(
            "┌────┐\n│ VM │ ← 仮想マシン\n└────┘")), [])

    def test_row_with_trailing_arrow(self):
        # 右端の罫線の後ろに矢印やラベルが続く行も、罫線の桁で調べる
        # (vm-lifecycle-states.adoc の Migrating)
        self.assertEqual(cd.box_issues(_page(
            "┌────┐\n│ VM │──► Running\n└────┘")), [])
        [box] = cd.box_issues(_page(
            "┌───────┐\n│ Migrating │──► Running (new node)\n└───────┘"))
        self.assertEqual(_rows(box), [(5, "right", 13)])

    def test_stacked_boxes_are_checked_separately(self):
        # 空行なしで縦に並んだ、幅の違う枠
        self.assertEqual(cd.box_issues(_page(
            "┌──┐\n│A │\n└──┘\n┌──────┐\n│ B    │\n└──────┘")), [])

    def test_nested_boxes_and_tables(self):
        self.assertEqual(cd.box_issues(_page(
            "┌────────────┐\n"
            "│ Node       │\n"
            "│ ┌──┐ ┌──┐  │\n"
            "│ │A │ │B │  │\n"
            "│ └──┘ └──┘  │\n"
            "└────────────┘")), [])
        self.assertEqual(cd.box_issues(_page(
            "┌─────┬─────┐\n│ A   │ B   │\n├─────┼─────┤\n│ C   │ D   │\n└─────┴─────┘")), [])

    def test_left_border_shifted_by_the_box_before_it(self):
        [a, b] = cd.box_issues(_page(
            "┌────┐   ┌────┐\n│ A     │─►│ B  │\n└────┘   └────┘"))
        self.assertEqual(_rows(a), [(5, "right", 9)])
        # ずれた左端は近くの罫線から推定する (A の右端と B の左端のどちらか)
        self.assertEqual(b.left, 10)
        self.assertEqual([(r.line, r.side) for r in b.bad], [(5, "left")])

    def test_shapes_without_a_bottom_right_corner_are_not_boxes(self):
        # ループ状の矢印や、角だけの線
        self.assertEqual(cd.box_issues(_page(
            "┌────────┐\n│        │\n│        ▼\n│     ┌──────┐\n"
            "└────►│ B    │\n      └──────┘")), [])
        self.assertEqual(cd.box_issues(_page("┌──── a ────┐\n▼           ▼")), [])

    def test_tree_lines_are_not_boxes(self):
        self.assertEqual(cd.box_issues(_page(
            "VM\n├── Yes ──► Always\n└── No")), [])

    def test_outside_code_blocks_is_ignored(self):
        self.assertEqual(cd.box_issues(
            "= T\n\n┌──┐\n│ a │\n└──┘\n"), [])


class TestUpstream(unittest.TestCase):
    EN = _page("┌──────┐\n│ VM    │\n│ x    │\n└──────┘")

    def test_only_rows_misaligned_upstream_are_marked(self):
        # 1 行目は upstream と同じずれ、2 行目は翻訳で入ったずれ
        [box] = cd.box_issues(_page("┌──────┐\n│ VM    │\n│ xx     │\n└──────┘"))
        cd.mark_upstream([box], self.EN)
        self.assertEqual([r.upstream for r in box.bad], [True, False])
        self.assertTrue(box.needs_fix)

    def test_box_with_only_upstream_misalignment_needs_no_fix(self):
        [box] = cd.box_issues(self.EN)
        cd.mark_upstream([box], self.EN)
        self.assertFalse(box.needs_fix)

    def test_boxes_are_matched_by_border_even_if_blocks_differ(self):
        # 日本語側だけにコードブロックが 1 つ多い
        ja = "= T\n\n----\nextra\n----\n" + self.EN
        [box] = cd.box_issues(ja)
        cd.mark_upstream([box], self.EN)
        self.assertFalse(box.needs_fix)

    def test_upstream_text_accepts_absolute_and_subdirectory_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args: str) -> None:
                subprocess.run(["git", *args], cwd=tmp, check=True, capture_output=True)
            git("init", "-q")
            os.makedirs(os.path.join(tmp, "modules", "a"))
            path = os.path.join(tmp, "modules", "a", "p.adoc")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("upstream\n")
            git("add", ".")
            git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x")
            self.assertEqual(cd._upstream_text("HEAD", path), "upstream\n")
            old = os.getcwd()
            try:
                os.chdir(os.path.join(tmp, "modules"))
                self.assertEqual(cd._upstream_text("HEAD", "a/p.adoc"), "upstream\n")
            finally:
                os.chdir(old)


if __name__ == "__main__":
    unittest.main()
