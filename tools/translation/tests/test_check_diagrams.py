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
        # 行の罫線を、その行にかかる枠の左右の桁と順番に突き合わせる
        # (A の右端を B の左端と取り違えない。B の右端も調べる)
        self.assertEqual((b.left, b.right), (10, 15))
        self.assertEqual(_rows(b), [(5, "left", 12), (5, "right", 17)])

    def test_box_shifted_far_or_with_its_bottom(self):
        # 左端が 6 桁より大きくずれた枠
        [a, b] = cd.box_issues(_page(
            "┌────┐  ┌────┐\n│ Terminating │──►│ B  │\n└────┘  └────┘"))
        self.assertEqual(_rows(a), [(5, "right", 15)])
        self.assertEqual(_rows(b), [(5, "left", 19), (5, "right", 24)])
        # 下端ごとずれた枠 (vm-lifecycle-states.adoc の Paused)
        [b] = cd.box_issues(_page(
            "┌────┐   ┌────┐\n│ A  │──►│ Paused │\n└────┘  └────┘"))
        self.assertEqual(_rows(b), [(5, "right", 19), (6, "left", 9), (6, "right", 14)])

    def test_table_divider_moved_to_the_outer_edge(self):
        # 上端の ┬ の桁を仕切りとして突き合わせる
        [box] = cd.box_issues(_page("┌──┬──┐\n│abcde│ x│\n└──┴──┘"))
        self.assertEqual(_rows(box), [(5, "divider", 7), (5, "right", 10)])
        self.assertEqual(cd.box_issues(_page("┌──┬──┐\n│ab│ x│\n├──┼──┤\n│  ▼  │\n└──┴──┘")), [])

    def test_row_without_left_border_in_a_wide_box(self):
        width = 20
        [box] = cd.box_issues(_page(
            "┌" + "─" * width + "┐\n" + " " * (width + 1) + "│\n└" + "─" * width + "┘"))
        self.assertEqual(_rows(box), [(5, "left", None)])

    def test_open_shape_does_not_borrow_the_next_box_bottom(self):
        self.assertEqual(cd.box_issues(_page("┌──┐   ┌──┐\n│  │   ▼  ▼\n└──┘")), [])

    def test_tall_box(self):
        body = ["│ x    │"] * 70
        body[40] = "│ x     │"
        [box] = cd.box_issues(_page("┌──────┐\n" + "\n".join(body) + "\n└──────┘"))
        self.assertEqual(_rows(box), [(45, "right", 9)])

    def test_combining_marks_have_no_width(self):
        self.assertEqual(cd.box_issues(_page("┌──────┐\n│ cafe\u0301 │\n└──────┘")), [])
        self.assertEqual(cd.box_issues(_page("┌──────┐\n│ caf\u00e9 │\n└──────┘")), [])

    def test_tabs_are_expanded(self):
        # サイトの CSS は tab-size: 4
        [box] = cd.box_issues(_page("┌─┐\n│\t│\n└─┘"))
        self.assertEqual(_rows(box), [(5, "right", 5)])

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

    def test_full_width_characters_are_compared_per_row(self):
        en = _page("┌────────┐\n│ ✅ ok  │\n│ x      │\n└────────┘")
        [box] = cd.box_issues(en)
        cd.mark_upstream([box], en)
        self.assertFalse(box.needs_fix)
        # 翻訳で別の行に全角文字が増えたものは、upstream のものとみなさない
        [box] = cd.box_issues(_page("┌────────┐\n│ ✅ ok  │\n│ 名前   │\n└────────┘"))
        cd.mark_upstream([box], en)
        self.assertEqual(box.upstream_wide, {1})
        self.assertTrue(box.needs_fix)
        # どの行を直すかが分かるように、行ごとに表示する
        self.assertIn("5 行、upstream にもあり, 6 行", cd.format_box(box))

    def test_ambiguous_correspondence_is_not_exempted(self):
        # 英語には同じ上端の枠が 2 つ (1 つ目だけずれている)。日本語では 1 つ目が
        # なく、2 つ目に同じずれが入った: 対応が分からないので直す対象にする
        en = self.EN + _page("┌──────┐\n│ VM   │\n│ x    │\n└──────┘")
        ja = _page("┌──────┐\n│ VM    │\n│ x    │\n└──────┘")
        boxes = cd.find_boxes(ja)
        cd.mark_upstream(boxes, en)
        self.assertTrue(boxes[0].needs_fix)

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

            def run(*args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, os.path.join(_TOOL_ROOT, "check-diagrams.py"), *args],
                    cwd=tmp, capture_output=True, text=True)
            # 存在しない参照とパスは、比較や検査をせずにエラーにする
            r = run("--upstream-ref", "no-such-ref", "modules")
            self.assertEqual(r.returncode, 2)
            self.assertIn("no-such-ref", r.stderr)
            self.assertEqual(run("--upstream-ref", "HEAD", "modules/typo").returncode, 2)
            # 対象のファイルがなくても参照は確かめる
            os.makedirs(os.path.join(tmp, "empty"))
            self.assertEqual(run("--upstream-ref", "no-such-ref", "empty").returncode, 2)
            self.assertEqual(run("--upstream-ref", "HEAD", "modules").returncode, 0)


if __name__ == "__main__":
    unittest.main()
