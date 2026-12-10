"""1 ファイルの同期状況の分析。

``sync-check.py``、``sync-status.py``、``sync-translate.py`` のインライン check
が共有する。

スナップショット・upstream の英語・日本語のテキストを受け取り、版間の対応づけ
(SYNC-SPEC 5.5)、英日の照合と監査 (5.3、9.26、9.28)、合成 (5.6) を行って、
報告するブロックの一覧と件数を返す。ファイル、Git、マニフェストを読み書き
しない。読み取りは呼び出し側が行う (テストで使う側のモジュールの名前を
差し替えられるようにするため)。監査の結果のマニフェストへの書き込みも、
呼び出し側が ``write_audit`` で行う。

順序は 5.6 のとおり、合成 → 監査 → 曖昧な候補の解決 → 表示。監査を反映した
状態で曖昧な候補を解決するため、JaView には監査後の状態を入れてから合成する。
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from .anchor_matching import classify_unmatched_en_blocks, match_blocks
from .block_parser import Block, find_duplicate_ids, generate_block_ids, parse_blocks
from .common import in_scope
from .composition import SYNCED, Composition, JaView, State, build_ja_view, compose
from .coverage import _STALE_CHECK_SKIP, stale_refs
from .en_alignment import EDITED, Alignment, align_blocks
from .manifest import update_block_status

# 報告のラベルの並び (ファイルの中の表示順)
LABEL_ORDER = (
    "OUTDATED", "RENAMED", "NEW", "REMOVED", "MOVED",
    "MISSING", "STALE", "UNTRANSLATED", "REVIEW", "HOLD",
)
# ファイルの行と集計に使う件数の名前
COUNT_NAMES = {
    "RENAMED": "renamed", "OUTDATED": "outdated", "NEW": "new",
    "REMOVED": "removed", "MOVED": "moved", "MISSING": "missing",
    "STALE": "stale", "UNTRANSLATED": "untranslated", "REVIEW": "review",
    "HOLD": "hold",
}

# 英語の変化を表すラベル
ENGLISH_LABELS = frozenset({"RENAMED", "OUTDATED", "NEW", "REMOVED", "MOVED"})

HOLD_TEXT = {
    "deleted": "merged JA paragraph: a member was deleted",
    "edited": "merged JA paragraph: a member was edited",
    "state": "merged JA paragraph: a member is not synced",
    "separated": "merged JA paragraph: members were separated",
    "order": "merged JA paragraph: member order changed",
}

_RE_XREF_LABEL = re.compile(r"xref:[^\[\s]+\[([^\]]*)\]")


@dataclass(frozen=True)
class ReportLine:
    """報告するブロック 1 つ。"""

    label: str
    block_id: str
    details: tuple[str, ...] = ()
    old: int | None = None
    new: int | None = None

    def render(self) -> str:
        head = f"  {self.label:<9} {self.block_id:<40}"
        if self.details:
            return f"{head} ({'; '.join(self.details)})"
        return head.rstrip()


@dataclass
class FileAnalysis:
    """1 ファイルの分析の結果。"""

    rel_path: str
    old_blocks: list[Block]
    new_blocks: list[Block]
    ja_blocks: list[Block] | None
    alignment: Alignment
    view: JaView
    comp: Composition
    states: dict[int, State]
    audit_missing: set[int]
    audit_stale: set[int]
    lines: list[ReportLine]
    kept_shifted: int
    layout_only: bool
    duplicates: list[tuple[str, int, int]] = field(default_factory=list)
    reordered: bool = False

    @property
    def counts(self) -> Counter:
        return Counter(COUNT_NAMES[line.label] for line in self.lines)

    @property
    def has_english_change(self) -> bool:
        """英語の変化があるか (並べ替え、削除、空行だけの変化を含む)。"""
        return (
            any(line.label in ENGLISH_LABELS for line in self.lines)
            or self.kept_shifted > 0
            or self.reordered
            or self.layout_only
        )

    def summary(self) -> str:
        """ファイルの見出しの行 (``<file>: 2 outdated, 1 new`` など)。

        報告するブロックがなければ、最初のファイル単位の変化か ``synced``。
        """
        counts = self.counts
        parts = [
            f"{counts[COUNT_NAMES[label]]} {COUNT_NAMES[label]}"
            for label in LABEL_ORDER if counts[COUNT_NAMES[label]]
        ]
        if parts:
            return f"{self.rel_path}: {', '.join(parts)}"
        notes = self.notes()
        return f"{self.rel_path}: {notes[0] if notes else 'synced'}"

    def report(self) -> list[str]:
        """``sync-check.py`` の表示 (``--verbose`` なし) と同じ行。"""
        notes = self.notes()
        if not self.lines:
            return [self.summary()] + [f"  {note}" for note in notes[1:]]
        return ([self.summary()] + [line.render() for line in self.lines]
                + [f"  {note}" for note in notes])

    def notes(self) -> list[str]:
        """ブロックの行のほかに表示する、ファイル単位の英語の変化。"""
        out = []
        if self.kept_shifted:
            n = self.kept_shifted
            out.append(f"{n} block{'s' if n != 1 else ''} kept (IDs shifted)")
        if self.reordered:
            out.append("blocks reordered")
        if self.layout_only:
            out.append("layout only")
        return out

    def to_translate(self) -> tuple[int, int]:
        """訳すブロックの数と、そのうち表示テキストのない nav の xref の数。

        訳すブロックは ``OUTDATED``、``RENAMED``、``NEW`` と、曖昧な候補を
        英語から訳す ``REVIEW``。
        nav.adoc では、表示テキストのない xref だけの項目は AI で訳さない
        (9.13) ため数えない。
        """
        is_nav = self.rel_path.endswith("/nav.adoc") or self.rel_path == "nav.adoc"
        count = unlabeled = 0
        for line in self.lines:
            if line.label not in ("OUTDATED", "RENAMED", "NEW", "REVIEW"):
                continue
            if is_nav and line.new is not None and _nav_without_label(self.new_blocks[line.new]):
                unlabeled += 1
                continue
            count += 1
        return count, unlabeled

    def untranslated_summary(self) -> Counter:
        """英語に残るブロックのうち未訳・古い訳の件数 (``untranslated (<reason>)`` / ``stale``)。"""
        out: Counter = Counter()
        for p in self.comp.pairs:
            state = self.states.get(p.old, SYNCED)
            if state == SYNCED:
                continue
            out[_state_text(state)] += 1
        return out


def _nav_without_label(block: Block) -> bool:
    labels = _RE_XREF_LABEL.findall("\n".join(block.lines))
    return bool(labels) and all(not label.strip() for label in labels)


def _state_text(state: State) -> str:
    name, reason = state
    return f"{name} ({reason})" if reason else name


# ---------------------------------------------------------------------------
# 対象の選択
# ---------------------------------------------------------------------------

def select_targets(files: dict, scopes: list[str]) -> list[str]:
    """範囲に入る管理対象ファイル (日本語のパスか ``upstream_path`` が範囲内)。"""
    return sorted(
        rel for rel, entry in files.items()
        if in_scope(rel, scopes) or in_scope(entry.get("upstream_path", rel), scopes)
    )


# ---------------------------------------------------------------------------
# 状態の読み取りと監査
# ---------------------------------------------------------------------------

def audit(
    old_blocks: list[Block],
    ja_blocks: list[Block] | None,
    matches: list[tuple[int, int]],
) -> tuple[set[int], set[int]]:
    """日本語に訳がない旧ブロックと、訳が古い旧ブロック (9.26、9.28)。

    日本語ファイルがない場合は、全ブロックが訳なしで、古い訳はない。
    """
    if ja_blocks is None:
        return set(range(len(old_blocks))), set()
    missing, _ = classify_unmatched_en_blocks(old_blocks, ja_blocks, matches)
    stale = {
        e for e, j in matches
        if old_blocks[e].block_type not in _STALE_CHECK_SKIP
        and stale_refs(old_blocks[e].lines, ja_blocks[j].lines)
    }
    return set(missing), stale


def read_states(
    entry: dict,
    old_blocks: list[Block],
    missing: set[int],
    stale: set[int],
) -> tuple[dict[int, State], set[int], set[int]]:
    """マニフェストの状態を読み、監査を反映した旧ブロックの状態を返す。

    マニフェストは version 2 (version 1 は読み込みの時点で 6.4.1 の移行を済ませる)。
    ``untranslated`` (``reason``) と ``stale`` はそのまま読み、``synced`` の
    ブロックには監査の結果 (``MISSING`` / ``STALE``) を反映する。

    Returns:
        ``(状態, 新たに MISSING と判定した旧ブロック, 新たに STALE と判定した旧ブロック)``。
    """
    blocks = entry.get("blocks", {})
    states: dict[int, State] = {}
    new_missing: set[int] = set()
    new_stale: set[int] = set()
    for i, b in enumerate(old_blocks):
        info = blocks.get(b.block_id) or {}
        status = info.get("status", "synced")
        if status == "untranslated":
            states[i] = ("untranslated", info.get("reason") or "missing")
        elif status == "stale":
            states[i] = ("stale", None)
        elif i in missing:
            states[i] = ("untranslated", "missing")
            new_missing.add(i)
        elif i in stale:
            states[i] = ("stale", None)
            new_stale.add(i)
    return states, new_missing, new_stale


def write_audit(file_entry: dict, fa: "FileAnalysis") -> int:
    """監査の結果をマニフェストのファイルエントリに書く (7.2 の処理フロー 6)。

    ``MISSING`` のブロックを ``untranslated`` (``reason: missing``)、``STALE`` の
    ブロックを ``stale`` にする。英語の変化、ID とハッシュ、``upstream_commit``、
    スナップショットは書き換えない。``synced_at`` は変えない。``sync-check.py`` と
    ``sync-translate.py`` のインライン check が使う。

    Returns:
        書き換えたブロックの数。
    """
    changed = 0
    for i in sorted(fa.audit_missing):
        update_block_status(file_entry, fa.old_blocks[i].block_id, "untranslated",
                            reason="missing")
        changed += 1
    for i in sorted(fa.audit_stale - fa.audit_missing):
        update_block_status(file_entry, fa.old_blocks[i].block_id, "stale")
        changed += 1
    return changed


# ---------------------------------------------------------------------------
# 分析
# ---------------------------------------------------------------------------

def _parse(text: str) -> list[Block]:
    blocks = parse_blocks(text)
    generate_block_ids(blocks)
    return blocks


def analyze_file(
    rel_path: str,
    entry: dict,
    snapshot_text: str,
    upstream_text: str,
    ja_text: str | None,
) -> FileAnalysis:
    """1 ファイルを分析する (7.2 の処理フロー 4c-4h)。"""
    old_blocks = _parse(snapshot_text)
    new_blocks = _parse(upstream_text)
    ja_blocks = _parse(ja_text) if ja_text is not None else None

    alignment = align_blocks(old_blocks, new_blocks)
    matches = match_blocks(old_blocks, ja_blocks) if ja_blocks is not None else []
    missing, stale = audit(old_blocks, ja_blocks, matches)
    states, new_missing, new_stale = read_states(entry, old_blocks, missing, stale)
    if ja_blocks is not None:
        view = build_ja_view(old_blocks, ja_blocks, states, matches)
    else:
        view = JaView(states=states)
    comp = compose(alignment, view)

    duplicates = find_duplicate_ids(new_blocks) + find_duplicate_ids(old_blocks)
    lines, kept = _report_lines(alignment, view, comp, states, new_missing, new_stale, duplicates)
    # moved の付かない組の並べ替え (同じ区間の中の重複するブロックや、識別子
    # で組にしたブロックの入れ替え。手順 5-6 の組は moved にならない)
    unmoved = [p.old for p in comp.pairs if not p.moved]
    reordered = any(a > b for a, b in zip(unmoved, unmoved[1:]))
    # 空行だけの変化: 英語のブロックの変化も並べ替えもなく、行末の空白を除いた
    # テキストが異なる (行末の空白はキーでも無視する。4.2)。監査の結果とは
    # 独立に決める
    english_block_change = (
        kept > 0 or reordered or any(line.label in ENGLISH_LABELS for line in lines)
    )
    layout_only = (
        not english_block_change
        and _strip_trailing(snapshot_text) != _strip_trailing(upstream_text)
    )
    return FileAnalysis(
        rel_path=rel_path,
        old_blocks=old_blocks,
        new_blocks=new_blocks,
        ja_blocks=ja_blocks,
        alignment=alignment,
        view=view,
        comp=comp,
        states=states,
        audit_missing=new_missing,
        audit_stale=new_stale,
        lines=lines,
        kept_shifted=kept,
        layout_only=layout_only,
        duplicates=duplicates,
        reordered=reordered,
    )


def _strip_trailing(text: str) -> list[str]:
    return [line.rstrip() for line in text.splitlines()]


def _ja_detail(view: JaView, old: int) -> str:
    ref = view.ja_of_old(old)
    return f"ja: {ref.line_range()}" if ref else "ja: mapping not available"


def _report_lines(
    alignment: Alignment,
    view: JaView,
    comp: Composition,
    states: dict[int, State],
    new_missing: set[int],
    new_stale: set[int],
    duplicates: list[tuple[str, int, int]],
) -> tuple[list[ReportLine], int]:
    old_blocks, new_blocks = alignment.old_blocks, alignment.new_blocks
    lines: list[ReportLine] = []
    kept = 0

    for p in comp.pairs:
        old_id, new_id = old_blocks[p.old].block_id, new_blocks[p.new].block_id
        was = (f"was {old_id}",) if old_id != new_id else ()
        state = states.get(p.old, SYNCED)
        state_detail = (_state_text(state),) if state != SYNCED else ()
        ja = (_ja_detail(view, p.old),)
        if p.kind == EDITED:
            label = "RENAMED" if new_blocks[p.new].block_type == "section_header" else "OUTDATED"
            moved = ("moved",) if p.moved else ()
            lines.append(ReportLine(label, new_id, ja + was + moved + state_detail, p.old, p.new))
            continue
        if p.moved:
            lines.append(ReportLine("MOVED", new_id, ja + was + state_detail, p.old, p.new))
        elif old_id != new_id:
            kept += 1
        # 英語の変化がないブロックの監査 (移動したブロックは MOVED に状態を書き添える)
        if p.moved:
            continue
        if p.old in new_missing:
            lines.append(ReportLine("MISSING", new_id, was, p.old, p.new))
        elif p.old in new_stale:
            lines.append(ReportLine("STALE", new_id, ja + was, p.old, p.new))
        elif state[0] == "stale":
            lines.append(ReportLine("STALE", new_id, ja + was, p.old, p.new))
        elif state[0] == "untranslated":
            lines.append(ReportLine("UNTRANSLATED", new_id, (state[1] or "missing",) + was,
                                    p.old, p.new))

    review = set(comp.reviews)
    for n in comp.added:
        new_id = new_blocks[n].block_id
        if n in review:
            continue
        lines.append(ReportLine("NEW", new_id, (comp.new_positions[n],), None, n))
    for o in comp.deleted:
        lines.append(ReportLine("REMOVED", old_blocks[o].block_id, (_ja_detail(view, o),), o, None))
    for olds, news in alignment.ambiguous:
        for n in news:
            if n in review:
                lines.append(ReportLine(
                    "REVIEW", new_blocks[n].block_id,
                    (comp.new_positions.get(n, "ja: mapping not available"),
                     f"same English as {len(olds)} old blocks with different JA"),
                    None, n,
                ))
    for hold in comp.holds:
        host = hold.merge.host
        pair = comp.pair_of_old(host)
        block_id = new_blocks[pair.new].block_id if pair else old_blocks[host].block_id
        lines.append(ReportLine(
            "HOLD", block_id, (f"ja: {hold.merge.ja.line_range()}", HOLD_TEXT[hold.reason]),
            host, pair.new if pair else None,
        ))
    for block_id, first, dup in duplicates:
        lines.append(ReportLine("HOLD", block_id, (f"duplicate block ID: L{first}, L{dup}",)))

    order = {label: i for i, label in enumerate(LABEL_ORDER)}
    lines.sort(key=lambda line: (
        order[line.label],
        line.new if line.new is not None else -1,
        line.old if line.old is not None else -1,
    ))
    return lines, kept
