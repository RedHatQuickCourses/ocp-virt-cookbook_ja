#!/usr/bin/env python3
"""二つの対応の合成 (SYNC-SPEC 5.6) のテスト。ケースは SYNC-TEST-SPEC 4.3 (CO)。

英語の旧版と新版の対応づけは実際に計算し、英日の照合の結果 (JaView) は
構造で直接与える。
"""

from __future__ import annotations

import os
import sys
import unittest

_TESTS = os.path.dirname(os.path.abspath(__file__))
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

from _align_helpers import blocks  # noqa: E402

from _lib.anchor_matching import (  # noqa: E402
    classify_unmatched_en_blocks_with_hosts,
    match_blocks,
)
from _lib.block_parser import generate_block_ids, parse_blocks  # noqa: E402
from _lib.composition import (  # noqa: E402
    SYNCED,
    JaRef,
    JaView,
    Merge,
    build_ja_view,
    compose,
)
from _lib.en_alignment import align_blocks  # noqa: E402
from _lib.sync_analysis import analyze_file  # noqa: E402


def P(t):
    return ("P", t)


def H2(t):
    return ("H2", t)


def C(title, body):
    return ("C", title, body)


def _refs(*texts):
    """JA ブロックを順に並べたときの JaRef (ブロックの間は空行 1 行)。

    ``texts`` の要素は文字列 (1 行) か行のリスト。None は訳なし。
    戻り値は旧インデックス → JaRef。
    """
    out = {}
    line = 1
    for i, t in enumerate(texts):
        if t is None:
            continue
        lines = tuple(t) if isinstance(t, list) else (t,)
        out[i] = JaRef(lines, line, line + len(lines) - 1, i)
        line += len(lines) + 1
    return out


def _compose(old, new, view):
    alignment = align_blocks(blocks(old), blocks(new))
    return alignment, compose(alignment, view)


class TestAnchorsAndMerges(unittest.TestCase):

    def test_co01_ja_only_anchor_moves(self):
        """CO-01: JA にだけあるアンカーが移動する"""
        refs = _refs("== S1 訳", "訳:a", "== S2 訳", "訳:b")
        view = JaView(refs=refs, anchors={1: ("[[q]]",)})
        _, comp = _compose(
            [H2("S1"), P("a"), H2("S2"), P("b")],
            [H2("S1"), H2("S2"), P("b"), P("a")], view,
        )
        self.assertEqual(comp.ja[3], refs[1])
        self.assertEqual(comp.anchors, {3: ("[[q]]",)})

    def test_co02_splittable_merge(self):
        """CO-02: 分割できる統合段落"""
        refs = {
            0: JaRef(("ja",), 1, 1, 0),
            1: JaRef(("jb",), 2, 2, 0),
            2: JaRef(("訳:c",), 4, 4, 1),
        }
        view = JaView(refs=refs, split=frozenset({1}))
        _, comp = _compose([P("a"), P("b"), P("c")], [P("b"), P("a"), P("c")], view)
        self.assertEqual(comp.ja[0].lines, ("jb",))
        self.assertEqual(comp.ja[1].lines, ("ja",))
        self.assertEqual(comp.holds, [])

    def _merge_view(self, n_old, others=None, states=None):
        """旧 0 (a) と旧 1 (b) が JA ブロック j に統合されている (分割できない)。"""
        merge = Merge(0, JaRef(("j1", "j2"), 1, 2, 0), (0, 1))
        refs = {i: JaRef((f"訳:{i}",), 2 * i + 2, 2 * i + 2, i) for i in range(2, n_old)}
        refs.update(others or {})
        return JaView(refs=refs, merges={0: merge, 1: merge}, states=states or {}), merge

    def test_co03_unsplittable_merge_unchanged(self):
        """CO-03: 分割できない統合段落、構成員はそのまま"""
        view, merge = self._merge_view(3)
        _, comp = _compose([P("a"), P("b"), P("c")], [P("x"), P("a"), P("b"), P("c")], view)
        self.assertEqual(comp.holds, [])
        self.assertEqual(comp.ja[1], merge.ja)
        self.assertEqual(comp.suppressed, {2})
        self.assertEqual([n for n, r in comp.ja.items() if r == merge.ja], [1])

    def test_co04_unsplittable_merge_moved_together(self):
        """CO-04: 分割できない統合段落、まとまりごと移動"""
        view, merge = self._merge_view(4)
        alignment, comp = _compose(
            [P("a"), P("b"), P("c"), P("d")], [P("c"), P("d"), P("a"), P("b")], view
        )
        self.assertTrue(alignment.pair_of_old(0).moved)
        self.assertTrue(alignment.pair_of_old(1).moved)
        self.assertEqual(comp.holds, [])
        self.assertEqual(comp.ja[2], merge.ja)
        self.assertEqual(comp.suppressed, {3})

    def test_co05_unsplittable_merge_reversed(self):
        """CO-05: 分割できない統合段落、順序が逆"""
        view, _ = self._merge_view(2)
        _, comp = _compose([P("a"), P("b")], [P("b"), P("a")], view)
        self.assertEqual([h.reason for h in comp.holds], ["order"])

    def test_co06_unsplittable_merge_member_changes(self):
        """CO-06: 分割できない統合段落、構成員の 1 つが変わる"""
        old = [P("a"), P("b"), P("c")]
        cases = [
            ([P("a"), P("c")], {}, "deleted"),
            ([P("a"), P("b2"), P("c")], {}, "edited"),
            ([P("a"), P("c"), P("b")], {}, "separated"),
            (old, {1: ("stale", None)}, "state"),
        ]
        for new, states, reason in cases:
            with self.subTest(reason=reason):
                view, merge = self._merge_view(3, states=states)
                _, comp = _compose(old, new, view)
                self.assertEqual([h.reason for h in comp.holds], [reason])
                self.assertNotIn(merge.ja, comp.ja.values())


class TestAmbiguous(unittest.TestCase):

    def _run(self, old, new, view, n_amb=1):
        alignment, comp = _compose(old, new, view)
        self.assertEqual(len(alignment.ambiguous), n_amb)
        return comp

    def test_co07_same_ja(self):
        """CO-07: 曖昧な候補、JA がすべて同じ"""
        comp = self._run([P("X"), P("X")], [P("X")], JaView(refs=_refs("訳:X", "訳:X")))
        self.assertEqual([(p.old, p.new) for p in comp.pairs], [(0, 0)])
        self.assertEqual(comp.deleted, [1])
        self.assertEqual(comp.reviews, [])

    def test_co08_different_ja(self):
        """CO-08: 曖昧な候補、JA の本文が異なる"""
        comp = self._run([P("X"), P("X")], [P("X")], JaView(refs=_refs("訳:X1", "訳:X2")))
        self.assertEqual(comp.pairs, [])
        self.assertEqual((comp.deleted, comp.added, comp.reviews), ([0, 1], [0], [0]))

    def test_co09_several_new_candidates(self):
        """CO-09: 曖昧な候補、新の候補が複数"""
        comp = self._run(
            [P("X"), P("X"), P("X")], [P("X"), P("X")],
            JaView(refs=_refs("訳:X1", "訳:X2", "訳:X3")),
        )
        self.assertEqual(comp.pairs, [])
        self.assertEqual(comp.reviews, [0, 1])

    def test_co10_anchor_on_one(self):
        """CO-10: 曖昧な候補、片方にだけ JA にだけあるアンカー"""
        view = JaView(refs=_refs("訳:X", "訳:X"), anchors={0: ("[[q]]",)})
        comp = self._run([P("X"), P("X")], [P("X")], view)
        self.assertEqual(comp.reviews, [0])

    def test_co11_states_equal_after_audit(self):
        """CO-11: 曖昧な候補、監査を反映した状態が同じなら組にする

        保存した状態が ``synced`` と ``stale`` でも監査で両方 ``stale`` に
        なる場合は、合成には ``stale`` と ``stale`` が渡る。監査を通した
        結果は :meth:`test_co11_through_audit` で確かめる。
        """
        stale = ("stale", None)
        view = JaView(refs=_refs("訳:X", "訳:X"), states={0: stale, 1: stale})
        comp = self._run([P("X"), P("X")], [P("X")], view)
        self.assertEqual([(p.old, p.new) for p in comp.pairs], [(0, 0)])
        self.assertEqual(comp.reviews, [])

    def test_co11_through_audit(self):
        """CO-11: 保存した状態 synced / stale を、監査を通して読む (analyze_file)"""
        x = "See https://example.com/docs for `KubeVirt`."
        old = f"{x}\n\n{x}\n"
        new = f"{x}\n"
        ja = "`KubeVirt` のドキュメントを参照。\n\n`KubeVirt` のドキュメントを参照。\n"
        entry = {"blocks": {
            "_root/prose/0": {"status": "synced"},
            "_root/prose/1": {"status": "stale"},
        }}
        fa = analyze_file("modules/m/pages/p.adoc", entry, old, new, ja)
        self.assertEqual(fa.alignment.ambiguous, [((0, 1), (0,))])
        self.assertEqual(fa.states, {0: ("stale", None), 1: ("stale", None)})
        self.assertEqual(fa.comp.reviews, [])
        self.assertEqual([(p.old, p.new) for p in fa.comp.pairs], [(0, 0)])
        self.assertEqual(fa.comp.deleted, [1])
        self.assertNotIn("REVIEW", [line.label for line in fa.lines])

    def test_co12_states_differ_after_audit(self):
        """CO-12: 曖昧な候補、監査の後も状態が異なる"""
        view = JaView(
            refs=_refs("訳:X", "訳:X"),
            states={0: SYNCED, 1: ("untranslated", "failed")},
        )
        comp = self._run([P("X"), P("X")], [P("X")], view)
        self.assertEqual(comp.reviews, [0])

    def test_co13_merge_membership_differs(self):
        """CO-13: 曖昧な候補、統合が異なる"""
        merge = Merge(0, JaRef(("訳:a", "訳:X"), 1, 2, 0), (0, 1))
        view = JaView(
            refs={2: JaRef(("訳:X",), 4, 4, 1), 3: JaRef(("訳:b",), 6, 6, 2)},
            merges={0: merge, 1: merge},
        )
        alignment, comp = _compose(
            [P("a"), P("X"), P("X"), P("b")], [P("a"), P("X"), P("b")], view
        )
        self.assertEqual([(list(o), list(n)) for o, n in alignment.ambiguous], [([1, 2], [1])])
        self.assertEqual(comp.reviews, [1])
        self.assertEqual([h.reason for h in comp.holds], ["deleted"])

    def test_co14_ambiguous_ja_not_passed_to_other_block(self):
        """CO-14: 曖昧な候補の旧 X の訳を Y に渡さない"""
        comp = self._run([P("X"), P("X")], [P("X"), P("Y")], JaView(refs=_refs("訳:X1", "訳:X2")))
        self.assertIn(1, comp.added)
        self.assertNotIn(1, comp.ja)
        self.assertNotIn(0, comp.ja)
        self.assertEqual(comp.reviews, [0])


class TestOutput(unittest.TestCase):

    def test_co15_ja_surplus_not_output(self):
        """CO-15: JA の余剰 (どの旧ブロックにも対応しない JA ブロック) は出力しない"""
        en = parse_blocks("Use the oc command.\n")
        ja = parse_blocks("oc コマンドを使います。\n\n余分な段落です。\n")
        generate_block_ids(en)
        generate_block_ids(ja)
        view = build_ja_view(en, ja)
        comp = compose(align_blocks(en, en), view)
        self.assertEqual(
            [r.lines for r in comp.ja.values()], [("oc コマンドを使います。",)]
        )

    def test_co16_translated_code_moves(self):
        """CO-16: 訳したコード例の移動"""
        code_ja = ["[source,bash]", ".訳したタイトル", "----", "# 訳したコメント", "B", "----"]
        refs = _refs("== S1 訳", code_ja, "== S2 訳", "訳:p")
        _, comp = _compose(
            [H2("S1"), C("t", ["# c", "B"]), H2("S2"), P("p")],
            [H2("S1"), H2("S2"), P("p"), C("t", ["# c", "B"])],
            JaView(refs=refs),
        )
        self.assertEqual(comp.ja[3].lines, tuple(code_ja))

    def test_co17_new_position(self):
        """CO-17: NEW の位置"""
        view = JaView(refs=_refs("訳:a", "訳:b"))  # 訳:a は L1、訳:b は L3
        cases = [
            ([P("x"), P("a"), P("b")], 0, "before ja: L1"),
            ([P("a"), P("x"), P("b")], 1, "after ja: L1"),
            ([P("b"), P("x"), P("a")], 1, "ja: mapping not available"),
        ]
        for new, n, expected in cases:
            with self.subTest(expected=expected):
                _, comp = _compose([P("a"), P("b")], new, view)
                self.assertEqual(comp.added, [n])
                self.assertEqual(comp.new_positions[n], expected)

    def test_co24_new_position_after_held_merge(self):
        """CO-24: 保留した統合の構成員の後の NEW は、統合先の JA の後"""
        en = "Use oc.\n\nThen continue.\n"
        ja = "oc を実行。\n次に進む。\n補足。\n"
        old, ja_blocks = parse_blocks(en), parse_blocks(ja)
        new = parse_blocks(en.replace("Then continue.", "Then wait.") + "\nNew.\n")
        for b in (old, ja_blocks, new):
            generate_block_ids(b)
        view = build_ja_view(old, ja_blocks)
        self.assertEqual(set(view.merges), {0, 1})
        comp = compose(align_blocks(old, new), view)
        self.assertEqual([h.reason for h in comp.holds], ["deleted"])
        self.assertEqual(comp.new_positions, {1: "after ja: L3", 2: "after ja: L3"})

    def test_co18_new_position_without_ja(self):
        """CO-18: NEW の位置、JA に対応のある組がない"""
        view = JaView(states={0: ("untranslated", "missing")})
        _, comp = _compose([P("a")], [P("a"), P("x")], view)
        self.assertEqual(comp.new_positions, {1: "ja: mapping not available"})


class TestBuildJaView(unittest.TestCase):
    """実際の AsciiDoc から JaView を作る (統合先ごとの分割の判断)。"""

    def _view(self, en_text, ja_text):
        en, ja = parse_blocks(en_text), parse_blocks(ja_text)
        generate_block_ids(en)
        generate_block_ids(ja)
        return build_ja_view(en, ja)

    def test_splittable_host(self):
        """統合先の構成員をすべて分割できれば、分割した部分を使う"""
        view = self._view(
            "Intro text.\n\n- item one\n",
            "Intro テキスト。\n- item 1\n",
        )
        self.assertEqual(view.merges, {})
        self.assertEqual(view.refs[0].lines, ("Intro テキスト。",))
        self.assertEqual((view.refs[1].lines, view.refs[1].start_line), (("- item 1",), 2))
        self.assertEqual(view.split, frozenset({1}))

    def test_partially_split_host_is_unsplittable(self):
        """一部の構成員しか分割できない統合先は、全体を分割できない統合にする (CO-22)"""
        # JA の 1 ブロックは英数字語 oc で EN の a と照合され、x1 と x2 は
        # どちらも a に統合済みになる。分割できるのは x1 と a だけ
        view = self._view(
            "First paragraph.\n\nUse the oc command.\n\nLast paragraph.\n",
            "最初の段落。\noc コマンドを使います。\n",
        )
        merge = view.merges.get(1)
        self.assertIsNotNone(merge)
        self.assertEqual(merge.members, (0, 1, 2))
        self.assertEqual(set(view.merges), {0, 1, 2})
        self.assertEqual(view.refs, {})

    def test_co25_consecutive_ja_only_anchors(self):
        """CO-25: 空行なしで続く JA にだけあるアンカーは、まとめて元の順で付く (9.29)"""
        view = self._view("== H\n", "[[a]]\n[[b]]\n== 訳\n")
        self.assertEqual(view.anchors, {0: ("[[a]]", "[[b]]")})
        view = self._view("== H\n", "[[a]]\n\n[[b]]\n== 訳\n")
        self.assertEqual(view.anchors, {0: ("[[b]]",)})

    def test_co23_split_host_differs_from_classify_host(self):
        """CO-23: 統合先の決定と分割で受け皿が異なれば、分割の受け皿を使う"""
        en = "Use oc.\n\nThen continue.\n\nRun virtctl.\n"
        ja = "oc を実行。\n次に進む。\n\nvirtctl を実行。\n説明。\n補足。\n"
        en_blocks, ja_blocks = parse_blocks(en), parse_blocks(ja)
        generate_block_ids(en_blocks)
        generate_block_ids(ja_blocks)
        matches = match_blocks(en_blocks, ja_blocks)
        self.assertEqual(matches, [(0, 0), (2, 1)])
        _, absorbed = classify_unmatched_en_blocks_with_hosts(en_blocks, ja_blocks, matches)
        self.assertEqual(absorbed, {1: 2})
        view = build_ja_view(en_blocks, ja_blocks)
        self.assertEqual(view.merges, {})
        self.assertEqual((view.refs[1].lines, view.refs[1].line_range()), (("次に進む。",), "L2"))
        self.assertEqual(view.refs[2].line_range(), "L4-6")

    def test_co26_code_block_is_not_a_split_host(self):
        """CO-26: コード例を、行数だけで統合段落の受け皿にしない"""
        en = "----\ncmd\n----\n\nNext.\n\nRun virtctl.\n"
        ja = "----\n# 補足\ncmd\n----\n\n次へ。\nvirtctl を実行。\n説明。\n"
        view = self._view(en, ja)
        self.assertEqual(view.refs[0].line_range(), "L1-4")
        self.assertEqual(view.refs[0].lines, ("----", "# 補足", "cmd", "----"))
        self.assertEqual(view.merges[1].members, (1, 2))

    def test_ja_only_anchor_attaches_to_group_head(self):
        """統合先の直前の JA にだけあるアンカーは、構成員の先頭に付く"""
        view = self._view(
            "== Title\n\nIntro text.\n\n- item one\n",
            "== タイトル\n\n[[t]]\nIntro テキスト。\n- item 1\n",
        )
        self.assertEqual(set(view.refs), {0, 1, 2})
        self.assertEqual(view.anchors, {1: ("[[t]]",)})


if __name__ == "__main__":
    unittest.main()
