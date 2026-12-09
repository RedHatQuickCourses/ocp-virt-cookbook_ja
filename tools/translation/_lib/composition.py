"""二つの対応の合成 (版間の対応づけ × 英日の照合)。

SYNC-SPEC.md 5.6 の実装。upstream の各ブロックに対応する日本語を、版間の
対応 (5.5、新 → 旧) と英日の照合 (5.3、旧 → JA) をつないで求める。あわせて、
分割できない統合段落の保留 (``HOLD``) と、曖昧な候補の解決 (``REVIEW``) を
判断する。副作用を持たない。

英日の照合の結果は :class:`JaView` にまとめる。実際の AsciiDoc からは
:func:`build_ja_view` で作る。テストでは直接作ってよい。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from .anchor_matching import (
    classify_unmatched_en_blocks_with_hosts,
    ja_only_anchor_blocks,
    match_blocks,
    split_absorbed_blocks_with_hosts,
)
from .block_parser import Block
from .en_alignment import UNCHANGED, AlignedPair, Alignment

# 翻訳状態 (6.3): ("synced", None)、("stale", None)、
# ("untranslated", "missing" | "failed" | "legacy new")
State = tuple[str, "str | None"]
SYNCED: State = ("synced", None)

# 保留の理由。複数あれば、この順で最初のものを示す。
HOLD_REASONS = ("deleted", "edited", "state", "separated", "order")


@dataclass(frozen=True)
class JaRef:
    """旧ブロックに対応する日本語。

    Attributes:
        lines: 日本語の行 (分割した統合段落では、その部分の行)。
        start_line / end_line: 日本語ファイルの行番号 (1 始まり、両端を含む)。
        ja_index: 日本語のブロックのインデックス。
    """

    lines: tuple[str, ...]
    start_line: int
    end_line: int
    ja_index: int | None = None

    def line_range(self) -> str:
        if self.start_line == self.end_line:
            return f"L{self.start_line}"
        return f"L{self.start_line}-{self.end_line}"


@dataclass(frozen=True)
class Merge:
    """分割できない統合段落 (9.26)。

    Attributes:
        host: 統合先の JA ブロックに対応する旧ブロック (隣の EN ブロック)。
        ja: 統合先の JA ブロック全体。
        members: ``host`` を含む構成員の旧インデックス (昇順)。
    """

    host: int
    ja: JaRef
    members: tuple[int, ...]


@dataclass
class JaView:
    """英日の照合の結果 (旧インデックスごと)。

    Attributes:
        refs: 旧ブロック → 日本語。分割した統合段落の部分を含む。分割できない
            統合の構成員は含めない (``merges`` を見る)。
        merges: 旧ブロック → それを含む分割できない統合。
        anchors: 旧ブロック → その日本語の直前にある、JA にだけあるアンカー行。
        states: 旧ブロック → 監査を反映した翻訳状態 (ないものは ``synced``)。
        split: 統合段落を分割して得た旧ブロック (``SPLIT`` の表示用)。
    """

    refs: dict[int, JaRef] = field(default_factory=dict)
    merges: dict[int, Merge] = field(default_factory=dict)
    anchors: dict[int, tuple[str, ...]] = field(default_factory=dict)
    states: dict[int, State] = field(default_factory=dict)
    split: frozenset[int] = frozenset()

    def state(self, old: int) -> State:
        return self.states.get(old, SYNCED)

    def ja_of_old(self, old: int) -> JaRef | None:
        """旧ブロックの日本語の範囲 (統合の構成員なら統合先の全体)。"""
        if old in self.refs:
            return self.refs[old]
        merge = self.merges.get(old)
        return merge.ja if merge else None


@dataclass(frozen=True)
class Hold:
    """ファイルを保留にする理由 (分割できない統合段落)。"""

    reason: str
    merge: Merge


@dataclass
class Composition:
    """合成の結果。

    Attributes:
        alignment: 版間の対応づけの結果。
        pairs: 最終的な組 (曖昧な候補を解決したものを含む)。新インデックスの順。
        added / deleted: 最終的な追加・削除 (曖昧な候補を解決した後)。
        ja: 新ブロック → 出力する日本語。分割できない統合は、構成員の先頭の
            新ブロックにだけ統合先の全体を付ける。
        anchors: 新ブロック → 付いている JA にだけあるアンカー行。
        suppressed: 統合先の日本語にまとめて出力されるため、それ自身は
            何も出力しない新ブロック。
        holds: 保留の理由。1 つでもあればファイルを保留にする。
        reviews: ``REVIEW`` の警告を出す新ブロック (曖昧な候補を解決できなかった)。
        new_positions: 追加した新ブロック → ``NEW`` の位置の表示。
    """

    alignment: Alignment
    pairs: list[AlignedPair]
    added: list[int]
    deleted: list[int]
    ja: dict[int, JaRef]
    anchors: dict[int, tuple[str, ...]]
    suppressed: set[int]
    holds: list[Hold]
    reviews: list[int]
    new_positions: dict[int, str]
    _by_old: dict[int, AlignedPair] = field(default_factory=dict, repr=False)
    _by_new: dict[int, AlignedPair] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._by_old = {p.old: p for p in self.pairs}
        self._by_new = {p.new: p for p in self.pairs}

    def pair_of_old(self, old: int) -> AlignedPair | None:
        return self._by_old.get(old)

    def pair_of_new(self, new: int) -> AlignedPair | None:
        return self._by_new.get(new)


# ---------------------------------------------------------------------------
# 英日の照合から JaView を作る
# ---------------------------------------------------------------------------

def _ref(block: Block, index: int) -> JaRef:
    return JaRef(tuple(block.lines), block.start_line, block.end_line, index)


def build_ja_view(
    old_blocks: list[Block],
    ja_blocks: list[Block],
    states: Mapping[int, State] | None = None,
    matches: list[tuple[int, int]] | None = None,
) -> JaView:
    """スナップショットと日本語の照合 (5.3、9.26、9.29) から :class:`JaView` を作る。

    統合段落は、統合先の JA ブロックごとに扱う。統合先の構成員 (隣の EN
    ブロックと、そこに統合されたブロック) のすべてを分割できた場合だけ、
    分割した部分を使う。一部しか分割できない場合 (同じ受け皿を 2 回使えない
    場合など) は、統合先の全体を分割できない統合とする。
    """
    if matches is None:
        matches = match_blocks(old_blocks, ja_blocks)
    en_to_ja = dict(matches)
    _, absorbed = classify_unmatched_en_blocks_with_hosts(old_blocks, ja_blocks, matches)
    split = split_absorbed_blocks_with_hosts(old_blocks, ja_blocks, matches)

    # 受け皿は、行数がちょうど一致して分割できた側を優先する。統合の判定
    # (行数が足りるか) は前後の隣のどちらでも満たすことがあり、分割の受け皿と
    # 食い違うと、分割できた統合を別の段落への統合と取り違えるため
    members_of: dict[int, list[int]] = {}
    for member, host in absorbed.items():
        if member in split:
            host = split[member][0]
        members_of.setdefault(host, []).append(member)

    refs: dict[int, JaRef] = {}
    merges: dict[int, Merge] = {}
    split_done: set[int] = set()
    group_head: dict[int, int] = {}  # 統合先の JA ブロック → 構成員の先頭の旧ブロック
    for host, members in members_of.items():
        group = tuple(sorted([host] + members))
        j = en_to_ja[host]
        host_block = ja_blocks[j]
        group_head[j] = group[0]
        parts = {i for i, (h, _) in split.items() if h == host}
        if parts == set(group):
            line = host_block.start_line
            for i in group:
                lines = split[i][1]
                refs[i] = JaRef(tuple(lines), line, line + len(lines) - 1, j)
                line += len(lines)
            split_done.update(members)
        else:
            merge = Merge(host, _ref(host_block, j), group)
            for i in group:
                merges[i] = merge
    for o, j in en_to_ja.items():
        if o not in refs and o not in merges and 0 <= j < len(ja_blocks):
            refs[o] = _ref(ja_blocks[j], j)

    ja_to_en = {j: o for o, j in en_to_ja.items()}
    anchors: dict[int, tuple[str, ...]] = {}
    for j, lines in ja_only_anchor_blocks(ja_blocks, set(en_to_ja.values())).items():
        o = group_head.get(j, ja_to_en.get(j))
        if o is not None:
            anchors[o] = tuple(lines)

    return JaView(
        refs=refs,
        merges=merges,
        anchors=anchors,
        states=dict(states or {}),
        split=frozenset(split_done),
    )


# ---------------------------------------------------------------------------
# 合成
# ---------------------------------------------------------------------------

def _signature(view: JaView, old: int) -> tuple:
    """曖昧な候補の比較に使う、旧ブロックの日本語側の性質。"""
    ref = view.refs.get(old)
    merge = view.merges.get(old)
    return (
        ref.lines if ref else None,
        view.anchors.get(old),
        (merge.host, merge.ja.ja_index, merge.members) if merge else None,
        view.state(old),
    )


def compose(alignment: Alignment, view: JaView) -> Composition:
    """版間の対応づけと英日の照合を合成する (SYNC-SPEC 5.6)。"""
    pairs: dict[int, AlignedPair] = {p.old: p for p in alignment.pairs}
    added = set(alignment.added)
    deleted = set(alignment.deleted)
    reviews: list[int] = []

    # 曖昧な候補の解決: 日本語側の性質がすべて同じなら順に組にする
    for olds, news in alignment.ambiguous:
        if len({_signature(view, o) for o in olds}) == 1:
            for o, n in zip(olds, news):
                pairs[o] = AlignedPair(o, n, UNCHANGED, False, 5)
            deleted.update(olds[len(news):])
            added.update(news[len(olds):])
        else:
            deleted.update(olds)
            added.update(news)
            reviews.extend(news)

    new_of = {o: p.new for o, p in pairs.items()}
    ja: dict[int, JaRef] = {}
    anchors: dict[int, tuple[str, ...]] = {}
    suppressed: set[int] = set()
    holds: list[Hold] = []

    # 分割できない統合: 全員が unchanged・synced で、新でも同じ順序で連続
    # している場合だけ、統合先の日本語を先頭の 1 回だけ出力する
    seen: set[int] = set()
    for merge in view.merges.values():
        if merge.host in seen:
            continue
        seen.add(merge.host)
        reasons: set[str] = set()
        if any(m not in pairs for m in merge.members):
            reasons.add("deleted")
        elif any(pairs[m].kind != UNCHANGED for m in merge.members):
            reasons.add("edited")
        if any(view.state(m) != SYNCED for m in merge.members):
            reasons.add("state")
        if "deleted" not in reasons:
            news = [new_of[m] for m in merge.members]
            if sorted(news) != list(range(min(news), min(news) + len(news))):
                reasons.add("separated")
            elif news != sorted(news):
                reasons.add("order")
        if reasons:
            holds.append(Hold(next(r for r in HOLD_REASONS if r in reasons), merge))
            continue
        news = [new_of[m] for m in merge.members]
        ja[news[0]] = merge.ja
        suppressed.update(news[1:])
        head = merge.members[0]
        if head in view.anchors:
            anchors[news[0]] = view.anchors[head]

    for o, p in pairs.items():
        if o in view.refs:
            ja[p.new] = view.refs[o]
            if o in view.anchors:
                anchors[p.new] = view.anchors[o]

    # NEW の位置: 新で最も近い前 (なければ後) の、日本語に対応のある組から
    n_new = len(alignment.new_blocks)
    # 保留した統合の構成員も、統合先の JA の位置を持つものとして扱う
    ja_range: dict[int, JaRef] = dict(ja)
    for merge in view.merges.values():
        for m in merge.members:
            if m in new_of and new_of[m] not in ja_range:
                ja_range[new_of[m]] = merge.ja
    new_positions: dict[int, str] = {}
    for n in sorted(added):
        prev = next((ja_range[k] for k in range(n - 1, -1, -1) if k in ja_range), None)
        nxt = next((ja_range[k] for k in range(n + 1, n_new) if k in ja_range), None)
        if prev is not None and (nxt is None or prev.end_line < nxt.start_line):
            new_positions[n] = f"after ja: L{prev.end_line}"
        elif prev is None and nxt is not None:
            new_positions[n] = f"before ja: L{nxt.start_line}"
        else:
            new_positions[n] = "ja: mapping not available"

    return Composition(
        alignment=alignment,
        pairs=sorted(pairs.values(), key=lambda p: p.new),
        added=sorted(added),
        deleted=sorted(deleted),
        ja=ja,
        anchors=anchors,
        suppressed=suppressed,
        holds=holds,
        reviews=sorted(reviews),
        new_positions=new_positions,
    )
