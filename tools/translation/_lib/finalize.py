"""マニフェストの移行、スナップショットとの整合性の復旧、確定処理。

- version 1 のマニフェストの読み替え (SYNC-SPEC 6.4.1): :func:`migrate_v1`
- マニフェストとスナップショットの整合性の復旧 (6.4.2): :func:`verify_snapshots`
- 確定処理 (7.3 の処理フロー 2): :func:`plan_finalize`、:func:`finalize_file`

Git は呼ばない。upstream の内容を読む関数は呼び出し側から受け取る (テストで
使う側のモジュールの名前を差し替えられるようにするため。SYNC-TEST-SPEC 3.2)。
ファイルの書き込みは ``manifest.atomic_write_text`` をモジュールの属性として
呼ぶ (テストで包んで書き込みの回数を数えられるようにするため)。
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from typing import Callable, Iterable

from . import manifest as _manifest
from .anchor_matching import match_blocks
from .block_parser import Block, compute_block_hash, generate_block_ids, parse_blocks
from .composition import SYNCED, State
from .en_alignment import EDITED, UNCHANGED, align_blocks
from .sync_analysis import audit

SNAPSHOT_DIR = os.path.join("tools", "translation", "originals")

RESTORE_HINT = "Restore it from main: git checkout main -- tools/translation/manifest.json"
LEGACY_CHECK_ERROR = (
    "manifest.json has states written by the old sync-check (outdated/removed). "
    + RESTORE_HINT
)


def snapshot_path(rel_path: str) -> str:
    """スナップショットのパス (``originals/<日本語の相対パス>``)。"""
    return os.path.join(SNAPSHOT_DIR, rel_path)


def read_text(path: str) -> str | None:
    """UTF-8 のテキストを読む。ファイルがなければ ``None``。"""
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return f.read()


def parse(text: str) -> list[Block]:
    """ブロック解析と ID の付与。"""
    blocks = parse_blocks(text)
    generate_block_ids(blocks)
    return blocks


def entry_matches_blocks(entry: dict, blocks: list[Block]) -> bool:
    """マニフェストのファイルの ``blocks`` のキーと ``en_hash`` が、解析結果と一致するか。"""
    ids = [b.block_id for b in blocks]
    if len(set(ids)) != len(ids):
        return False
    stored = entry.get("blocks", {})
    if set(stored) != set(ids):
        return False
    return all(stored[b.block_id]["en_hash"] == compute_block_hash(b.lines) for b in blocks)


def block_state(info: dict | None) -> State:
    """マニフェストのブロックの状態 (``(status, reason)``)。"""
    if not info:
        return SYNCED
    status = info.get("status", "synced")
    if status == "untranslated":
        return ("untranslated", info.get("reason") or "missing")
    return (status, None)


def _ja_lines(ja_blocks: list[Block] | None, matches: list[tuple[int, int]], e: int) -> str:
    if not ja_blocks:
        return "ja: -"
    js = [j for ee, j in matches if ee == e]
    if not js:
        return "ja: -"
    start = min(ja_blocks[j].start_line for j in js)
    end = max(ja_blocks[j].end_line for j in js)
    return f"ja: L{start}" if start == end else f"ja: L{start}-{end}"


# ---------------------------------------------------------------------------
# version 1 からの移行 (6.4.1)
# ---------------------------------------------------------------------------

class MigrationError(Exception):
    """version 1 のマニフェストを version 2 に読み替えられない。"""


def migrate_v1(
    manifest: dict,
    read_snapshot: Callable[[str], str | None] | None = None,
    read_ja: Callable[[str], str | None] | None = None,
) -> dict:
    """version 1 のマニフェストを version 2 に読み替えた新しい辞書を返す (6.4.1)。

    version 2 のマニフェストはそのまま返す。読み替えはメモリの上だけで行い、
    書き出さない (次に書き出すときに version 2 で保存される)。全ファイルを
    確かめてから返すため、どれか 1 つでも読み替えられなければ、何も変えずに
    :class:`MigrationError` を送出する (SYNC-TEST-SPEC MG-06)。

    - ``outdated`` / ``removed`` がある: 旧 check が書いた状態。main から戻すよう案内する
    - ``blocks`` のキーと ``en_hash`` がスナップショットの解析結果と異なる
      (スナップショットがない場合を含む): 同じく main から戻すよう案内する
    - ``new``: スナップショットと日本語を監査し直し、訳がなければ
      ``untranslated`` (``reason: missing``)、属性参照や URL が欠けていれば
      ``stale``。どちらでもなければ、ID と行を示してエラー
    - ``synced``: そのまま。``synced_at`` は引き継ぐ

    Args:
        manifest: :func:`manifest.load_manifest_checked` で読んだマニフェスト。
        read_snapshot: 日本語の相対パスからスナップショットを読む関数 (なければ ``None``)。
        read_ja: 日本語の相対パスから日本語ファイルを読む関数 (なければ ``None``)。
    """
    if manifest.get("version") != 1:
        return manifest
    read_snapshot = read_snapshot or (lambda rel: read_text(snapshot_path(rel)))
    read_ja = read_ja or read_text
    files = manifest.get("files", {})

    for entry in files.values():
        if any(info["status"] in ("outdated", "removed") for info in entry["blocks"].values()):
            raise MigrationError(LEGACY_CHECK_ERROR)

    migrated = copy.deepcopy(manifest)
    mismatched: list[str] = []
    translated_new: list[str] = []
    for rel in sorted(files):
        entry = migrated["files"][rel]
        snapshot = read_snapshot(rel)
        if snapshot is None:
            mismatched.append(f"  {rel}: snapshot not found")
            continue
        blocks = parse(snapshot)
        if not entry_matches_blocks(entry, blocks):
            mismatched.append(f"  {rel}: blocks do not match the snapshot")
            continue
        new_idx = [i for i, b in enumerate(blocks)
                   if entry["blocks"][b.block_id]["status"] == "new"]
        for info in entry["blocks"].values():
            if info["status"] == "synced":
                info.pop("reason", None)
        if not new_idx:
            continue
        ja_text = read_ja(rel)
        ja_blocks = parse(ja_text) if ja_text is not None else None
        matches = match_blocks(blocks, ja_blocks) if ja_blocks is not None else []
        missing, stale = audit(blocks, ja_blocks, matches)
        for i in new_idx:
            info = entry["blocks"][blocks[i].block_id]
            if i in missing:
                info["status"] = "untranslated"
                info["reason"] = "missing"
            elif i in stale:
                info["status"] = "stale"
                info.pop("reason", None)
            else:
                translated_new.append(
                    f"  {rel}: {blocks[i].block_id} "
                    f"(en: L{blocks[i].start_line}, {_ja_lines(ja_blocks, matches, i)})"
                )

    if mismatched:
        raise MigrationError(
            "manifest.json (version 1) does not match the snapshots:\n"
            + "\n".join(mismatched) + "\n" + RESTORE_HINT
        )
    if translated_new:
        raise MigrationError(
            "manifest.json (version 1) has 'new' blocks that have a translation "
            "(a failed block left in English, or a translation fixed by hand):\n"
            + "\n".join(translated_new) + "\n"
            "Check each one. If the translation is right, mark the file with the "
            "sync-mark.py from before manifest version 2, then run again."
        )
    migrated["version"] = _manifest.MANIFEST_VERSION
    return migrated


# ---------------------------------------------------------------------------
# マニフェストとスナップショットの整合性の復旧 (6.4.2)
# ---------------------------------------------------------------------------

OK = "ok"
REPAIRED = "repaired"
WARNING = "warning"
ERROR = "error"


@dataclass(frozen=True)
class Consistency:
    """1 ファイルの整合性の確認の結果。"""

    status: str
    snapshot: str | None
    message: str = ""


def check_consistency(
    rel_path: str,
    entry: dict,
    snapshot: str | None,
    read_commit: Callable[[str, str], str | None],
) -> Consistency:
    """マニフェストのファイルとスナップショットが整合しているかを確かめる (6.4.2)。

    - スナップショットがない: 確かめない (``OK``。スナップショットのないファイルの扱いは
      各スクリプトによる。新規ページの確定の中断は ``sync-translate.py`` の 3a が片付ける)
    - スナップショットが ``upstream_commit`` の内容と全文で一致し、``blocks`` の
      キーと ``en_hash`` もその内容と一致する: ``OK`` (``blocks`` が一致しなければ
      ``ERROR``。マージの解決でブロックのエントリが欠けたマニフェストなど)
    - 一致せず、``blocks`` のキーと ``en_hash`` がその内容と一致する: ``REPAIRED``
      (``snapshot`` にその内容を入れて返す。書き込みは呼び出し側)
    - ``upstream_commit`` の内容を読めない: キーと ``en_hash`` がスナップショットと
      一致すれば ``WARNING``、一致しなければ ``ERROR``
    - それ以外: ``ERROR``
    """
    if snapshot is None:
        return Consistency(OK, None)
    commit = entry.get("upstream_commit") or ""
    upstream_path = entry.get("upstream_path", rel_path)
    content = read_commit(commit, upstream_path) if commit else None
    if content is not None:
        if content == snapshot:
            if entry_matches_blocks(entry, parse(content)):
                return Consistency(OK, snapshot)
            return Consistency(
                ERROR, snapshot,
                f"{rel_path}: manifest blocks do not match the snapshot",
            )
        if entry_matches_blocks(entry, parse(content)):
            return Consistency(
                REPAIRED, content, f"REPAIRED {rel_path} (snapshot restored to {commit})"
            )
        return Consistency(ERROR, snapshot, f"{rel_path}: manifest and snapshot disagree")
    if entry_matches_blocks(entry, parse(snapshot)):
        return Consistency(
            WARNING, snapshot,
            f"WARNING {rel_path}: cannot read {commit or '(no upstream_commit)'}:{upstream_path}; "
            "the manifest matches the snapshot, so it is used as is",
        )
    return Consistency(
        ERROR, snapshot,
        f"{rel_path}: manifest and snapshot disagree "
        f"(cannot read {commit or '(no upstream_commit)'}:{upstream_path})",
    )


@dataclass
class SnapshotCheck:
    """範囲内のファイルの整合性の確認の結果。"""

    snapshots: dict[str, str | None] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def verify_snapshots(
    manifest: dict,
    rel_paths: Iterable[str],
    read_commit: Callable[[str, str], str | None],
    *,
    write: bool,
) -> SnapshotCheck:
    """各ファイルの整合性を確かめ、スナップショットを返す (6.4.2)。

    ``REPAIRED`` のファイルは、``write`` で、かつどのファイルにもエラーがなければ、
    スナップショットを書き直す。
    ``write`` でなければ (``--dry-run`` と ``sync-status.py``) 書かずに、その内容を
    メモリの上のスナップショットとして返す。エラーのファイルは ``errors`` に入れる
    (呼び出し側は、そのファイルの監査と書き込みに進まずにエラー終了する)。

    Args:
        manifest: version 2 のマニフェスト。
        rel_paths: 確かめる日本語の相対パス (対象 SHA のツリーにあるもの)。
        read_commit: ``(commit, path)`` の内容を読む関数 (読めなければ ``None``)。
        write: 復旧したスナップショットを書くか。
    """
    result = SnapshotCheck()
    repairs: list[tuple[str, str, str]] = []
    for rel in rel_paths:
        entry = manifest["files"][rel]
        res = check_consistency(rel, entry, read_text(snapshot_path(rel)), read_commit)
        result.snapshots[rel] = res.snapshot
        if res.status == REPAIRED:
            repairs.append((rel, res.snapshot, res.message))
        elif res.status == WARNING:
            result.messages.append(res.message)
        elif res.status == ERROR:
            result.errors.append(res.message)
    # 書き直すのは、範囲内のすべてのファイルを確かめてエラーがなかったときだけ
    # (エラーで終わる実行は何も書かない。6.4.2)
    for rel, snapshot, message in repairs:
        if write and not result.errors:
            _manifest.atomic_write_text(snapshot_path(rel), snapshot)
            result.messages.append(message)
        else:
            result.messages.append(message[:-1] + "; not written)")
    return result


# ---------------------------------------------------------------------------
# 確定処理 (7.3 の処理フロー 2)
# ---------------------------------------------------------------------------

class FinalizeError(Exception):
    """確定処理を行えない (ブロックの ID が重複する、など)。"""


Pair = tuple[int, int, str]


@dataclass
class FinalizeResult:
    """確定処理の結果 (表示に使う)。"""

    rel_path: str
    block_count: int
    synced: list[tuple[str, str]] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    untranslated: list[tuple[str, str]] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    kept: int = 0
    shifted: int = 0
    text_changed: bool = False
    blocks: dict = field(default_factory=dict)
    unchanged: bool = False

    @property
    def layout_only(self) -> bool:
        """ブロックの変化も状態の変化もなく、並べ替え (ID のずれを含む) か空行だけが変わった。"""
        return (
            self.text_changed and not self.synced and not self.removed
            and not self.untranslated and not self.stale
        )


def plan_finalize(
    rel_path: str,
    old_entry: dict | None,
    old_text: str | None,
    new_text: str,
    ja_text: str | None,
    *,
    now: str,
    pairs: Iterable[Pair] | None = None,
    failed_ids: Iterable[str] = (),
) -> FinalizeResult:
    """確定処理の新しい ``blocks`` を作る (7.3 の処理フロー 2a-2e)。書き込まない。

    Args:
        rel_path: 日本語の相対パス。
        old_entry: マニフェストの現在のファイルエントリ (新規ページは ``None``)。
        old_text: スナップショット (新規ページは ``None``。旧側を空として扱う)。
        new_text: 対象版の英語。
        ja_text: 日本語 (対象版に合わせて書き換えた後のもの)。
        now: 確定の時刻 (新たに ``synced`` になったブロックの ``synced_at``)。
        pairs: 旧・新の組 ``(旧インデックス, 新インデックス, unchanged | edited)``。
            ``sync-translate.py`` は翻訳の前に決めた組を渡す。省略すると版間の
            対応づけ (5.5) の組を使う (曖昧な候補は組にしない)。
        failed_ids: 翻訳に失敗し、英語のまま書き出した新ブロックの ID (新規ページ。9.16)。
    """
    old_blocks = parse(old_text) if old_text is not None else []
    new_blocks = parse(new_text)
    ids = [b.block_id for b in new_blocks]
    if len(set(ids)) != len(ids):
        dup = sorted({i for i in ids if ids.count(i) > 1})
        raise FinalizeError(f"{rel_path}: duplicate block IDs: {', '.join(dup)}")
    if pairs is None:
        pairs = [(p.old, p.new, p.kind) for p in align_blocks(old_blocks, new_blocks).pairs]
    pairs = list(pairs)
    for o, n, _kind in pairs:
        # プログレスファイルから読んだ組 (9.16) が壊れていても、例外にせずに報告する
        if not (0 <= o < len(old_blocks) and 0 <= n < len(new_blocks)):
            raise FinalizeError(f"{rel_path}: block pair ({o}, {n}) is out of range")
    by_new = {n: (o, kind) for o, n, kind in pairs}
    paired_old = {o for o, _, _ in pairs}
    old_infos = (old_entry or {}).get("blocks", {})

    ja_blocks = parse(ja_text) if ja_text is not None else None
    matches = match_blocks(new_blocks, ja_blocks) if ja_blocks is not None else []
    missing, stale = audit(new_blocks, ja_blocks, matches)
    failed = set(failed_ids)

    result = FinalizeResult(rel_path=rel_path, block_count=len(new_blocks))
    blocks: dict[str, dict] = {}
    for n, b in enumerate(new_blocks):
        if b.block_id in failed:
            state: State = ("untranslated", "failed")
        elif n in missing:
            state = ("untranslated", "missing")
        elif n in stale:
            state = ("stale", None)
        else:
            state = SYNCED
        paired = by_new.get(n)
        old_info = old_infos.get(old_blocks[paired[0]].block_id) if paired else None
        old_state = block_state(old_info) if paired else None
        old_synced_at = old_info.get("synced_at") if old_info else None
        if paired and paired[1] == UNCHANGED and old_state == state:
            synced_at = old_synced_at
        elif state == SYNCED:
            synced_at = now
        else:
            synced_at = old_synced_at if paired else None
        info = {"type": b.block_type, "en_hash": compute_block_hash(b.lines),
                "status": state[0], "synced_at": synced_at}
        if state[0] == "untranslated":
            info["reason"] = state[1]
        blocks[b.block_id] = info

        english = "added" if not paired else ("edited" if paired[1] == EDITED else None)
        if state == SYNCED:
            if english:
                result.synced.append((b.block_id, english))
            elif old_state != SYNCED:
                result.synced.append((b.block_id, f"was {old_state[0]}"))
            else:
                result.kept += 1
                if old_blocks[paired[0]].block_id != b.block_id:
                    result.shifted += 1
        elif state[0] == "untranslated":
            result.untranslated.append((b.block_id, state[1]))
        else:
            result.stale.append(b.block_id)
    if len(blocks) != len(new_blocks):
        raise FinalizeError(f"{rel_path}: {len(new_blocks)} blocks but {len(blocks)} keys")
    result.removed = [old_blocks[o].block_id for o in range(len(old_blocks))
                      if o not in paired_old]
    result.blocks = blocks
    result.text_changed = old_text != new_text
    result.unchanged = (
        old_entry is not None and not result.text_changed and old_infos == blocks
    )
    return result


def finalize_file(
    manifest: dict,
    rel_path: str,
    *,
    upstream_path: str,
    target_sha: str,
    old_text: str | None,
    new_text: str,
    ja_text: str | None,
    now: str,
    pairs: Iterable[Pair] | None = None,
    failed_ids: Iterable[str] = (),
    dry_run: bool = False,
    skip_unchanged: bool = False,
    checkpoint: Callable[[str, str], None] | None = None,
) -> FinalizeResult:
    """確定処理 (7.3 の処理フロー 2)。

    :func:`plan_finalize` で作った ``blocks`` でファイルのエントリを置き換え、
    ``upstream_commit`` を対象 SHA にして、マニフェストを原子的に書き出す。その後で
    スナップショットを対象版の英語で上書きする (2f。中断したら次の実行の整合性の
    復旧がスナップショットを書く)。``dry_run`` では何も書かない。

    Args:
        skip_unchanged: 英語も状態も変わらないファイル (スナップショットが対象版と
            同じで、作り直した ``blocks`` が前と同じ。``result.unchanged``) を
            書かない (手動の mark)。
        checkpoint: 中断点 ``(name, path)`` を呼ぶ関数 (テストが中断を注入する。
            ``after_manifest_write`` と ``after_snapshot_write``)。
    """
    checkpoint = checkpoint or (lambda name, path: None)
    old_entry = manifest["files"].get(rel_path)
    result = plan_finalize(
        rel_path, old_entry, old_text, new_text, ja_text,
        now=now, pairs=pairs, failed_ids=failed_ids,
    )
    if dry_run or (skip_unchanged and result.unchanged):
        return result
    entry = dict(old_entry or {})
    entry["upstream_path"] = upstream_path
    entry["upstream_commit"] = target_sha
    entry["initialized_at"] = entry.get("initialized_at") or now
    entry["blocks"] = result.blocks
    manifest["files"][rel_path] = entry
    manifest["version"] = _manifest.MANIFEST_VERSION
    _manifest.save_manifest(manifest)
    checkpoint("after_manifest_write", rel_path)
    _manifest.atomic_write_text(snapshot_path(rel_path), new_text)
    checkpoint("after_snapshot_write", rel_path)
    return result
