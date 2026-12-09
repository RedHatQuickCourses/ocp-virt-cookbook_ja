#!/usr/bin/env python3
"""版間の対応づけ (SYNC-SPEC 5.5) のテスト。ケースは SYNC-TEST-SPEC 4.1 (AL)。"""

from __future__ import annotations

import os
import random
import re
import sys
import unittest
from unittest import mock

_TESTS = os.path.dirname(os.path.abspath(__file__))
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

from _align_helpers import blocks, view  # noqa: E402

from _lib import en_alignment  # noqa: E402
from _lib.en_alignment import (  # noqa: E402
    EDITED,
    UNCHANGED,
    align_blocks,
    explicit_anchors,
    match_by_identifiers,
)

_KIND = {"U": (UNCHANGED, False), "E": (EDITED, False), "UM": (UNCHANGED, True), "EM": (EDITED, True)}
_RE_PAIR = re.compile(r"^(\d+)→(\d+) (UM|EM|U|E)$")


def P(t):
    return ("P", t)


def L(t, x=None):
    return ("L", t) if x is None else ("L", t, x)


def H2(t):
    return ("H2", t)


def H3(t):
    return ("H3", t)


def A(i):
    return ("A", i)


def C(title, body, anchor=None):
    return ("C", title, body) if anchor is None else ("C", title, body, anchor)


def N(t):
    return ("N", t)


def _align(old_tokens, new_tokens):
    return align_blocks(blocks(old_tokens), blocks(new_tokens))


class _Base(unittest.TestCase):

    def assertOneToOne(self, result):
        olds = [p.old for p in result.pairs]
        news = [p.new for p in result.pairs]
        self.assertEqual(len(olds), len(set(olds)), "old index paired twice")
        self.assertEqual(len(news), len(set(news)), "new index paired twice")

    def assertAlignment(self, result, *expected, ambiguous=None, steps=None):
        """期待結果を SYNC-TEST-SPEC 4.1 の表記で比べる。

        ``"o→n U"`` などの組、``"+n"`` (added)、``"-o"`` (deleted)。
        ``steps`` は ``{(o, n): 手順}``。
        """
        self.assertOneToOne(result)
        pairs, added, deleted = [], [], []
        for item in expected:
            if item.startswith("+"):
                added.append(int(item[1:]))
            elif item.startswith("-"):
                deleted.append(int(item[1:]))
            else:
                m = _RE_PAIR.match(item)
                assert m, item
                kind, moved = _KIND[m.group(3)]
                pairs.append((int(m.group(1)), int(m.group(2)), kind, moved))
        got = sorted((p.old, p.new, p.kind, p.moved) for p in result.pairs)
        self.assertEqual(got, sorted(pairs))
        self.assertEqual(result.added, sorted(added))
        self.assertEqual(result.deleted, sorted(deleted))
        got_amb = [(list(o), list(n)) for o, n in result.ambiguous]
        self.assertEqual(got_amb, ambiguous or [])
        for (o, n), step in (steps or {}).items():
            self.assertEqual(result.pair_of_old(o).step, step, f"step of {o}→{n}")
            self.assertEqual(result.pair_of_old(o).new, n)


class TestInsertDelete(_Base):

    def test_al01_insert_head(self):
        """AL-01: 先頭に挿入"""
        r = _align([P("a"), P("b"), P("c")], [P("x"), P("a"), P("b"), P("c")])
        self.assertAlignment(r, "+0", "0→1 U", "1→2 U", "2→3 U")

    def test_al02_insert_middle(self):
        """AL-02: 中央に挿入"""
        r = _align([P("a"), P("b"), P("c")], [P("a"), P("x"), P("b"), P("c")])
        self.assertAlignment(r, "0→0 U", "+1", "1→2 U", "2→3 U")

    def test_al03_insert_tail(self):
        """AL-03: 末尾に挿入"""
        r = _align([P("a"), P("b")], [P("a"), P("b"), P("x")])
        self.assertAlignment(r, "0→0 U", "1→1 U", "+2")

    def test_al04_delete_head(self):
        """AL-04: 先頭を削除 (A B → B)。旧 ID と新 ID を別々に返す"""
        r = _align([P("a"), P("b"), P("c")], [P("b"), P("c")])
        self.assertAlignment(r, "-0", "1→0 U", "2→1 U")
        v = view(r)
        self.assertEqual(v["old_ids"][0], "_root/prose/0")
        self.assertEqual(v["new_ids"][0], "_root/prose/0")
        self.assertEqual(r.old_id(r.pair_of_new(0).old), "_root/prose/1")

    def test_al05_delete_middle(self):
        """AL-05: 中央を削除"""
        r = _align([P("a"), P("b"), P("c")], [P("a"), P("c")])
        self.assertAlignment(r, "0→0 U", "-1", "2→1 U")

    def test_al06_delete_tail(self):
        """AL-06: 末尾を削除"""
        r = _align([P("a"), P("b"), P("c")], [P("a"), P("b")])
        self.assertAlignment(r, "0→0 U", "1→1 U", "-2")

    def test_al07_edit_next_to_insert(self):
        """AL-07: 編集と挿入が隣り合う (受け入れ条件 1 の縮小版)"""
        old = [H2("Topics")] + [L(f"i{i}", f"t{i}") for i in range(15)]
        new = [H2("Topics")] + [L(f"i{i}", f"t{i}") for i in range(7)]
        new += [L("i7x", "t7"), L("new", "n")]
        new += [L(f"i{i}", f"t{i}") for i in range(8, 15)]
        r = _align(old, new)
        expected = ["0→0 U"] + [f"{i}→{i} U" for i in range(1, 8)]
        expected += ["8→8 E", "+9"] + [f"{o}→{o + 1} U" for o in range(9, 16)]
        self.assertAlignment(r, *expected, steps={(8, 8): 3})


class TestSkeleton(_Base):

    def test_al08_edit_tail(self):
        """AL-08: 末尾のブロックだけ編集 (右端は番兵)"""
        r = _align([P("a"), P("b"), P("c")], [P("a"), P("b"), P("c2")])
        self.assertAlignment(r, "0→0 U", "1→1 U", "2→2 E", steps={(2, 2): 6})

    def test_al09_empty_skeleton(self):
        """AL-09: 骨格が空"""
        r = _align([P("a")], [P("a2")])
        v = view(r)
        self.assertEqual(v["skeleton"], [])
        self.assertEqual(v["intervals"], [(0, 1, 0, 1)])
        self.assertAlignment(r, "0→0 E", steps={(0, 0): 6})

    def test_al10_adjacent_swap(self):
        """AL-10: 隣り合う入れ替え"""
        r = _align([P("a"), P("b")], [P("b"), P("a")])
        self.assertEqual(r.skeleton, [(1, 0)])
        self.assertAlignment(r, "1→0 U", "0→1 UM")

    def test_al11_lexicographic_skeleton(self):
        """AL-11: 骨格の選び方 (A B C D → B D C A)"""
        r = _align([P("a"), P("b"), P("c"), P("d")], [P("b"), P("d"), P("c"), P("a")])
        self.assertEqual(r.skeleton, [(1, 0), (3, 1)])
        self.assertAlignment(r, "1→0 U", "3→1 U", "0→3 UM", "2→2 UM")

    def test_al12_move_across_sections(self):
        """AL-12: セクションをまたぐ移動"""
        r = _align(
            [H2("A"), P("p1"), P("p2"), H2("B"), P("p3")],
            [H2("A"), P("p1"), H2("B"), P("p3"), P("p2")],
        )
        self.assertAlignment(r, "0→0 U", "1→1 U", "2→4 UM", "3→2 U", "4→3 U")

    def test_al13_type_change(self):
        """AL-13: 種別の変更"""
        r = _align([P("Use x.")], [N("Use x.")])
        self.assertAlignment(r, "-0", "+0")


class TestSections(_Base):

    def test_al14_rename_and_edit(self):
        """AL-14: 見出しの変更と本文の編集"""
        r = _align(
            [H2("Old"), P("p1"), P("p2"), P("p3")],
            [H2("New"), P("p1"), P("p2"), P("p3b")],
        )
        self.assertEqual(r.sections, {-1: -1, 0: 0})
        self.assertAlignment(
            r, "0→0 E", "1→1 U", "2→2 U", "3→3 E", steps={(0, 0): 4, (3, 3): 6}
        )

    def test_al15_rename_all_children_edited(self):
        """AL-15: 子がすべて編集された見出しの変更"""
        r = _align([H2("Old"), P("p1"), P("p2")], [H2("New"), P("q1"), P("q2")])
        self.assertEqual(r.sections, {-1: -1})
        self.assertAlignment(r, "-0", "-1", "-2", "+0", "+1", "+2")

    def test_al16_anchor_and_children_disagree(self):
        """AL-16: 明示アンカーと子のまとまりが別の相手を示す"""
        r = _align(
            [A("a"), H2("X"), P("c1"), P("c2"), H2("Y"), P("c3")],
            [A("a"), H2("X2"), P("c3"), H2("Y2"), P("c1"), P("c2")],
        )
        self.assertEqual(r.skeleton, [(0, 0), (2, 4), (3, 5)])
        self.assertEqual(r.sections, {-1: -1})
        self.assertAlignment(
            r, "0→0 U", "2→4 U", "3→5 U", "5→2 UM", "-1", "-4", "+1", "+3"
        )

    def test_al34_section_by_one_identifier_child(self):
        """AL-34: 識別子による子 1 件でセクションが対応する"""
        r = _align([H2("Old"), L("x", "r"), P("p")], [H2("New"), L("x2", "r"), P("q")])
        self.assertEqual(r.sections, {-1: -1, 0: 0})
        self.assertAlignment(
            r, "0→0 E", "1→1 E", "2→2 E", steps={(1, 1): 3, (0, 0): 4, (2, 2): 6}
        )

    def test_al35_direct_children_only(self):
        """AL-35: 子は直接の子だけを数える"""
        r = _align(
            [H2("A"), H3("B"), P("p1"), P("p2")],
            [H2("A2"), H3("B"), P("p1"), P("p2")],
        )
        self.assertEqual(r.sections, {-1: -1, 1: 1})
        self.assertAlignment(r, "1→1 U", "2→2 U", "3→3 U", "-0", "+0")

    def test_al36_different_anchors_never_correspond(self):
        """AL-36: 明示アンカーが異なる見出しは、子のまとまりがあっても対応しない"""
        r = _align(
            [A("a"), H2("X"), P("c1"), P("c2")],
            [A("b"), H2("X2"), P("c1"), P("c2")],
        )
        self.assertEqual(r.sections, {-1: -1})
        self.assertAlignment(r, "-0", "-1", "+0", "+1", "2→2 U", "3→3 U")

    def test_al39_same_heading_in_different_parents(self):
        """AL-39: 同じテキストの見出しが別々の親セクションにあり、子は一意なコード例 1 つ (手順 4d)"""
        tokens = [
            H2("M3"), P("m3"), H3("Connect"), C("t", "virtctl ssh"),
            H2("M6"), P("m6"), H3("Connect"), C("t", "ssh ip"),
        ]
        r = _align(tokens, tokens)
        self.assertEqual(r.sections, {-1: -1, 0: 0, 2: 2, 4: 4, 6: 6})
        self.assertAlignment(r, *[f"{i}→{i} U" for i in range(8)], steps={(2, 2): 4, (6, 6): 4})

    def test_al40_same_heading_twice_in_one_interval(self):
        """AL-40: 同じ区間・同じ親セクションに同じテキストの見出しが 2 つ"""
        tokens = [P("u1"), H3("V"), P("X"), H3("V"), P("X"), P("u2")]
        r = _align(tokens, tokens)
        self.assertEqual(r.sections, {-1: -1, 1: 1, 3: 3})
        self.assertAlignment(
            r, *[f"{i}→{i} U" for i in range(6)],
            steps={(1, 1): 4, (3, 3): 4, (2, 2): 5, (4, 4): 5},
        )

    def test_al42_same_headings_without_unique_blocks(self):
        """AL-42: 一意なブロックがない区間の同じテキストの見出し (手順 4d の順の組)"""
        tokens = [H2("X"), P("p"), H2("X"), P("p")]
        r = _align(tokens, tokens)
        self.assertEqual(r.sections, {-1: -1, 0: 0, 2: 2})
        self.assertAlignment(
            r, *[f"{i}→{i} U" for i in range(4)],
            steps={(0, 0): 4, (2, 2): 4, (1, 1): 5, (3, 3): 5},
        )

    def test_al44_step3_conflict_heading_paired_by_anchor(self):
        """AL-44: 手順 3 で競合した見出しを手順 4a で対応づける"""
        r = en_alignment.align_texts(
            "== Old [[a]] xref:x[]\n",
            "== N1 [[a]]\n\n== N2 xref:x[]\n",
        )
        self.assertEqual(r.sections, {-1: -1, 0: 0})
        self.assertAlignment(r, "0→0 E", "+1", steps={(0, 0): 4})

    def test_heading_anchor_sources(self):
        """見出しの明示アンカー: 直前のブロック、なければ行の中の最初の [[id]]"""
        bl = blocks([A("a"), H2("X [[b]]"), H2("Y [[c]] [[d]]"), P("p")])
        self.assertEqual(explicit_anchors(bl), ["a", "a", "c", None])


class TestDuplicates(_Base):

    def test_al17_equal_counts_no_neighbours(self):
        """AL-17: 重複キー、同数で隣に根拠なし"""
        r = _align([P("E"), P("E")], [P("E"), P("E")])
        self.assertAlignment(r, "0→0 U", "1→1 U", steps={(0, 0): 5, (1, 1): 5})

    def test_al18_neighbour_evidence(self):
        """AL-18: 重複キー、隣の組を優先 (X A X B → X B′ X A′)"""
        r = _align(
            [P("X"), L("a", "ra"), P("X"), L("b", "rb")],
            [P("X"), L("b2", "rb"), P("X"), L("a2", "ra")],
        )
        self.assertAlignment(
            r, "1→3 E", "3→1 E", "0→2 U", "2→0 U",
            steps={(1, 3): 3, (3, 1): 3, (0, 2): 5, (2, 0): 5},
        )

    def test_al19_one_sided_evidence_rejected(self):
        """AL-19: 片側だけ一意な根拠は採用しない"""
        r = _align(
            [P("h"), P("X"), L("a", "ra"), P("X"), L("b", "rb")],
            [P("h"), P("X"), L("b2", "rb"), P("X"), L("a2", "ra")],
        )
        self.assertAlignment(r, "0→0 U", "2→4 E", "4→2 E", ambiguous=[([1, 3], [1, 3])])

    def test_al20_undecidable(self):
        """AL-20: 重複キー、決まらない"""
        r = _align([P("X"), P("X")], [P("X")])
        self.assertAlignment(r, ambiguous=[([0, 1], [0])])

    def test_al21_ambiguous_not_used_in_step6(self):
        """AL-21: 曖昧な候補を手順 6 に使わない"""
        r = _align([P("X"), P("X")], [P("X"), P("Y")])
        self.assertAlignment(r, "+1", ambiguous=[([0, 1], [0])])

    def test_al22_one_sided_duplicate_goes_to_step6(self):
        """AL-22: 片側にしか残っていない重複キーは曖昧にしない"""
        r = _align([P("h"), P("X"), P("t"), P("X")], [P("h"), P("Y"), P("t")])
        self.assertEqual(r.skeleton, [(0, 0), (2, 2)])
        self.assertAlignment(r, "0→0 U", "2→2 U", "1→1 E", "-3", steps={(1, 1): 6})

    def test_al29_same_heading_twice_all_edited(self):
        """AL-29: 同名の見出しが 2 つ、配下がすべて編集"""
        r = _align(
            [H2("Setup"), P("p1"), H2("Setup"), P("p2")],
            [H2("Setup"), P("q1"), H2("Setup"), P("q2")],
        )
        self.assertAlignment(r, "-0", "-1", "-2", "-3", "+0", "+1", "+2", "+3")


class TestIdentifiers(_Base):

    def test_al43_unterminated_code_block(self):
        """AL-43: 閉じていないコードブロックは、閉じた空のコード例と組にならない"""
        r = en_alignment.align_texts("p\n\n----\ncmdA\n", "----\n----\n\np\n")
        self.assertEqual(r.old_blocks[1].block_type, "code_block")
        self.assertEqual(r.new_blocks[0].block_type, "code_block")
        self.assertAlignment(r, "0→1 U", "-1", "+0")
        # 本体が 0 行のものと空行 1 行のものも区別する
        r = en_alignment.align_texts("p\n\n----\n----\n", "----\n\n----\n\np\n")
        self.assertEqual(r.new_blocks[0].block_type, "code_block")
        self.assertAlignment(r, "0→1 U", "-1", "+0")

    def test_al23_identifier_conflict(self):
        """AL-23: 識別子の競合"""
        r = _align([C("t1", "P", "a")], [C("t2", "Q", "a"), C("t3", "P")])
        self.assertAlignment(r, "-0", "+0", "+1")
        self.assertEqual(sorted(r.excluded_old), [0])
        self.assertEqual(sorted(r.excluded_new), [0, 1])

    def test_al24_identifier_unique_within_section(self):
        """AL-24: ページ全体では一意でない識別子をセクションの中で使う"""
        r = _align(
            [H2("Pre"), L("x1", "f"), L("z1"), H2("Rel"), L("y1", "f")],
            [H2("Pre"), L("x2", "f"), L("z2"), H2("Rel"), L("y2", "f")],
        )
        self.assertEqual(r.sections, {-1: -1, 0: 0, 3: 3})
        self.assertAlignment(
            r, "0→0 U", "3→3 U", "1→1 E", "2→2 E", "4→4 E",
            steps={(1, 1): 6, (2, 2): 6, (4, 4): 6},
        )

    def test_al25_shared_identifier_matcher(self):
        """AL-25: 識別子の照合の競合 (識別子の集合を直接与える)"""
        accepted, ex_old, ex_new = match_by_identifiers(
            {1: {"α", "β"}, 2: {"γ"}},
            {1: {"α"}, 2: {"β"}, 3: {"γ"}},
        )
        self.assertEqual(accepted, [(2, 3)])
        self.assertEqual(ex_old, {1})
        self.assertEqual(ex_new, {1, 2})

    def test_al26_one_to_one_per_type(self):
        """AL-26: 手順 6b は種別ごと"""
        r = _align([P("h"), P("a"), L("x"), P("t")], [P("h"), P("a2"), L("x2"), P("t")])
        self.assertAlignment(r, "0→0 U", "3→3 U", "1→1 E", "2→2 E")

    def test_al27_different_refs_not_paired(self):
        """AL-27: 参照が異なる 1 対 1 は組にしない"""
        r = _align([L("a", "x")], [L("a", "y")])
        self.assertAlignment(r, "-0", "+0")

    def test_al28_consecutive_edits_without_refs(self):
        """AL-28: 参照のない段落が連続して複数編集される"""
        r = _align([P("a"), P("b")], [P("a2"), P("b2")])
        self.assertAlignment(r, "-0", "-1", "+0", "+1")

    def test_al30_edit_and_move_across_skeleton(self):
        """AL-30: 編集して骨格の反対側へ移動"""
        r = _align(
            [L("a", "ra"), L("b"), L("c"), P("p")],
            [L("b"), L("c"), P("p"), L("a2", "ra")],
        )
        self.assertEqual(r.skeleton, [(1, 0), (2, 1), (3, 2)])
        self.assertAlignment(r, "1→0 U", "2→1 U", "3→2 U", "0→3 EM", steps={(0, 3): 3})
        self.assertEqual(r.old_id(0), "_root/list_item/0")
        self.assertEqual(r.new_id(3), "_root/list_item/2")

    def test_al31_code_comment_change(self):
        """AL-31: コードのコメントだけが変わる"""
        r = _align(
            [P("h"), C("t", ["cmd", "# c1"]), P("z")],
            [P("h"), C("t", ["cmd", "# c2"]), P("z")],
        )
        self.assertAlignment(r, "0→0 U", "2→2 U", "1→1 E", steps={(1, 1): 6})

    def test_al32_code_title_change(self):
        """AL-32: コードのタイトルだけが変わる"""
        r = _align([C("t1", "B")], [C("t2", "B")])
        self.assertAlignment(r, "0→0 E", steps={(0, 0): 3})

    def test_al33_hash_collision(self):
        """AL-33: ハッシュの衝突 (一致は本文の比較で決める)"""
        with mock.patch.object(en_alignment, "compute_block_hash", lambda lines: "0" * 16):
            r = _align([P("a"), P("b")], [P("b"), P("a")])
        self.assertEqual(r.skeleton, [(1, 0)])
        self.assertAlignment(r, "1→0 U", "0→1 UM")


class TestInvariants(_Base):

    def test_al37_steps_5_6_never_moved(self):
        """AL-37: 手順 5-6 の組は moved にならない"""
        cases = [
            ([P("a"), P("b"), P("c")], [P("a"), P("b"), P("c2")]),
            ([P("E"), P("E")], [P("E"), P("E")]),
            (
                [H2("Pre"), L("x1", "f"), L("z1"), H2("Rel"), L("y1", "f")],
                [H2("Pre"), L("x2", "f"), L("z2"), H2("Rel"), L("y2", "f")],
            ),
        ]
        for old, new in cases:
            r = _align(old, new)
            late = [p for p in r.pairs if p.step in (5, 6)]
            self.assertTrue(late)
            self.assertFalse(any(p.moved for p in late))

    def test_al41_identical_pages_unchanged(self):
        """AL-41: 内容が同じなら変化なし (現在の originals/ と modules/ の全ファイル)"""
        tool_root = os.path.dirname(_TESTS)
        repo_root = os.path.dirname(os.path.dirname(tool_root))
        paths = []
        for base in (os.path.join(tool_root, "originals", "modules"),
                     os.path.join(repo_root, "modules")):
            for dirpath, _, files in os.walk(base):
                paths += [os.path.join(dirpath, f) for f in files if f.endswith(".adoc")]
        self.assertGreater(len(paths), 100)
        for path in sorted(paths):
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            r = en_alignment.align_texts(text, text)
            with self.subTest(path=os.path.relpath(path, repo_root)):
                self.assertEqual((r.added, r.deleted, r.ambiguous), ([], [], []))
                self.assertTrue(all(p.kind == UNCHANGED and not p.moved for p in r.pairs))
                self.assertEqual(len(r.pairs), len(r.old_blocks))

    def test_al38_one_to_one_property(self):
        """AL-38: 1 対 1 の不変条件 (性質テスト)"""
        rng = random.Random(20261209)

        def rand_token():
            k = rng.choice("PPPLLHHCNA")
            if k == "P":
                return P(rng.choice(["X", "Y", "a", "b", "c", "d", "Expected output:"]))
            if k == "L":
                return L(rng.choice(["i", "j", "k"]), rng.choice([None, "r1", "r2", "r3"]))
            if k == "H":
                return rng.choice([H2, H3])(rng.choice(["Setup", "Usage", "Notes"]))
            if k == "C":
                return C(rng.choice(["t1", "t2"]), rng.choice(["B", "Q", ["cmd", "# c"]]),
                         rng.choice([None, None, "c1", "c2"]))
            if k == "N":
                return N(rng.choice(["n1", "n2"]))
            return A(rng.choice(["s1", "s2", "s3"]))

        def mutate(tokens):
            out = list(tokens)
            for _ in range(rng.randint(1, 4)):
                op = rng.choice(["insert", "delete", "swap", "edit"])
                if op == "insert" or not out:
                    out.insert(rng.randint(0, len(out)), rand_token())
                elif op == "delete":
                    out.pop(rng.randrange(len(out)))
                elif op == "swap" and len(out) > 1:
                    i, j = rng.sample(range(len(out)), 2)
                    out[i], out[j] = out[j], out[i]
                else:
                    out[rng.randrange(len(out))] = rand_token()
            return out

        def norm(b):
            return "\n".join(line.rstrip() for line in b.lines)

        for trial in range(400):
            old_tokens = [rand_token() for _ in range(rng.randint(0, 14))]
            new_tokens = mutate(old_tokens)
            ob, nb = blocks(old_tokens), blocks(new_tokens)
            r = align_blocks(ob, nb)
            with self.subTest(trial=trial):
                self.assertOneToOne(r)
                amb_old = {o for os_, _ in r.ambiguous for o in os_}
                amb_new = {n for _, ns in r.ambiguous for n in ns}
                paired_old = {p.old for p in r.pairs}
                paired_new = {p.new for p in r.pairs}
                # 組・削除・曖昧が旧を、組・追加・曖昧が新を、重なりなく覆う
                self.assertEqual(
                    sorted(paired_old | set(r.deleted) | amb_old), list(range(len(ob)))
                )
                self.assertEqual(
                    len(paired_old) + len(r.deleted) + len(amb_old), len(ob)
                )
                self.assertEqual(
                    sorted(paired_new | set(r.added) | amb_new), list(range(len(nb)))
                )
                self.assertEqual(
                    len(paired_new) + len(r.added) + len(amb_new), len(nb)
                )
                oa, na = explicit_anchors(ob), explicit_anchors(nb)
                for p in r.pairs:
                    self.assertEqual(ob[p.old].block_type, nb[p.new].block_type)
                    same = norm(ob[p.old]) == norm(nb[p.new])
                    self.assertEqual(p.kind == UNCHANGED, same)
                    if oa[p.old] is not None and na[p.new] is not None:
                        self.assertEqual(oa[p.old], na[p.new])
                    if p.step in (5, 6):
                        self.assertFalse(p.moved)
                # 見出しの組とセクションの対応が一致する
                heading_pairs = {
                    (p.old, p.new) for p in r.pairs
                    if ob[p.old].block_type == "section_header"
                }
                self.assertEqual(
                    heading_pairs,
                    {(so, sn) for so, sn in r.sections.items() if so != -1},
                )


if __name__ == "__main__":
    unittest.main()
