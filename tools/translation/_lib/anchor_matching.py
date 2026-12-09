#!/usr/bin/env python3
"""不変アンカー照合モジュール。

英語スナップショットと日本語ファイルのブロックを対応づけ、
変更があった英語ブロックに対応する日本語側の行番号を特定する。

SYNC-SPEC.md セクション 5 (不変アンカー照合アルゴリズム) の実装。
"""

from __future__ import annotations

import difflib
import re

from .block_parser import Block, compute_block_hash


# ---------------------------------------------------------------------------
# フィンガープリント抽出用パターン
# ---------------------------------------------------------------------------

_RE_SECTION_LEVEL = re.compile(r"^(=+)\s")
_RE_INLINE_ANCHOR = re.compile(r"\[\[([^\]]+)\]\]")
_RE_BRACKET_ANCHOR = re.compile(r"^\[\[([^\]]+)\]\]$")
_RE_SHORTHAND_ANCHOR = re.compile(r"^\[#([^\]]+)\]$")
_RE_CODE_DELIM = re.compile(r"^----\s*$")
_RE_LITERAL_DELIM = re.compile(r"^\.\.\.\.\s*$")
_RE_ADMONITION_KEYWORD = re.compile(
    r"^(NOTE|WARNING|IMPORTANT|CAUTION|TIP): "
)
_RE_COLS_ATTR = re.compile(r"^\[cols")
_RE_ADMONITION_ATTR = re.compile(
    r"^\[(NOTE|WARNING|IMPORTANT|CAUTION|TIP)\]$"
)
# 翻訳しても変わらない参照 (xref 先、URL、画像、include 先)
_RE_INVARIANT_REFS = re.compile(
    r"xref:([^\[\s]+)\["
    r"|(https?://[^\s\[\]]+)"
    r"|image::?([^\[\s]+)\["
    r"|include::([^\[\s]+)\["
)


# ---------------------------------------------------------------------------
# 内部ヘルパー
# ---------------------------------------------------------------------------

def _extract_anchor_from_attrs(attrs: list[str]) -> str | None:
    """属性リストからアンカー ID を抽出する。

    ``[[anchor_id]]`` 形式または ``[#anchor_id]`` 形式を検出する。

    Returns:
        アンカー ID 文字列、見つからなければ None。
    """
    for attr in attrs:
        m = _RE_BRACKET_ANCHOR.match(attr)
        if m:
            return m.group(1)
        m = _RE_SHORTHAND_ANCHOR.match(attr)
        if m:
            return m.group(1)
    return None


def _extract_delimited_content(
    lines: list[str], delim_re: re.Pattern[str]
) -> list[str]:
    """デリミタ行に囲まれた内容行を抽出する。

    ブロックの lines リストから、最初のデリミタ行と最後のデリミタ行の間の
    行を返す。attrs 行や title 行 (デリミタより前の行) は除外される。
    """
    first = -1
    last = -1
    for i, line in enumerate(lines):
        if delim_re.match(line):
            if first < 0:
                first = i
            last = i
    if first < 0 or last <= first:
        return []
    return lines[first + 1 : last]


def block_refs(block: Block) -> frozenset[str]:
    """ブロックの全行にある、翻訳しても変わらない参照の集合を返す。

    xref の参照先、URL、画像、include 先 (SYNC-SPEC 5.3)。同じ参照が何度
    現れても 1 つと数え、マクロの種類はキーに含めない。
    """
    return frozenset(
        next(g for g in m.groups() if g)
        for m in _RE_INVARIANT_REFS.finditer("\n".join(block.lines))
    )


# ---------------------------------------------------------------------------
# フィンガープリント抽出
# ---------------------------------------------------------------------------

def extract_fingerprint(block: Block) -> tuple | None:
    """ブロックから不変フィンガープリントを抽出する。

    不変要素 (翻訳しても変わらない構造的特徴) を持つブロックに対して、
    英語・日本語間で一致するフィンガープリントタプルを返す。
    不変要素を持たないブロックの場合は None を返す。

    フィンガープリントの種類:
        - ``("section", level, anchor_id_or_None)`` — セクション見出し
        - ``("code", content_hash)`` — コードブロック / リテラルブロック
        - ``("attr", raw_text)`` — ブロック属性 (単独)
        - ``("admonition", keyword)`` — インラインアドモニション
        - ``("table", cols_attr)`` — テーブル
        - ``("refs", block_type, refs)`` — xref 先・URL・画像などの参照を含む
          prose / list_item (参照は翻訳で変わらず、語順の変化に備えて
          ソート済み)

    Args:
        block: 解析済みブロック。

    Returns:
        フィンガープリントタプル、または None。
    """
    bt = block.block_type

    # --- section_header ---
    if bt == "section_header":
        line = block.lines[0] if block.lines else ""
        m = _RE_SECTION_LEVEL.match(line)
        level = len(m.group(1)) if m else 0

        # attrs から [[anchor]] / [#anchor] を探す
        anchor = _extract_anchor_from_attrs(block.attrs)

        # 見出しテキスト中のインラインアンカー [[...]] を探す
        if anchor is None:
            m_inline = _RE_INLINE_ANCHOR.search(line)
            if m_inline:
                anchor = m_inline.group(1)

        return ("section", level, anchor)

    # --- code_block ---
    if bt == "code_block":
        content = _extract_delimited_content(block.lines, _RE_CODE_DELIM)
        code_only = [l for l in content if not l.lstrip().startswith("#")]
        return ("code", compute_block_hash(code_only))

    # --- literal_block ---
    if bt == "literal_block":
        content = _extract_delimited_content(block.lines, _RE_LITERAL_DELIM)
        return ("code", compute_block_hash(content))

    # --- block_attribute (単独ブロック) ---
    if bt == "block_attribute":
        raw = block.lines[0] if block.lines else ""
        return ("attr", raw)

    # --- admonition_inline ---
    if bt == "admonition_inline":
        line = block.lines[0] if block.lines else ""
        m = _RE_ADMONITION_KEYWORD.match(line)
        if m:
            return ("admonition", m.group(1))
        return None

    # --- table ---
    if bt == "table":
        cols_attr = ""
        for attr in block.attrs:
            if _RE_COLS_ATTR.match(attr):
                cols_attr = attr
                break
        return ("table", cols_attr)

    # --- example_block ---
    if bt == "example_block":
        for attr in block.attrs:
            if _RE_ADMONITION_ATTR.match(attr):
                return ("attr", attr)
        return None

    # --- prose / list_item: 参照を含む場合のみ ---
    if bt in ("prose", "list_item"):
        refs = sorted(block_refs(block))
        if refs:
            return ("refs", bt, tuple(refs))
        return None

    # その他のブロック種別は不変要素なし
    return None


# ---------------------------------------------------------------------------
# ブロック照合
# ---------------------------------------------------------------------------

# 日本語訳にもそのまま残る英数字の語 (製品名、リソース名、コマンド、数値)。
# 語末は英数字か ``_`` に限る。末尾の ``.`` や ``-`` を含めると、英語の
# 文末の語 (``results.``) と日本語に残った語 (``results``) が一致しない。
_RE_LATIN_TOKEN = re.compile(
    r"[A-Za-z][A-Za-z0-9_.-]*[A-Za-z0-9_]|\d+(?:\.\d+)*"
)


def _latin_tokens(block: Block) -> frozenset[str]:
    return frozenset(
        t.lower() for t in _RE_LATIN_TOKEN.findall("\n".join(block.lines))
    )


def _is_admonition_pair(en_b: Block, ja_b: Block) -> bool:
    """インライン (``NOTE: ...``) とブロック (``[NOTE]\\n====``) の
    アドモニションの組か。翻訳時に形式が変換されていても内容は同じため、
    対応づけを許す。"""
    kinds = {en_b.block_type, ja_b.block_type}
    if kinds != {"admonition_inline", "example_block"}:
        return False
    block = en_b if en_b.block_type == "example_block" else ja_b
    return any(_RE_ADMONITION_ATTR.match(a) for a in block.attrs)


def _pair_score(
    en_b: Block, ja_b: Block, en_tok: frozenset[str], ja_tok: frozenset[str]
) -> float:
    """ギャップ内で EN/JA ブロックを対応づけるときのスコア。

    種別が異なる組は対応づけない (0)。同じ種別なら 1 に、JA 側の英数字語の
    うち EN にも現れる割合 (0〜1) の 2 倍を加える。JA の英数字語は原文から
    引き継いだ技術用語がほとんどなので、EN 側の英語の機能語の影響を受けない
    よう JA 側を分母にする。
    """
    if en_b.block_type != ja_b.block_type and not _is_admonition_pair(en_b, ja_b):
        return 0.0
    if not ja_tok:
        return 1.0
    return 1.0 + 2.0 * len(ja_tok & en_tok) / len(ja_tok)


def _align_gap(
    en_gap: list[int],
    ja_gap: list[int],
    en_blocks: list[Block],
    ja_blocks: list[Block],
) -> list[tuple[int, int]]:
    """ギャップ内の EN/JA ブロックを順序を保って対応づける。

    スコア合計が最大になる対応 (順序保存の最大重み共通部分列) を動的計画法で
    求める。同点の場合は、より前の位置どうしを対応づける (従来の位置照合と
    同じ結果になる)。種別だけで先頭から対応づけると、upstream で段落が
    追加された位置以降の対応がずれ、訳が存在するブロックを欠落と誤判定する
    ため、英数字語の共通度で位置を補正する。
    """
    n, m = len(en_gap), len(ja_gap)
    if n == 0 or m == 0:
        return []
    en_toks = [_latin_tokens(en_blocks[e]) for e in en_gap]
    ja_toks = [_latin_tokens(ja_blocks[j]) for j in ja_gap]
    score = [
        [
            _pair_score(en_blocks[e], ja_blocks[j], en_toks[a], ja_toks[b])
            for b, j in enumerate(ja_gap)
        ]
        for a, e in enumerate(en_gap)
    ]
    # best[i][j]: en_gap[i:] と ja_gap[j:] の最大スコア
    best = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            diag = best[i + 1][j + 1] + score[i][j] if score[i][j] > 0 else -1.0
            best[i][j] = max(diag, best[i + 1][j], best[i][j + 1])
    pairs: list[tuple[int, int]] = []
    i = j = 0
    eps = 1e-9
    while i < n and j < m:
        if score[i][j] > 0 and abs(best[i][j] - (best[i + 1][j + 1] + score[i][j])) < eps:
            pairs.append((en_gap[i], ja_gap[j]))
            i += 1
            j += 1
        elif abs(best[i][j] - best[i][j + 1]) < eps:
            j += 1
        else:
            i += 1
    return pairs

def match_blocks(
    en_blocks: list[Block], ja_blocks: list[Block]
) -> list[tuple[int, int]]:
    """EN ブロックと JA ブロックを不変アンカーと位置で照合する。

    **パス 1 (アンカーベース)**: 両ブロック列からフィンガープリントを抽出し、
    ``difflib.SequenceMatcher`` で最長共通部分列 (LCS) を求めて固定点を確立する。

    **パス 2 (ギャップ内位置照合)**: 固定点間のギャップにあるブロックを
    出現順で、同じブロック種別どうしに限って対応づける。ギャップ内のブロック数が
    EN と JA で異なる場合は、種別の並びが最も長く一致する組を対応づけ、残りは
    未対応とする。種別を見ずに位置だけで対応づけると、JA 側で欠落した
    ブロック (例: literal_block) が別種別のブロックと誤って対応づき、
    欠落を検出できなくなるため。

    Args:
        en_blocks: 英語ブロックのリスト。
        ja_blocks: 日本語ブロックのリスト。

    Returns:
        ``(en_index, ja_index)`` タプルのリスト (en_index 昇順)。
    """
    # ------ パス 1: アンカーベースの対応づけ ------

    # 非 None フィンガープリントを持つブロックのみ抽出 (元のインデックスを保持)
    en_anchors: list[tuple[int, tuple]] = [
        (i, fp)
        for i, b in enumerate(en_blocks)
        if (fp := extract_fingerprint(b)) is not None
    ]
    ja_anchors: list[tuple[int, tuple]] = [
        (i, fp)
        for i, b in enumerate(ja_blocks)
        if (fp := extract_fingerprint(b)) is not None
    ]

    en_fp_seq = [fp for _, fp in en_anchors]
    ja_fp_seq = [fp for _, fp in ja_anchors]

    sm = difflib.SequenceMatcher(None, en_fp_seq, ja_fp_seq, autojunk=False)

    anchor_matches: list[tuple[int, int]] = []
    for match in sm.get_matching_blocks():
        for k in range(match.size):
            en_idx = en_anchors[match.a + k][0]
            ja_idx = ja_anchors[match.b + k][0]
            anchor_matches.append((en_idx, ja_idx))

    # ------ パス 2: ギャップ内の位置照合 ------

    all_matches: list[tuple[int, int]] = []

    # 番兵値を追加してギャップ処理を統一する
    boundaries = (
        [(-1, -1)] + anchor_matches + [(len(en_blocks), len(ja_blocks))]
    )

    for i in range(len(boundaries) - 1):
        prev_en, prev_ja = boundaries[i]
        next_en, next_ja = boundaries[i + 1]

        # アンカーマッチ自体を結果に追加 (番兵はスキップ)
        if i > 0:
            all_matches.append(boundaries[i])

        # ギャップ内のブロックインデックスを列挙
        en_gap = list(range(prev_en + 1, next_en))
        ja_gap = list(range(prev_ja + 1, next_ja))

        # 同じ種別どうしを、共通語の多い組を優先して出現順に対応づける
        all_matches.extend(_align_gap(en_gap, ja_gap, en_blocks, ja_blocks))

    # en_index 昇順でソート
    all_matches.sort()

    return all_matches


_MERGEABLE_TYPES = frozenset({"prose", "list_item"})


def _is_absorbed(
    run: list[int],
    neighbor_en: int,
    neighbor_ja: int,
    en_blocks: list[Block],
    ja_blocks: list[Block],
) -> bool:
    """未対応 EN ブロック列 ``run`` が隣の JA ブロックに統合済みか判定する。

    空行を消して段落を結合した場合、JA ブロックの行数は「EN の隣ブロック +
    未対応ブロック」の行数以上になる。この行数の条件だけで判定する。
    文字数の比率では判定しない。JA の段落が長いのは統合のせいとは限らず
    (例: 古い版の英語を訳した長い要約文)、比率で判定すると本当の訳漏れを
    統合済みとみなして隠してしまうため (SYNC-SPEC 9.26)。
    """
    ja_b = ja_blocks[neighbor_ja]
    en_b = en_blocks[neighbor_en]
    if ja_b.block_type not in _MERGEABLE_TYPES:
        return False
    run_lines = sum(len(en_blocks[i].lines) for i in run)
    return len(ja_b.lines) >= len(en_b.lines) + run_lines


def classify_unmatched_en_blocks(
    en_blocks: list[Block],
    ja_blocks: list[Block],
    matches: list[tuple[int, int]] | None = None,
) -> tuple[list[int], list[int]]:
    """JA 側に対応がない EN ブロックを「欠落」と「統合済み」に分類する。

    :func:`match_blocks` で対応がつかなかった EN ブロックのうち、
    隣の EN ブロックに対応する JA ブロックへ内容が統合されている
    (段落の結合や空行の削除) と判定できるものを「統合済み」とする。
    統合済みブロックを翻訳して挿入すると内容が重複するため、
    翻訳対象にしてはならない。

    Args:
        en_blocks: 英語ブロックのリスト (JA が対応している版の英語)。
        ja_blocks: 日本語ブロックのリスト。
        matches: :func:`match_blocks` の結果。省略時は内部で計算する。

    Returns:
        ``(missing, absorbed)`` — どちらも EN ブロックインデックスの昇順リスト。
    """
    missing, absorbed = classify_unmatched_en_blocks_with_hosts(
        en_blocks, ja_blocks, matches
    )
    return missing, sorted(absorbed)


def classify_unmatched_en_blocks_with_hosts(
    en_blocks: list[Block],
    ja_blocks: list[Block],
    matches: list[tuple[int, int]] | None = None,
) -> tuple[list[int], dict[int, int]]:
    """:func:`classify_unmatched_en_blocks` と同じ判定で、統合先も返す。

    Returns:
        ``(missing, absorbed)``。``absorbed`` は ``{統合済みの EN ブロック:
        統合先の JA ブロックに対応する隣の EN ブロック}`` (SYNC-SPEC 5.6)。
    """
    if matches is None:
        matches = match_blocks(en_blocks, ja_blocks)
    en_to_ja = dict(matches)

    unmatched = [i for i in range(len(en_blocks)) if i not in en_to_ja]
    missing: list[int] = []
    absorbed: dict[int, int] = {}

    # 連続する未対応ブロックを 1 つの列として扱う
    runs: list[list[int]] = []
    for i in unmatched:
        if runs and runs[-1][-1] == i - 1:
            runs[-1].append(i)
        else:
            runs.append([i])

    def _absorbable(part: list[int], nb: int) -> bool:
        return (
            bool(part)
            and all(en_blocks[i].block_type in _MERGEABLE_TYPES for i in part)
            and nb in en_to_ja
            and en_blocks[nb].block_type in _MERGEABLE_TYPES
            and _is_absorbed(part, nb, en_to_ja[nb], en_blocks, ja_blocks)
        )

    for run in runs:
        # 前半を前の隣ブロックに、後半を後ろの隣ブロックに統合済みとみなせる
        # 分割点を探す (EN の「説明 + 箇条書き」が 2 組続き、JA でそれぞれ
        # 1 ブロックに統合された場合、未対応ブロックの統合先が前後で異なる)。
        prev_nb, next_nb = run[0] - 1, run[-1] + 1
        best_absorbed: dict[int, int] = {}
        for k in range(len(run) + 1):
            left, right = run[:k], run[k:]
            got: dict[int, int] = {}
            if _absorbable(left, prev_nb):
                got.update((i, prev_nb) for i in left)
            if _absorbable(right, next_nb):
                got.update((i, next_nb) for i in right)
            if len(got) > len(best_absorbed):
                best_absorbed = got
        absorbed.update(best_absorbed)
        missing.extend(i for i in run if i not in best_absorbed)

    missing.sort()
    return missing, dict(sorted(absorbed.items()))


_RE_LIST_MARKER = re.compile(r"^(\*+|\.+|-)\s")


def _list_marker(line: str) -> str | None:
    m = _RE_LIST_MARKER.match(line)
    return m.group(1) if m else None


def split_absorbed_blocks(
    en_blocks: list[Block],
    ja_blocks: list[Block],
    matches: list[tuple[int, int]] | None = None,
) -> dict[int, list[str]]:
    """統合済みの JA ブロックを、EN のブロック単位に分割した行を返す。

    :func:`classify_unmatched_en_blocks` で「統合済み」とされたブロックは、
    JA では空行が消えて隣のブロックとつながっている (例: 説明文の直後に
    空行なしで箇条書きが続き、1 つの段落として表示される)。統合先の JA
    ブロックの行数が、統合された EN ブロックの行数の合計と一致し、各部分の
    先頭行のリスト記号 (``*``、``.``、``-``) も EN と一致する場合に限り、
    行の境界で分割できると判断する。

    Returns:
        ``{EN ブロックのインデックス: その EN ブロックに対応する JA の行}``。
        統合先のブロックも含む。分割できない統合は含めない。
    """
    return {
        i: lines
        for i, (_, lines) in split_absorbed_blocks_with_hosts(
            en_blocks, ja_blocks, matches
        ).items()
    }


def split_absorbed_blocks_with_hosts(
    en_blocks: list[Block],
    ja_blocks: list[Block],
    matches: list[tuple[int, int]] | None = None,
) -> dict[int, tuple[int, list[str]]]:
    """:func:`split_absorbed_blocks` と同じ分割で、受け皿も返す。

    Returns:
        ``{EN ブロック: (受け皿の JA ブロックに対応する隣の EN ブロック,
        その EN ブロックに対応する JA の行)}``。
    """
    if matches is None:
        matches = match_blocks(en_blocks, ja_blocks)
    en_to_ja = dict(matches)
    _, absorbed = classify_unmatched_en_blocks(en_blocks, ja_blocks, matches)

    segments: list[list[int]] = []
    for i in absorbed:
        if segments and segments[-1][-1] == i - 1:
            segments[-1].append(i)
        else:
            segments.append([i])

    def n_lines(i: int) -> int:
        return len(en_blocks[i].lines)

    def slices(ids: list[int], host: list[str], nb: int
               ) -> dict[int, tuple[int, list[str]]] | None:
        if len(host) != sum(n_lines(i) for i in ids):
            return None
        out: dict[int, tuple[int, list[str]]] = {}
        pos = 0
        for i in ids:
            part = host[pos:pos + n_lines(i)]
            pos += n_lines(i)
            if _list_marker(part[0]) != _list_marker(en_blocks[i].lines[0]):
                return None
            out[i] = (nb, part)
        return out

    result: dict[int, tuple[int, list[str]]] = {}
    used_hosts: set[int] = set()
    for seg in segments:
        prev_nb, next_nb = seg[0] - 1, seg[-1] + 1
        for k in range(len(seg) + 1):
            left, right = seg[:k], seg[k:]
            plan: dict[int, tuple[int, list[str]]] = {}
            hosts: list[int] = []
            ok = True
            for part, nb, ids in (
                (left, prev_nb, [prev_nb] + left),
                (right, next_nb, right + [next_nb]),
            ):
                if not part:
                    continue
                # 受け皿は、統合先の決定と同じく prose か list_item だけ
                # (コード例などを行数だけで切り分けないため)
                if (
                    nb not in en_to_ja
                    or en_to_ja[nb] in used_hosts
                    or en_blocks[nb].block_type not in _MERGEABLE_TYPES
                    or ja_blocks[en_to_ja[nb]].block_type not in _MERGEABLE_TYPES
                ):
                    ok = False
                    break
                got = slices(ids, ja_blocks[en_to_ja[nb]].lines, nb)
                if got is None:
                    ok = False
                    break
                plan.update(got)
                hosts.append(en_to_ja[nb])
            if ok and plan:
                result.update(plan)
                used_hosts.update(hosts)
                break
    return result


def find_unmatched_en_blocks(
    en_blocks: list[Block], ja_blocks: list[Block]
) -> list[int]:
    """JA 側に欠落している EN ブロックのインデックスを返す。

    ``sync-translate.py`` の既存ファイル更新処理と同じ判定
    (:func:`match_blocks` + :func:`classify_unmatched_en_blocks`) を使うため、
    ここで欠落と判定されたブロックは更新処理でも翻訳対象になる。
    隣の段落に統合済みのブロックは含めない。

    Args:
        en_blocks: 英語ブロックのリスト (JA が対応している版の英語)。
        ja_blocks: 日本語ブロックのリスト。

    Returns:
        欠落している EN ブロックインデックスのリスト (昇順)。
    """
    missing, _ = classify_unmatched_en_blocks(en_blocks, ja_blocks)
    return missing


_RE_ANCHOR_ONLY = re.compile(r"^\s*(\[\[[^\]]+\]\]|\[#[^\]]+\])\s*$")


def ja_only_anchor_blocks(
    ja_blocks: list[Block], matched_ja: set[int]
) -> dict[int, list[str]]:
    """EN に対応しないアンカーだけのブロックを、直後の JA ブロックに対応づける。

    空行を挟まずに直後のブロックが続くものだけを対象にする (SYNC-SPEC 9.29)。
    アンカーだけのブロックが空行なしで連続する場合 (``[[a]]``、``[[b]]``、
    見出し) は、まとめて最後の直後のブロックに元の順で付ける。

    Returns:
        ``{直後の JA ブロックのインデックス: アンカー行}``。
    """
    out: dict[int, list[str]] = {}
    for j, b in enumerate(ja_blocks):
        if (
            j in matched_ja
            or b.block_type != "block_attribute"
            or not b.lines
            or not all(_RE_ANCHOR_ONLY.match(line) for line in b.lines)
            or j + 1 >= len(ja_blocks)
        ):
            continue
        nxt = ja_blocks[j + 1]
        if nxt.start_line != b.end_line + 1:
            continue
        # 直前から運んできたアンカーの後に、このブロックのアンカーを続ける
        out[j + 1] = out.pop(j, []) + list(b.lines)
    return out


# ---------------------------------------------------------------------------
# 行番号ルックアップ
# ---------------------------------------------------------------------------

def find_ja_lines_for_block(
    en_block_index: int,
    matches: list[tuple[int, int]],
    ja_blocks: list[Block],
) -> tuple[int, int] | None:
    """EN ブロックインデックスに対応する JA ブロックの行範囲を返す。

    Args:
        en_block_index: 検索対象の EN ブロックインデックス。
        matches: :func:`match_blocks` が返した対応ペアのリスト。
        ja_blocks: JA ブロックのリスト。

    Returns:
        ``(start_line, end_line)`` タプル (1-indexed)、
        対応が見つからない場合は None。
    """
    for en_idx, ja_idx in matches:
        if en_idx == en_block_index:
            if 0 <= ja_idx < len(ja_blocks):
                b = ja_blocks[ja_idx]
                return (b.start_line, b.end_line)
            return None
    return None
