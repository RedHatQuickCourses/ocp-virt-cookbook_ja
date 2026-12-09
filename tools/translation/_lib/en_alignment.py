"""版間の対応づけ (スナップショット ↔ upstream の英語ブロック)。

SYNC-SPEC.md 5.5 の実装。旧 (スナップショット) と新 (upstream の対象版) の
英語ブロックを、ID ではなく内容で 1 対 1 に対応づける。副作用を持たない
(ファイルやマニフェストを読み書きしない)。

手順:
    1. 完全一致のキー (種別, 正規化した全行)
    2. 一意な完全一致の組と、その最長増加部分列 (骨格)。骨格に入らない組は moved
    3. ページ全体で一意な識別子 (参照、明示アンカー、コード本体) による組
    4. セクションの対応 (見出しの組はセクションの対応と一致させる)
    5. 重複する完全一致 (区間 × 対応するセクションの中)
    6. 変更されたブロックの組 (識別子の一致、種別ごとの 1 対 1 の位置)
    7. 残りは deleted / added
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass, field

from .anchor_matching import block_refs
from .block_parser import Block, compute_block_hash, generate_block_ids, parse_blocks

UNCHANGED = "unchanged"
EDITED = "edited"

ROOT = -1  # 仮想のルートセクション

_RE_HEADING = re.compile(r"^(={2,5})\s")
_RE_INLINE_ANCHOR = re.compile(r"\[\[([^\]]+)\]\]")
_RE_BRACKET_ANCHOR = re.compile(r"^\[\[([^\]]+)\]\]\s*$")
_RE_SHORTHAND_ANCHOR = re.compile(r"^\[#([^\]]+)\]\s*$")
_RE_CODE_DELIM = re.compile(r"^----\s*$")


# ---------------------------------------------------------------------------
# 結果
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AlignedPair:
    """旧ブロックと新ブロックの組。

    Attributes:
        old: 旧ブロックのインデックス。
        new: 新ブロックのインデックス。
        kind: ``"unchanged"`` (種別と全行が一致) か ``"edited"``。
        moved: 本当に並べ替えられた組か (ID がずれただけの組は False)。
        step: 組にした手順の番号 (2-6)。
    """

    old: int
    new: int
    kind: str
    moved: bool
    step: int


@dataclass(frozen=True)
class Interval:
    """骨格の隣り合う 2 組 (番兵を含む) に挟まれた旧・新の範囲 (半開区間)。"""

    old_start: int
    old_end: int
    new_start: int
    new_end: int


@dataclass
class Alignment:
    """版間の対応づけの結果。

    Attributes:
        old_blocks / new_blocks: 対応づけたブロック列。
        pairs: 組。新インデックスの順。
        added: 新にだけあるブロックのインデックス (昇順)。曖昧な候補は含めない。
        deleted: 旧にだけあるブロックのインデックス (昇順)。曖昧な候補は含めない。
        skeleton: 骨格の組 ``(旧, 新)`` (昇順)。
        intervals: 区間。``intervals[k]`` は骨格の ``k-1`` 番目と ``k`` 番目
            (番兵を含む) の間。
        sections: セクションの対応。キーと値は見出しのインデックスで、
            ルートは ``-1``。
        ambiguous: 曖昧な候補 ``(旧インデックスの組, 新インデックスの組)``。
        excluded_old / excluded_new: 識別子の照合で相手が複数あったため、
            組にしなかったブロック (手順 3、6a)。
    """

    old_blocks: list[Block]
    new_blocks: list[Block]
    pairs: list[AlignedPair]
    added: list[int]
    deleted: list[int]
    skeleton: list[tuple[int, int]]
    intervals: list[Interval]
    sections: dict[int, int]
    ambiguous: list[tuple[tuple[int, ...], tuple[int, ...]]]
    excluded_old: frozenset[int] = frozenset()
    excluded_new: frozenset[int] = frozenset()
    _by_old: dict[int, AlignedPair] = field(default_factory=dict, repr=False)
    _by_new: dict[int, AlignedPair] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._by_old = {p.old: p for p in self.pairs}
        self._by_new = {p.new: p for p in self.pairs}

    def pair_of_old(self, old: int) -> AlignedPair | None:
        return self._by_old.get(old)

    def pair_of_new(self, new: int) -> AlignedPair | None:
        return self._by_new.get(new)

    def old_id(self, old: int) -> str:
        return self.old_blocks[old].block_id

    def new_id(self, new: int) -> str:
        return self.new_blocks[new].block_id


# ---------------------------------------------------------------------------
# ブロックの性質
# ---------------------------------------------------------------------------

def _normalized_text(block: Block) -> str:
    """全行の末尾空白を除いて改行でつないだテキスト (4.2 の正規化)。"""
    return "\n".join(line.rstrip() for line in block.lines)


def _anchor_of_line(line: str) -> str | None:
    m = _RE_BRACKET_ANCHOR.match(line) or _RE_SHORTHAND_ANCHOR.match(line)
    return m.group(1) if m else None


def _heading_level(block: Block) -> int | None:
    if block.block_type != "section_header" or not block.lines:
        return None
    m = _RE_HEADING.match(block.lines[0])
    return len(m.group(1)) if m else 2


def explicit_anchors(blocks: list[Block]) -> list[str | None]:
    """各ブロックの明示アンカー (``[[id]]``、``[#id]``) を返す。

    - 見出し: 直前のブロックが ``block_attribute`` で、その行がアンカーなら
      それ (間に空行があっても見る)。なければ見出しの行の中の最初の
      ``[[id]]``
    - 単独の ``block_attribute``: その行のアンカー
    - その他: ブロックにまとめられた属性行のアンカー
    """
    result: list[str | None] = []
    for i, block in enumerate(blocks):
        anchor: str | None = None
        if block.block_type == "section_header":
            if i > 0 and blocks[i - 1].block_type == "block_attribute":
                for line in blocks[i - 1].lines:
                    anchor = _anchor_of_line(line)
                    if anchor:
                        break
            if anchor is None and block.lines:
                m = _RE_INLINE_ANCHOR.search(block.lines[0])
                if m:
                    anchor = m.group(1)
        else:
            lines = block.lines if block.block_type == "block_attribute" else block.attrs
            for line in lines:
                anchor = _anchor_of_line(line)
                if anchor:
                    break
        result.append(anchor)
    return result


def _code_body(block: Block) -> tuple[bool, tuple[str, ...]] | None:
    """コードブロックの本体: ``(閉じているか, 最初と最後の ``----`` の間の全行)``。

    行はタプルで返す (本体が 0 行のものと、空行 1 行のものを区別するため)。

    ``#`` の行も含む。閉じる ``----`` がない (ファイルの終わりまで続く) ものは
    最初の ``----`` の後の全行を本体とし、閉じたものと区別する (閉じていない
    コードを、閉じた空のコード例と同じ識別子にしないため)。区切り行がない
    ものは本体を持たない。
    """
    if block.block_type != "code_block":
        return None
    delims = [i for i, line in enumerate(block.lines) if _RE_CODE_DELIM.match(line)]
    if not delims:
        return None
    closed = len(delims) >= 2
    end = delims[-1] if closed else len(block.lines)
    return closed, tuple(line.rstrip() for line in block.lines[delims[0] + 1 : end])


def _identifiers(
    block: Block, anchor: str | None, refs: frozenset[str]
) -> set[tuple]:
    """手順 3 と 6a の識別子。種別ごとに数えるため、種別をキーに含める。"""
    bt = block.block_type
    ids: set[tuple] = set()
    if refs:
        ids.add((bt, "refs", refs))
    if anchor is not None:
        ids.add((bt, "anchor", anchor))
    body = _code_body(block)
    if body is not None:
        ids.add((bt, "code", body))
    return ids


def _sections(blocks: list[Block]) -> list[int]:
    """各ブロックが属するセクション (見出しのインデックス、ルートは -1)。

    見出しブロックは、その見出しが始めるセクションではなく親セクションに
    属する。
    """
    stack: list[tuple[int, int]] = []  # (level, heading index)
    result: list[int] = []
    for i, block in enumerate(blocks):
        level = _heading_level(block)
        if level is None:
            result.append(stack[-1][1] if stack else ROOT)
            continue
        while stack and stack[-1][0] >= level:
            stack.pop()
        result.append(stack[-1][1] if stack else ROOT)
        stack.append((level, i))
    return result


# ---------------------------------------------------------------------------
# 識別子の照合 (手順 3 と 6a が共有する)
# ---------------------------------------------------------------------------

def match_by_identifiers(
    old_ids: Mapping[int, Iterable[Hashable]],
    new_ids: Mapping[int, Iterable[Hashable]],
    veto: Callable[[int, int], bool] | None = None,
) -> tuple[list[tuple[int, int]], set[int], set[int]]:
    """識別子が一意に一致するブロックを組にする。

    旧の中でも新の中でも 1 回だけ現れる識別子を共有する旧・新を候補とし、
    全ての識別子について候補を先に列挙してから、旧・新の双方で候補の相手が
    1 つだけの組を採用する。``veto`` が真を返す候補は捨てる。

    Returns:
        ``(採用した組, 除外した旧, 除外した新)``。除外は、候補を持ったが
        採用されなかったブロック (相手が複数ある) で、後の手順の対象にも
        しない。
    """
    old_count: dict[Hashable, list[int]] = defaultdict(list)
    new_count: dict[Hashable, list[int]] = defaultdict(list)
    for o, ids in old_ids.items():
        for ident in set(ids):
            old_count[ident].append(o)
    for n, ids in new_ids.items():
        for ident in set(ids):
            new_count[ident].append(n)

    old_partners: dict[int, set[int]] = defaultdict(set)
    new_partners: dict[int, set[int]] = defaultdict(set)
    for ident, olds in old_count.items():
        news = new_count.get(ident)
        if len(olds) != 1 or not news or len(news) != 1:
            continue
        o, n = olds[0], news[0]
        if veto is not None and veto(o, n):
            continue
        old_partners[o].add(n)
        new_partners[n].add(o)

    accepted: list[tuple[int, int]] = []
    for o in sorted(old_partners):
        partners = old_partners[o]
        if len(partners) == 1:
            (n,) = partners
            if new_partners[n] == {o}:
                accepted.append((o, n))
    paired_old = {o for o, _ in accepted}
    paired_new = {n for _, n in accepted}
    excluded_old = set(old_partners) - paired_old
    excluded_new = set(new_partners) - paired_new
    return accepted, excluded_old, excluded_new


# ---------------------------------------------------------------------------
# 骨格
# ---------------------------------------------------------------------------

def _lexmin_lis(seq: list[int]) -> list[int]:
    """狭義の最長増加部分列のうち、値の列が辞書順で最小のものの位置を返す。"""
    n = len(seq)
    if n == 0:
        return []
    # longest[i] = seq[i] から始まる最長増加部分列の長さ
    longest = [1] * n
    for i in range(n - 2, -1, -1):
        best = 0
        for j in range(i + 1, n):
            if seq[j] > seq[i] and longest[j] > best:
                best = longest[j]
        longest[i] = best + 1
    remaining = max(longest)
    picked: list[int] = []
    pos, last = -1, None
    while remaining > 0:
        choice = None
        for i in range(pos + 1, n):
            if longest[i] >= remaining and (last is None or seq[i] > last):
                if choice is None or seq[i] < seq[choice]:
                    choice = i
        assert choice is not None
        picked.append(choice)
        pos, last = choice, seq[choice]
        remaining -= 1
    return picked


# ---------------------------------------------------------------------------
# 対応づけ
# ---------------------------------------------------------------------------

def align_texts(old_text: str, new_text: str) -> Alignment:
    """2 つの AsciiDoc テキストを解析して対応づける。"""
    old_blocks = parse_blocks(old_text)
    generate_block_ids(old_blocks)
    new_blocks = parse_blocks(new_text)
    generate_block_ids(new_blocks)
    return align_blocks(old_blocks, new_blocks)


def align_blocks(old_blocks: list[Block], new_blocks: list[Block]) -> Alignment:
    """旧と新のブロック列を対応づける (SYNC-SPEC 5.5)。

    ブロックには :func:`generate_block_ids` で ID を付けておく (結果の旧 ID・
    新 ID に使う)。
    """
    n_old, n_new = len(old_blocks), len(new_blocks)

    # --- 手順 1: 完全一致のキー -------------------------------------------
    # ハッシュは索引にだけ使い、一致は本文の比較で決める。
    buckets: dict[tuple[str, str], list[tuple[str, int]]] = {}
    key_texts: list[str] = []

    def _key_id(block: Block) -> int:
        text = _normalized_text(block)
        bucket = buckets.setdefault(
            (block.block_type, compute_block_hash(block.lines)), []
        )
        for known, kid in bucket:
            if known == text:
                return kid
        kid = len(key_texts)
        key_texts.append(text)
        bucket.append((text, kid))
        return kid

    old_keys = [_key_id(b) for b in old_blocks]
    new_keys = [_key_id(b) for b in new_blocks]
    old_by_key: dict[int, list[int]] = defaultdict(list)
    new_by_key: dict[int, list[int]] = defaultdict(list)
    for i, k in enumerate(old_keys):
        old_by_key[k].append(i)
    for i, k in enumerate(new_keys):
        new_by_key[k].append(i)

    pairs: dict[int, AlignedPair] = {}  # old index → pair
    paired_new: dict[int, int] = {}      # new index → old index

    def _add(o: int, n: int, step: int, moved: bool) -> None:
        kind = UNCHANGED if old_keys[o] == new_keys[n] else EDITED
        pairs[o] = AlignedPair(o, n, kind, moved, step)
        paired_new[n] = o

    def _remove(o: int) -> None:
        p = pairs.pop(o)
        del paired_new[p.new]

    # --- 手順 2: 骨格 -----------------------------------------------------
    unique = sorted(
        (olds[0], new_by_key[k][0])
        for k, olds in old_by_key.items()
        if len(olds) == 1 and len(new_by_key.get(k, ())) == 1
    )
    lis = set(_lexmin_lis([n for _, n in unique]))
    skeleton = [pr for i, pr in enumerate(unique) if i in lis]
    for i, (o, n) in enumerate(unique):
        _add(o, n, 2, moved=i not in lis)

    skel_old = [o for o, _ in skeleton]
    skel_new = [n for _, n in skeleton]
    skel_old_set, skel_new_set = set(skel_old), set(skel_new)
    bounds = [(-1, -1)] + skeleton + [(n_old, n_new)]
    intervals = [
        Interval(bounds[k][0] + 1, bounds[k + 1][0], bounds[k][1] + 1, bounds[k + 1][1])
        for k in range(len(bounds) - 1)
    ]

    def _old_interval(o: int) -> int | None:
        return None if o in skel_old_set else bisect_left(skel_old, o)

    def _new_interval(n: int) -> int | None:
        return None if n in skel_new_set else bisect_left(skel_new, n)

    def _interval_unchanged(k: int) -> bool:
        iv = intervals[k]
        return old_keys[iv.old_start:iv.old_end] == new_keys[iv.new_start:iv.new_end]

    def _crosses(o: int, n: int) -> bool:
        io, inew = _old_interval(o), _new_interval(n)
        return io is None or inew is None or io != inew

    # --- ブロックの性質 ---------------------------------------------------
    old_anchor = explicit_anchors(old_blocks)
    new_anchor = explicit_anchors(new_blocks)
    old_refs = [block_refs(b) for b in old_blocks]
    new_refs = [block_refs(b) for b in new_blocks]
    old_idents = [_identifiers(b, a, r) for b, a, r in zip(old_blocks, old_anchor, old_refs)]
    new_idents = [_identifiers(b, a, r) for b, a, r in zip(new_blocks, new_anchor, new_refs)]

    def _anchors_differ(o: int, n: int) -> bool:
        a, b = old_anchor[o], new_anchor[n]
        return a is not None and b is not None and a != b

    def _refs_differ(o: int, n: int) -> bool:
        a, b = old_refs[o], new_refs[n]
        return bool(a) and bool(b) and a != b

    # --- 手順 3: ページ全体で一意な識別子 ---------------------------------
    accepted, excluded_old, excluded_new = match_by_identifiers(
        {o: old_idents[o] for o in range(n_old) if o not in pairs},
        {n: new_idents[n] for n in range(n_new) if n not in paired_new},
        veto=_anchors_differ,
    )
    for o, n in accepted:
        _add(o, n, 3, moved=_crosses(o, n))

    # --- 手順 4: セクションの対応 -----------------------------------------
    old_section = _sections(old_blocks)
    new_section = _sections(new_blocks)
    old_heads = [i for i, b in enumerate(old_blocks) if b.block_type == "section_header"]
    new_heads = [i for i, b in enumerate(new_blocks) if b.block_type == "section_header"]

    # 子のまとまり: セクションの直接の子のうち、手順 2-3 で組になったもの
    old_child_pairs: dict[int, set[int]] = defaultdict(set)  # section → {old index}
    new_child_pairs: dict[int, set[int]] = defaultdict(set)  # section → {old index}
    for o, p in pairs.items():
        old_child_pairs[old_section[o]].add(o)
        new_child_pairs[new_section[p.new]].add(o)

    edges_old: dict[int, set[int]] = defaultdict(set)
    edges_new: dict[int, set[int]] = defaultdict(set)

    def _edge(so: int, sn: int) -> None:
        if _anchors_differ(so, sn):
            return
        edges_old[so].add(sn)
        edges_new[sn].add(so)

    # a. 明示アンカーが同じ
    new_head_by_anchor: dict[str, list[int]] = defaultdict(list)
    for sn in new_heads:
        if new_anchor[sn] is not None:
            new_head_by_anchor[new_anchor[sn]].append(sn)
    for so in old_heads:
        if old_anchor[so] is not None:
            for sn in new_head_by_anchor.get(old_anchor[so], ()):
                _edge(so, sn)
    # b. 見出しブロックが手順 2 か 3 で組になった
    for so in old_heads:
        if so in pairs:
            _edge(so, pairs[so].new)
    # c. 子のまとまり
    new_head_set = set(new_heads)
    for so in old_heads:
        members = old_child_pairs.get(so)
        if not members:
            continue
        if len(members) < 2 and not any(pairs[o].step == 3 for o in members):
            continue
        sections_of_partners = {new_section[pairs[o].new] for o in members}
        if len(sections_of_partners) != 1:
            continue
        (sn,) = sections_of_partners
        if sn in new_head_set and new_child_pairs.get(sn) == members:
            _edge(so, sn)

    sections: dict[int, int] = {ROOT: ROOT}
    for so in old_heads:
        cands = edges_old.get(so, set())
        if len(cands) == 1:
            (sn,) = cands
            if edges_new[sn] == {so}:
                sections[so] = sn

    # d. 同じ見出し: a-c の根拠を 1 つも持たない見出しを、テキストが同じで、
    # 同じ区間にあり、親セクションが対応している範囲で組にする。親の対応が
    # 決まってから子を見るため、増えなくなるまで繰り返す (上の階層から順に)。
    pairs_2_3 = {(o, p.new) for o, p in pairs.items()}
    edged_old = {so for so, v in edges_old.items() if v}
    edged_new = {sn for sn, v in edges_new.items() if v}
    matched_new = set(sections.values())
    progress = True
    while progress:
        progress = False
        same_heads: dict[tuple, tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
        for so in old_heads:
            io = _old_interval(so)
            parent = sections.get(old_section[so])
            if so in sections or so in edged_old or io is None or parent is None:
                continue
            same_heads[(old_keys[so], io, parent)][0].append(so)
        for sn in new_heads:
            inew = _new_interval(sn)
            if sn in matched_new or sn in edged_new or inew is None:
                continue
            same_heads[(new_keys[sn], inew, new_section[sn])][1].append(sn)
        for scope in sorted(same_heads, key=repr):
            olds, news = same_heads[scope]
            if not olds or not news:
                continue
            # 直前か直後のブロックが手順 2-3 で組になっている候補のうち、
            # 双方で相手が 1 つだけのものを先に組にし、残りが旧・新 1 つずつ
            # ならそれも組にする。残りが同数で、区間のキーの列が旧と新で同じ
            # (区間の内容が変わっていない) なら順に組にする
            ev_old: dict[int, set[int]] = defaultdict(set)
            ev_new: dict[int, set[int]] = defaultdict(set)
            for so in olds:
                for sn in news:
                    if _anchors_differ(so, sn):
                        continue
                    if (so - 1, sn - 1) in pairs_2_3 or (so + 1, sn + 1) in pairs_2_3:
                        ev_old[so].add(sn)
                        ev_new[sn].add(so)
            found = []
            for so in olds:
                if len(ev_old[so]) == 1:
                    (sn,) = ev_old[so]
                    if ev_new[sn] == {so}:
                        found.append((so, sn))
            rest_old = [so for so in olds if so not in {o for o, _ in found}]
            rest_new = [sn for sn in news if sn not in {n for _, n in found}]
            if (len(rest_old) == 1 and len(rest_new) == 1
                    and not _anchors_differ(rest_old[0], rest_new[0])):
                found.append((rest_old[0], rest_new[0]))
            elif (
                len(rest_old) == len(rest_new) >= 2
                and _interval_unchanged(scope[1])
                and not any(_anchors_differ(so, sn) for so, sn in zip(rest_old, rest_new))
            ):
                found.extend(zip(rest_old, rest_new))
            for so, sn in found:
                sections[so] = sn
                matched_new.add(sn)
                progress = True

    # 見出しの組をセクションの対応と一致させる
    for so in old_heads:
        if so in pairs and sections.get(so) != pairs[so].new:
            _remove(so)
    for so, sn in sections.items():
        if so == ROOT or so in pairs:
            continue
        _add(so, sn, 4, moved=_crosses(so, sn))

    # --- 手順 5: 重複する完全一致 -----------------------------------------
    pairs_2_4 = {(o, p.new) for o, p in pairs.items()}
    paired_old_2_4 = set(pairs)
    paired_new_2_4 = set(paired_new)
    reserved_old: set[int] = set()
    reserved_new: set[int] = set()
    ambiguous: list[tuple[tuple[int, ...], tuple[int, ...]]] = []

    def _scope_old(o: int) -> tuple | None:
        sn = sections.get(old_section[o])
        if sn is None:
            return None
        return (_old_interval(o), sn)

    def _scope_new(n: int) -> tuple:
        return (_new_interval(n), new_section[n])

    def _has_paired_neighbour_old(o: int) -> bool:
        return (o - 1) in paired_old_2_4 or (o + 1) in paired_old_2_4

    def _has_paired_neighbour_new(n: int) -> bool:
        return (n - 1) in paired_new_2_4 or (n + 1) in paired_new_2_4

    for k in sorted(old_by_key):
        olds_all, news_all = old_by_key[k], new_by_key.get(k, [])
        if not news_all or (len(olds_all) < 2 and len(news_all) < 2):
            continue
        if old_blocks[olds_all[0]].block_type == "section_header":
            continue
        groups: dict[tuple, tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
        for o in olds_all:
            if o in pairs or o in excluded_old:
                continue
            scope = _scope_old(o)
            if scope is not None:
                groups[scope][0].append(o)
        for n in news_all:
            if n in paired_new or n in excluded_new:
                continue
            groups[_scope_new(n)][1].append(n)
        for scope in sorted(groups, key=repr):
            olds, news = groups[scope]
            if not olds or not news:
                continue  # 一方にしか残っていない: 手順 6 に渡す
            ev_old: dict[int, set[int]] = defaultdict(set)
            ev_new: dict[int, set[int]] = defaultdict(set)
            for o in olds:
                for n in news:
                    if (o - 1, n - 1) in pairs_2_4 or (o + 1, n + 1) in pairs_2_4:
                        ev_old[o].add(n)
                        ev_new[n].add(o)
            for o in olds:
                if len(ev_old[o]) == 1:
                    (n,) = ev_old[o]
                    if ev_new[n] == {o}:
                        _add(o, n, 5, moved=False)
            rest_old = [o for o in olds if o not in pairs]
            rest_new = [n for n in news if n not in paired_new]
            if not rest_old or not rest_new:
                continue
            if len(rest_old) == len(rest_new) and not any(
                _has_paired_neighbour_old(o) for o in rest_old
            ) and not any(_has_paired_neighbour_new(n) for n in rest_new):
                for o, n in zip(rest_old, rest_new):
                    _add(o, n, 5, moved=False)
                continue
            ambiguous.append((tuple(rest_old), tuple(rest_new)))
            reserved_old.update(rest_old)
            reserved_new.update(rest_new)

    # --- 手順 6: 変更されたブロックの組 -----------------------------------
    def _veto6(o: int, n: int) -> bool:
        return _anchors_differ(o, n) or _refs_differ(o, n)

    groups6: dict[tuple, tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
    for o, b in enumerate(old_blocks):
        if (b.block_type == "section_header" or o in pairs
                or o in reserved_old or o in excluded_old):
            continue
        scope = _scope_old(o)
        if scope is not None:
            groups6[scope][0].append(o)
    for n, b in enumerate(new_blocks):
        if (b.block_type == "section_header" or n in paired_new
                or n in reserved_new or n in excluded_new):
            continue
        groups6[_scope_new(n)][1].append(n)

    for scope in sorted(groups6, key=repr):
        olds, news = groups6[scope]
        if not olds or not news:
            continue
        # a. 識別子の一致 (この範囲で一意)
        acc, ex_old, ex_new = match_by_identifiers(
            {o: old_idents[o] for o in olds},
            {n: new_idents[n] for n in news},
            veto=_veto6,
        )
        for o, n in acc:
            _add(o, n, 6, moved=False)
        excluded_old |= ex_old
        excluded_new |= ex_new
        # b. 種別ごとの 1 対 1 の位置
        by_type_old: dict[str, list[int]] = defaultdict(list)
        by_type_new: dict[str, list[int]] = defaultdict(list)
        for o in olds:
            if o not in pairs and o not in excluded_old:
                by_type_old[old_blocks[o].block_type].append(o)
        for n in news:
            if n not in paired_new and n not in excluded_new:
                by_type_new[new_blocks[n].block_type].append(n)
        for bt, os_ in by_type_old.items():
            ns_ = by_type_new.get(bt, [])
            if len(os_) == 1 and len(ns_) == 1 and not _veto6(os_[0], ns_[0]):
                _add(os_[0], ns_[0], 6, moved=False)

    # --- 手順 7: 残り -----------------------------------------------------
    result_pairs = sorted(pairs.values(), key=lambda p: p.new)
    return Alignment(
        old_blocks=old_blocks,
        new_blocks=new_blocks,
        pairs=result_pairs,
        added=[n for n in range(n_new) if n not in paired_new and n not in reserved_new],
        deleted=[o for o in range(n_old) if o not in pairs and o not in reserved_old],
        skeleton=skeleton,
        intervals=intervals,
        sections=sections,
        ambiguous=ambiguous,
        excluded_old=frozenset(o for o in excluded_old if o not in pairs),
        excluded_new=frozenset(n for n in excluded_new if n not in paired_new),
    )
