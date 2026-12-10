#!/usr/bin/env python3
"""sync-translate.py の end-to-end テスト (SYNC-TEST-SPEC 4.7 TR、4.8 BC、4.9 RC)。

一時ディレクトリに英語版 (upstream) と日本語版のリポジトリを作り、
``sync-translate.py`` の ``main()`` を同じプロセスで実行する。AI は
``_call_ai`` (1 回の HTTP 呼び出し) の層で差し替える (``_ScriptedAI``)。
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from collections import Counter
from unittest import mock

from .test_sync_e2e import (  # noqa: E402
    EN,
    FIXED_NOW,
    INDEX,
    JA_FULL,
    JA_MISSING,
    MANIFEST,
    NAV,
    NEW_PAGE,
    PAGE,
    PROGRESS,
    SECOND,
    SNAP_DIR,
    _INDEX_JA,
    _NEW_TOPIC,
    _TOPIC7_EDITED,
    _TOPICS,
    _git,
    _head,
    _index_en,
    _Repos,
    _SimulatedCrash,
    _snapshot,
    _to_v1,
    _topic,
)

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _TOOL_ROOT)

NEXT_DAY = "2026-12-25T00:00:00Z"
FIRST = "intro/prose/0"
THIRD = "intro/prose/2"
INVALID = object()          # 解析できない応答

# =========================================================================
# 道具 (SYNC-TEST-SPEC 3.2)
# =========================================================================


class _ScriptedAI:
    """``_call_ai`` の層で差し替える AI の偽物。

    ``rules`` は ``(needle, response)`` の列。ブロックのテキスト (バッチでは
    ブロックごと、1 つずつの呼び出しではプロンプト全体) に ``needle`` を含む
    最初の規則の ``response`` を返す。``response`` は訳 (文字列)、``None``
    (呼び出しの失敗)、``INVALID`` (解析できない応答)、またはテキストを受け取る
    関数。バッチの呼び出しは、1 つでも失敗するブロックがあれば全体が失敗し、
    1 つでも ``INVALID`` があれば全体が解析できない応答になる (どちらも
    ブロックごとの呼び出しに切り替わる)。``batch=INVALID`` なら、バッチの応答を
    常に解析できないものにする。

    記録:
        calls: HTTP の呼び出しごとの ``{"kind", "model", "thinking", "prompt"}``。
        jobs: キャッシュに当たらずに訳したブロックの ``(種類, プロンプトの種類,
            パス, ブロック ID)``。「訳したブロックの数」はこの長さで数える。
        sent: 送ったブロックのテキスト (バッチは分けて、切り替え後の再送も含む)。
    """

    def __init__(self, rules=(), *, template: str = "訳文{n}。", batch=None) -> None:
        self.rules = list(rules)
        self.template = template
        self.batch = batch
        self.calls: list[dict] = []
        self.jobs: list[tuple[str, str, str, str]] = []
        self.sent: list[str] = []
        self.n = 0
        self.mod = None

    # ---- 応答 ----
    @staticmethod
    def _payload(text: str) -> str:
        """プロンプトの指示 (用語集を含む) を除いた部分。規則の needle はここで探す。"""
        cut = [text.find(m) for m in ("## セクション:", "## 翻訳対象の英語:", "## コードブロック:")]
        cut = [c for c in cut if c >= 0]
        return text[min(cut):] if cut else text

    def _respond(self, text: str):
        payload = self._payload(text)
        for needle, resp in self.rules:
            if needle in payload:
                if resp is not INVALID and callable(resp):
                    return resp(text)
                return resp
        return self._default(text)

    def _default(self, text: str) -> str:
        self.n += 1
        if "## コードブロック:\n" in text:
            code = text.split("## コードブロック:\n", 1)[1]
            code = code.split("\n\n## 参考: 現在の日本語版:", 1)[0]
            return "\n".join(
                line[:len(line) - len(line.lstrip())] + "# コメントの訳"
                if line.lstrip().startswith("#") else line
                for line in code.split("\n")
            )
        # 見出しの記号は残す (訳す英語は、プロンプトの最後の見出しの後にある)
        source = text
        for marker in ("## 翻訳対象の英語:\n", "## 新英語 (更新後):\n", "## 現在の英語:\n"):
            if marker in source:
                source = source.rsplit(marker, 1)[1]
        first = source.strip().split("\n")[0]
        m = re.match(r"^(=+ )", first)
        return (m.group(1) if m else "") + self.template.format(n=self.n)

    def call(self, info, prompt: str):
        is_batch = "\n===BLOCK_1===\n" in prompt
        self.calls.append({
            "kind": "batch" if is_batch else "single",
            "model": info[1],
            "thinking": self.mod._thinking_level if self.mod else None,
            "prompt": prompt,
        })
        if not is_batch:
            self.sent.append(prompt)
            out = self._respond(prompt)
            return None if out is INVALID else out
        texts = re.split(r"\n===BLOCK_\d+===\n", prompt)[1:]
        self.sent.extend(texts)
        if self.batch is INVALID:
            return "this response cannot be parsed"
        outs = [self._respond(t) for t in texts]
        if any(o is None for o in outs):
            return None
        if any(o is INVALID for o in outs):
            return "this response cannot be parsed"
        return "\n".join(f"===BLOCK_{i}===\n{o}" for i, o in enumerate(outs, 1))

    # ---- 記録 ----
    @staticmethod
    def _ptype(job, rules) -> str:
        if job.kind != "body":
            return job.kind
        if rules is not None:
            return "page"
        if "## 旧英語 (翻訳元)" in job.prompt:
            return "outdated_stale" if "新英語にある属性参照" in job.prompt else "outdated"
        if "## 現在の日本語翻訳 (古い)" in job.prompt:
            return "refresh"
        return "new"

    def patches(self, mod):
        self.mod = mod
        real = mod._Translator.translate
        ai = self

        def translate(tr, jobs, **kw):
            rules = kw.get("rules")
            for job in jobs:
                if tr.key(job, rules) not in tr.cache:
                    ai.jobs.append((job.kind, ai._ptype(job, rules), job.rel_path, job.block_id))
            return real(tr, jobs, **kw)

        return [mock.patch.object(mod, "_call_ai", self.call),
                mock.patch.object(mod._Translator, "translate", translate)]

    def ids(self) -> list[str]:
        return [j[3] for j in self.jobs]

    def types(self) -> dict[str, str]:
        return {j[3]: j[1] for j in self.jobs}


class _Writes:
    """原子的な書き込みの回数をパスごとに数える。"""

    def __init__(self) -> None:
        self.counts: Counter = Counter()

    def patches(self, mod):
        import _lib.manifest as manifest_mod
        real = manifest_mod.atomic_write_text

        def wrapped(path, text, *a, **k):
            self.counts[os.path.relpath(os.path.abspath(path))] += 1
            return real(path, text, *a, **k)

        return [mock.patch.object(manifest_mod, "atomic_write_text", wrapped),
                mock.patch.object(mod, "atomic_write_text", wrapped)]


def _crash_at(name: str, path: str | None = None, nth: int = 1):
    """``name`` (と ``path``) の中断点の ``nth`` 回目で中断する ``_checkpoint``。"""
    count = [0]

    def checkpoint(n, p):
        if n == name and (path is None or p == path):
            count[0] += 1
            if count[0] == nth:
                raise _SimulatedCrash(n)
    return checkpoint


class _Result:
    def __init__(self, out: str, err: str, code, ai: _ScriptedAI) -> None:
        self.out, self.err, self.code, self.ai = out, err, code, ai

    def __repr__(self) -> str:   # 失敗の表示用
        return f"code={self.code}\n--- stdout\n{self.out}\n--- stderr\n{self.err}"


def _translate(r: _Repos, *args: str, ai: _ScriptedAI | None = None,
               now: str = FIXED_NOW, crash=None, writes: _Writes | None = None,
               patches=None) -> _Result:
    """sync-translate.py を同じプロセスで新しくロードして ``main()`` を実行する。

    ``crash`` は ``_crash_at`` の引数のタプル。中断したら ``code`` は ``"crash"``。
    """
    ai = ai if ai is not None else _ScriptedAI()
    spec = importlib.util.spec_from_file_location(
        "sync_translate_tr", os.path.join(_TOOL_ROOT, "sync-translate.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out, err = io.StringIO(), io.StringIO()
    code = 0
    cwd = os.getcwd()
    os.chdir(r.ja)
    try:
        with contextlib.ExitStack() as stack:
            ps = ai.patches(mod) + [
                mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}),
                mock.patch("urllib.request.urlopen",
                           side_effect=AssertionError("network access in test")),
                mock.patch("time.sleep", lambda s: None),
                mock.patch.object(mod.signal, "signal", lambda *a: None),
                mock.patch.object(mod, "_now", lambda: now),
            ]
            if crash:
                ps.append(mock.patch.object(mod, "_checkpoint", _crash_at(*crash)))
            if writes is not None:
                ps += writes.patches(mod)
            if patches:
                ps += patches(mod)
            for p in ps:
                stack.enter_context(p)
            stack.enter_context(mock.patch.object(sys, "argv", ["sync-translate.py", *args]))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            try:
                mod.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
            except _SimulatedCrash:
                code = "crash"
    finally:
        os.chdir(cwd)
    return _Result(out.getvalue(), err.getvalue(), code, ai)


def _hash_files(r: _Repos, *rels: str) -> dict[str, str | None]:
    """マニフェスト、originals/、プログレスファイル、指定した JA のバイト列のハッシュ。"""
    out: dict[str, str | None] = dict(r.fingerprint())
    for rel in (PROGRESS, *rels):
        path = os.path.join(r.ja, rel)
        if os.path.exists(path):
            with open(path, "rb") as fh:
                out[rel] = hashlib.sha256(fh.read()).hexdigest()
        else:
            out[rel] = None
    return out


def _progress(r: _Repos) -> dict | None:
    path = os.path.join(r.ja, PROGRESS)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _commit_all(r: _Repos, msg: str = "translated") -> None:
    """翻訳の結果をコミットする (プログレスファイルは含めない)。"""
    _git(r.ja, "add", "-A", "--", ".", f":(exclude){PROGRESS}")
    _git(r.ja, "commit", "-q", "-m", msg)


def _block(r: _Repos, rel: str, bid: str) -> dict:
    return r.manifest()["files"][rel]["blocks"][bid]


def _edit(en: str, *pairs: tuple[str, str]) -> str:
    for old, new in pairs:
        assert old in en, old
        en = en.replace(old, new)
    return en


EN_TWO_EDITS = _edit(EN, ("First paragraph", "First edited paragraph"),
                     ("Third paragraph", "Third edited paragraph"))


# =========================================================================
# 4.7 translate — TR
# =========================================================================


class TestTranslateBasics(unittest.TestCase):
    """TR-01..10。"""

    def test_tr01_acceptance_edit_next_to_insert(self):
        """TR-01: 受け入れ条件 1。手直しした JA の行を保ち、もう一度の実行で訳すブロックは 0。"""
        ja = _INDEX_JA
        for k in range(8, 15):
            ja = ja.replace(f"補足 {k}。", f"補足 {k} です。")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({INDEX: (_index_en(_TOPICS), ja)})
            synced_at = {bid: b["synced_at"] for bid, b in
                         r.manifest()["files"][INDEX]["blocks"].items()}
            new_en = _index_en(_TOPICS[:7] + [_TOPIC7_EDITED, _NEW_TOPIC] + _TOPICS[8:])
            r.commit(r.up, {INDEX: new_en})
            sha = _head(r.up)
            res = _translate(r, "--branch", "translate/one")
            self.assertEqual(res.code, 0, res)
            self.assertEqual(res.ai.types(), {"topics/list_item/7": "outdated",
                                              "topics/list_item/8": "new"})
            prompt = next(t for t in res.ai.sent if "## 旧英語 (翻訳元)" in t)
            self.assertIn("Describes topic 7.", prompt)
            self.assertIn("トピック 7 の説明", prompt)
            self.assertNotIn("トピック 6 の説明", prompt)
            result = r.read(INDEX)
            for k in range(8, 15):
                self.assertIn(f"* xref:t{k}.adoc[トピック {k}]: トピック {k} の説明。\n"
                              f"補足 {k} です。\n", result)
            self.assertEqual(_snapshot(r, INDEX), new_en)
            entry = r.manifest()["files"][INDEX]
            self.assertEqual(entry["upstream_commit"], sha)
            self.assertEqual({b["status"] for b in entry["blocks"].values()}, {"synced"})
            for k in range(7):
                bid = f"topics/list_item/{k}"
                self.assertEqual(entry["blocks"][bid]["synced_at"], synced_at[bid])
            for k in range(9, 16):
                self.assertEqual(entry["blocks"][f"topics/list_item/{k}"]["synced_at"],
                                 synced_at[f"topics/list_item/{k - 1}"])
            self.assertEqual(entry["blocks"]["topics/list_item/7"]["synced_at"], FIXED_NOW)
            _commit_all(r)
            again = _translate(r, "--branch", "translate/two", "--upstream-ref", sha)
            self.assertEqual(again.code, 0, again)
            self.assertEqual(again.ai.jobs, [])
            self.assertIn("No changes found. Nothing to translate.", again.out)

    def test_tr02_handling_table(self):
        """TR-02: 扱いの表 (7.4 ステップ 8c) の 8 行と、参考にならない JA。"""
        # 編集したブロックは、識別子がなければ区間の中の 1 対 1 の位置でだけ組になる
        # (5.5 手順 6b) ため、ブロックごとにセクションを分ける
        sections = [
            ("Alpha", "Alpha keeps the `oc` client configuration."),        # unchanged × synced
            ("Bravo", "Bravo uses {ocp-version} with `virtctl`."),          # unchanged × stale
            ("Charlie", "Charlie needs the `kubectl` client."),             # unchanged × untranslated
            ("Delta", "Delta changes the `podman` settings."),              # edited × synced
            ("Echo", "Echo shows {product} and the `crictl` tool."),        # edited × stale
            ("Foxtrot", "Foxtrot handles the `skopeo` images."),            # edited × untranslated
            ("Golf", "Golf goes away with the `buildah` images."),          # deleted
            ("Hotel", "Hotel runs `helm` and `kustomize` and `argocd`."),   # edited × synced (参考にならない JA)
        ]
        old = "= T\n" + "".join(f"\n== {h}\n\n{p}\n" for h, p in sections)
        new = _edit(old, ("`podman` settings", "`podman` settings again"),
                    ("`crictl` tool", "`crictl` tool again"),
                    ("`skopeo` images", "`skopeo` images again"),
                    ("Golf goes away with the `buildah` images.\n\n", ""),
                    ("`argocd`", "`argocd` again"),
                    ("configuration.\n", "configuration.\n\nIndia arrives with `tekton`.\n"))
        ja_paras = {
            "Alpha": "`oc` クライアントの設定を保つ Alpha。",
            "Bravo": "`virtctl` と 4.18 を使う Bravo。",
            "Charlie": None,
            "Delta": "`podman` の設定を変える Delta。",
            "Echo": "製品と `crictl` を示す Echo。",
            "Foxtrot": "Foxtrot handles the `skopeo` images.",
            "Golf": "`buildah` のイメージが消える Golf。",
            "Hotel": "`ansible` と `terraform` と `packer` を実行する。",
        }
        ja = "= T\n" + "".join(
            f"\n== {h} の節\n" + (f"\n{ja_paras[h]}\n" if ja_paras[h] else "")
            for h, _ in sections)
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (old, ja)})
            self.assertEqual(_block(r, PAGE, "charlie/prose/0")["status"], "untranslated")
            r.set_status(PAGE, {"bravo/prose/0": {"status": "stale"},
                                "echo/prose/0": {"status": "stale"},
                                "foxtrot/prose/0": {"status": "untranslated", "reason": "failed"}})
            r.commit(r.up, {PAGE: new})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertEqual(res.ai.types(), {
                "bravo/prose/0": "refresh",
                "charlie/prose/0": "new",
                "delta/prose/0": "outdated",
                "echo/prose/0": "outdated_stale",
                "foxtrot/prose/0": "new",
                "hotel/prose/0": "new",       # JA が参考にならないため英語から訳す
                "alpha/prose/1": "new",       # 追加
            })
            self.assertIn("REMOVED     golf/prose/0", res.out)
            result = r.read(PAGE)
            self.assertIn("`oc` クライアントの設定を保つ Alpha。", result)
            self.assertNotIn("`buildah`", result)
            self.assertNotIn("Foxtrot handles", result)
            self.assertNotIn("`ansible`", result)

    def test_tr03_failed_english_is_not_used_as_reference(self):
        """TR-03: 新規ページで英語のまま残った失敗ブロックが upstream で編集される。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {NEW_PAGE: EN})
            first = _translate(r, "--branch", "translate/one",
                               ai=_ScriptedAI([("StorageClass", None)]))
            self.assertEqual(first.code, 1, first)
            self.assertIn("Second paragraph about `StorageClass`", r.read(NEW_PAGE))
            os.remove(os.path.join(r.ja, PROGRESS))
            _commit_all(r)
            r.commit(r.up, {NEW_PAGE: _edit(EN, ("Second paragraph", "Second edited paragraph"))})
            res = _translate(r, "--branch", "translate/two")
            self.assertEqual(res.code, 0, res)
            self.assertEqual(res.ai.types(), {SECOND: "new"})
            prompt = res.ai.sent[0]
            self.assertNotIn("現在の日本語翻訳", prompt)
            self.assertNotIn("Second paragraph about", prompt.split("## 翻訳対象の英語:")[0])

    def test_tr04_hold_page_is_left_unchanged(self):
        """TR-04: HOLD のページはバイト単位で変わらない。"""
        hold = "modules/m/pages/hold.adoc"
        old = "= H\n\n== S\n\nUse oc first.\n\nThen continue.\n\nRun virtctl next.\n"
        new = "= H\n\n== S\n\nThen continue.\n\nUse oc first.\n\nRun virtctl next.\n"
        ja = "= H\n\n== S\n\noc を使います。\n続けます。\nさらに続けます。\n\nvirtctl を実行します。\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({hold: (old, ja)})
            r.commit(r.up, {hold: new})
            before = r.fingerprint()
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 1, res)
            self.assertIn("HOLD", res.out)
            self.assertEqual(r.read(hold), ja)
            self.assertEqual(r.fingerprint(), before)
            self.assertIsNotNone(_progress(r))
            self.assertEqual(res.ai.jobs, [])

    def test_tr05_failed_call_leaves_the_page_unchanged(self):
        """TR-05: 2 ブロックの編集のうち 1 つの呼び出しが失敗。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            before = _hash_files(r, PAGE)
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("Third edited", None)]))
            self.assertEqual(res.code, 1, res)
            self.assertIn("  INCOMPLETE  1 block failed; JA left unchanged", res.out)
            after = _hash_files(r, PAGE)
            for key in before:
                if key != PROGRESS:
                    self.assertEqual(after[key], before[key], key)
            progress = _progress(r)
            self.assertEqual(progress["files"][PAGE]["stage"], "pending")
            self.assertEqual(len(progress["cache"]), 1)
            self.assertEqual(list(progress["cache"].values())[0].count("訳文"), 1)

            res2 = _translate(r, "--resume")
            self.assertEqual(res2.code, 0, res2)
            self.assertEqual(res2.ai.ids(), [THIRD])
            self.assertEqual(set(r.statuses().values()), {"synced"})
            self.assertNotIn("edited paragraph", r.read(PAGE))
            self.assertIsNone(_progress(r))

    def test_tr06_acceptance_resume_after_upstream_moves(self):
        """TR-06: 受け入れ条件 2。挿入と並べ替えのあるページで 1 ブロック失敗、
        upstream/main を進めてから --resume。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({INDEX: (_index_en(_TOPICS), _INDEX_JA)})
            topics = list(_TOPICS)
            topics[10], topics[11] = topics[11], topics[10]
            new_en = _index_en(topics[:3] + [_NEW_TOPIC] + topics[3:7]
                               + [_TOPIC7_EDITED] + topics[8:])
            r.commit(r.up, {INDEX: new_en})
            sha = _head(r.up)
            before = _hash_files(r, INDEX)
            topic7 = ("in more detail", lambda t: "xref:t7.adoc[トピック 7]: 詳しい説明。")
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("Describes the new topic", None), topic7]))
            self.assertEqual(res.code, 1, res)
            after = _hash_files(r, INDEX)
            for key in before:
                if key != PROGRESS:
                    self.assertEqual(after[key], before[key], key)
            r.commit(r.up, {INDEX: _index_en(_TOPICS + [_topic(99)])})
            res2 = _translate(r, "--resume", now=NEXT_DAY, ai=_ScriptedAI([
                ("Describes the new topic", lambda t: "xref:new.adoc[新しいトピック]: 説明。"),
                topic7]))
            self.assertEqual(res2.code, 0, res2)
            self.assertIn(f"NOTE        upstream/main is now {_head(r.up)[:12]}", res2.out)
            self.assertEqual(res2.ai.ids(), ["topics/list_item/3"])
            self.assertFalse(any("in more detail" in t for t in res2.ai.sent))
            result = r.read(INDEX)
            order = [int(m) for m in re.findall(r"xref:t(\d+)\.adoc", result)]
            self.assertEqual(order, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 10, 12, 13, 14])
            self.assertIn("* xref:t2.adoc[トピック 2]: トピック 2 の説明。\n補足 2。\n\n"
                          "* xref:new.adoc[新しいトピック]: 説明。\n\n"
                          "* xref:t3.adoc[トピック 3]", result)
            self.assertIn("* xref:t7.adoc[トピック 7]: 詳しい説明。\n", result)
            self.assertNotIn("t99", result)
            self.assertEqual(_snapshot(r, INDEX), new_en)
            self.assertEqual(r.manifest()["files"][INDEX]["upstream_commit"], sha)
            self.assertIsNone(_progress(r))

    def test_tr07_resume_with_other_paths_or_ref(self):
        """TR-07: --resume で別の paths か --upstream-ref を渡すとエラー。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            _translate(r, "--branch", "translate/test", ai=_ScriptedAI([("Third", None)]))
            first_sha = _head(r.up)
            r.commit(r.up, {"modules/m/pages/other.adoc": "= O\n\nOther.\n"})
            for args in (("--resume", "modules/m/pages"),
                         ("--resume", "--upstream-ref", _head(r.up))):
                res = _translate(r, *args)
                self.assertEqual(res.code, 1, res)
                self.assertIn("--resume continues the recorded run", res.err)
                self.assertIn(first_sha, res.err)
                self.assertEqual(res.ai.calls, [])
            # 同じ SHA と範囲を明示するのは許す
            res = _translate(r, "--resume", "--upstream-ref", first_sha, "modules")
            self.assertEqual(res.code, 0, res)

    def test_tr09_model_or_thinking_change_misses_cache(self):
        """TR-09: --resume でモデルだけ / thinking level だけを変える。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = _Repos(os.path.join(tmp, "base"))
            base.init_pages({PAGE: (EN, JA_FULL)})
            base.commit(base.up, {PAGE: EN_TWO_EDITS})
            for args, note in ((("--model", "other-model"), "model other-model is used"),
                               (("--thinking-level", "high"), "thinking level high is used")):
                r = base.clone(os.path.join(tmp, args[0].strip("-")))
                first = _translate(r, "--branch", "translate/test",
                                   ai=_ScriptedAI([("Third", None)]))
                self.assertEqual(first.code, 1, first)
                self.assertEqual(len(_progress(r)["cache"]), 1)
                res = _translate(r, "--resume", *args)
                self.assertEqual(res.code, 0, res)
                self.assertIn(f"NOTE        {note}", res.out)
                self.assertEqual(sorted(res.ai.ids()), [FIRST, THIRD])
                if args[0] == "--model":
                    self.assertEqual({c["model"] for c in res.ai.calls}, {"other-model"})
                else:
                    self.assertEqual({c["thinking"] for c in res.ai.calls}, {"high"})

    def test_tr10_failed_block_of_new_page(self):
        """TR-10: 新規ページで 1 ブロック失敗。英語のまま書き出し、untranslated (failed)。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {NEW_PAGE: EN.replace("= Title", "= Another")})
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("StorageClass", None)]))
            self.assertEqual(res.code, 1, res)
            self.assertIn("Second paragraph about `StorageClass` objects.", r.read(NEW_PAGE))
            info = _block(r, NEW_PAGE, SECOND)
            self.assertEqual((info["status"], info["reason"]), ("untranslated", "failed"))
            self.assertEqual({k for k, v in r.statuses(NEW_PAGE).items() if v != "synced"},
                             {SECOND})
            # 同じ起動では訳し直さない
            self.assertEqual(res.ai.ids().count(SECOND), 1)
            self.assertIsNotNone(_progress(r))

            res2 = _translate(r, "--resume")
            self.assertEqual(res2.code, 0, res2)
            self.assertEqual(res2.ai.ids(), [SECOND])
            info = _block(r, NEW_PAGE, SECOND)
            self.assertEqual(info["status"], "synced")
            self.assertNotIn("reason", info)       # TR-42
            self.assertNotIn("StorageClass` objects.", r.read(NEW_PAGE))
            self.assertIsNone(_progress(r))



ANTORA_EN = "name: cookbook\ntitle: Cookbook\nversion: ~\nnav:\n- modules/m/nav.adoc\n"
ANTORA_JA = "name: cookbook-ja\ntitle: Cookbook\nversion: ~\nnav:\n- modules/m/nav.adoc\n"
NAV_EN = "* xref:p.adoc[Page]\n"
NAV_JA = "* xref:p.adoc[ページ]\n"
PLAYBOOK = ("site:\n  title: Cookbook\n  start_page: cookbook::index.adoc\n"
            "asciidoc:\n  attributes:\n    ocp-version: '4.18'\n")


def _site(r: _Repos, pages: dict[str, tuple[str, str]] | None = None,
          extra_up: dict[str, str] | None = None, extra_ja: dict[str, str] | None = None) -> None:
    """antora.yml、playbook、管理対象の nav.adoc とページのある状態を作る。"""
    pages = dict(pages or {PAGE: (EN, JA_FULL)})
    pages.setdefault(NAV, (NAV_EN, NAV_JA))
    r.commit(r.up, {"antora.yml": ANTORA_EN, "antora-playbook.yml": PLAYBOOK,
                    **{rel: en for rel, (en, _) in pages.items()}, **(extra_up or {})})
    r.commit(r.ja, {"antora.yml": ANTORA_JA,
                    "antora-playbook.yml": PLAYBOOK.replace("cookbook::", "cookbook-ja::")
                    + "    build-date: '@'\n",
                    **{rel: ja for rel, (_, ja) in pages.items()}, **(extra_ja or {})})
    r.run_script("sync-init.py", *pages)
    r.commit(r.ja, {}, "init manifest")


class TestTranslatePagesAndNav(unittest.TestCase):
    """TR-11..21。"""

    def test_tr11_untracked_ja_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.ja, {NEW_PAGE: "= 手で訳したページ\n"})
            r.commit(r.up, {NEW_PAGE: EN})
            res = _translate(r, "--branch", "translate/test")
            self.assertIn(f"UNTRACKED   {NEW_PAGE} (JA exists; register it with sync-init.py)",
                          res.out)
            self.assertEqual(r.read(NEW_PAGE), "= 手で訳したページ\n")
            self.assertEqual(res.ai.jobs, [])
            self.assertNotIn(NEW_PAGE, r.manifest()["files"])

    def test_tr12_nav_only_change(self):
        """TR-12: nav.adoc だけが変わる (表示テキストのない xref の追加)。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            r.commit(r.up, {NAV: NAV_EN + "* xref:q.adoc[]\n"})
            sha = _head(r.up)
            writes = _Writes()
            res = _translate(r, "--branch", "translate/test", writes=writes)
            self.assertEqual(res.code, 0, res)
            self.assertNotIn(f"{PAGE}:", res.out)
            self.assertEqual(writes.counts[NAV], 1)
            self.assertEqual(writes.counts[PAGE], 0)
            self.assertEqual(res.ai.jobs, [])
            self.assertEqual(r.read(NAV), NAV_JA + "* xref:q.adoc[]\n")
            self.assertIn(f"NAV SYNC    {NAV}: +1 xref lines added", res.out)
            self.assertEqual(_snapshot(r, NAV), NAV_EN + "* xref:q.adoc[]\n")
            self.assertEqual(r.manifest()["files"][NAV]["upstream_commit"], sha)
            self.assertIn("1 nav files updated", res.out)

    def test_tr13_changed_labels_of_the_same_target(self):
        """TR-13: 同じ参照先の表示テキストの変化 (空→文字列、文字列→別、文字列→空)。"""
        old = ("* xref:a.adoc[]\n* xref:b.adoc[Bee]\n* xref:c.adoc[Sea]\n"
               "* xref:d.adoc[Dee]\n** xref:d.adoc[Dee again]\n")
        ja = ("* xref:a.adoc[]\n* xref:b.adoc[ビー]\n* xref:c.adoc[シー]\n"
              "* xref:d.adoc[ディー]\n** xref:d.adoc[もう一度ディー]\n")
        new = ("* xref:a.adoc[Ay]\n* xref:b.adoc[Bee two]\n* xref:c.adoc[]\n"
               "* xref:d.adoc[Dee]\n** xref:d.adoc[Dee once more]\n")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r, {PAGE: (EN, JA_FULL), NAV: (old, ja)})
            r.commit(r.up, {NAV: new})
            ai = _ScriptedAI([("Ay", "エー"), ("Bee two", "ビー 2"), ("Dee once more", "さらにディー")])
            res = _translate(r, "--branch", "translate/test", ai=ai)
            self.assertEqual(res.code, 0, res)
            self.assertEqual(sorted(res.ai.ids()), ["a.adoc#0", "b.adoc#0", "d.adoc#1"])
            self.assertEqual({j[0] for j in res.ai.jobs}, {"nav"})
            self.assertEqual(r.read(NAV), (
                "* xref:a.adoc[エー]\n* xref:b.adoc[ビー 2]\n* xref:c.adoc[]\n"
                "* xref:d.adoc[ディー]\n** xref:d.adoc[さらにディー]\n"))

    def test_tr14_failed_nav_label(self):
        """TR-14: 表示テキストの翻訳が失敗したら nav.adoc を書き換えず、--resume で訳す。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            r.commit(r.up, {NAV: NAV_EN + "* xref:q.adoc[Queue]\n"})
            res = _translate(r, "--branch", "translate/test", ai=_ScriptedAI([("Queue", None)]))
            self.assertEqual(res.code, 1, res)
            self.assertIn(f"INCOMPLETE  {NAV} (1 label failed; nav.adoc left unchanged)", res.out)
            self.assertEqual(r.read(NAV), NAV_JA)
            res2 = _translate(r, "--resume", ai=_ScriptedAI([("Queue", "キュー")]))
            self.assertEqual(res2.code, 0, res2)
            self.assertEqual(r.read(NAV), NAV_JA + "* xref:q.adoc[キュー]\n")
            self.assertIsNone(_progress(r))

    def test_tr15_new_module(self):
        """TR-15: 新規モジュール。nav.adoc の書き込みは 1 回、antora.yml に追加。"""
        new_nav = "modules/new/nav.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            r.commit(r.up, {
                new_nav: "* xref:a.adoc[Alpha]\n",
                "modules/new/pages/a.adoc": "= Alpha\n\nAlpha page about `oc`.\n",
                "modules/new/images/x.png": "png",
                "antora.yml": ANTORA_EN + "- modules/new/nav.adoc\n",
            })
            writes = _Writes()
            res = _translate(r, "--branch", "translate/test", writes=writes)
            self.assertEqual(res.code, 0, res)
            self.assertEqual(writes.counts[new_nav], 1)
            self.assertIn(f"NAV SYNC    {new_nav}: created (new module)", res.out)
            self.assertTrue(r.read(new_nav).startswith("* xref:a.adoc[訳文"))
            self.assertTrue(os.path.exists(os.path.join(r.ja, "modules/new/pages/a.adoc")))
            self.assertTrue(os.path.exists(os.path.join(r.ja, "modules/new/images/x.png")))
            self.assertIn("- modules/new/nav.adoc", r.read("antora.yml"))
            self.assertIn("name: cookbook-ja", r.read("antora.yml"))
            self.assertIn("ANTORA      antora.yml: +1 module added (new)", res.out)
            # 作った nav.adoc は新規ページと同じく登録する (check が NEW PAGE と言い続けない)
            self.assertEqual(_snapshot(r, new_nav), "* xref:a.adoc[Alpha]\n")
            self.assertIn(new_nav, r.manifest()["files"])

    def test_tr16_kept_blocks_are_not_rewritten(self):
        """TR-16: 保持するブロックには用語の修正も書式整形も当てない。"""
        en = ("= T\n\n== Overview\n\nAlpha paragraph about `oc` namespaces.\n\n"
              "== Steps\n\n. Run the command:\n+\n[source,bash]\n----\n# Create the VM\n"
              "oc apply -f vm.yaml\n----\n\n== Usage\n\nBravo paragraph about `virtctl`.\n")
        ja = ("= T\n\n== 全体の説明\n\n`oc` の名前空間（例）について。\n\n"
              "== 手順\n\n. コマンドを実行します:\n+\n[source,bash]\n----\n# VM を作成します\n"
              "oc apply -f vm.yaml\n----\n\n== 使い方\n\n`virtctl` に関する段落。\n")
        new = _edit(en, ("== Steps", "== Procedure"), ("Bravo paragraph", "Bravo edited paragraph"))
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja)})
            r.commit(r.up, {PAGE: new})
            ai = _ScriptedAI([("Procedure", "手順の節"),
                              ("Bravo edited", "名前空間（例）でIPを使う。")])
            res = _translate(r, "--branch", "translate/test", ai=ai)
            self.assertEqual(res.code, 0, res)
            result = r.read(PAGE)
            self.assertIn("== 全体の説明\n\n`oc` の名前空間（例）について。\n", result)
            self.assertIn(". コマンドを実行します:\n+\n[source,bash]\n----\n# VM を作成します\n", result)
            self.assertIn("namespace (例) で IP を使う。", result)
            line = result.split("\n").index("== 全体の説明") + 1
            self.assertIn(f"TERMCHECK   {PAGE}:{line} 「全体の説明」→ 概要 (heading)", res.out)

    DUP = "これは十分に長い日本語の段落で、重複の判定の対象になる長さです。"

    def _dup_repos(self, tmp: str) -> _Repos:
        # EN の言い回しが近いと重複とみなさない (9.30) ため、内容の異なる 2 段落
        en = ("= T\n\n== S\n\nAlpha describes how the `oc` client logs in to a cluster.\n\n"
              "Bravo lists every `virtctl` subcommand with its flags and defaults.\n")
        ja = f"= T\n\n== S\n\n{self.DUP}\n\n`virtctl` クライアントの段落。\n"
        r = _Repos(tmp)
        r.init_pages({PAGE: (en, ja)})
        r.commit(r.up, {PAGE: _edit(en, ("Bravo lists", "Bravo edited lists"))})
        return r

    def test_tr17_duplicate_of_kept_block_is_retranslated(self):
        """TR-17: 今回訳したブロックが保持したブロックと同じ訳になる。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = self._dup_repos(tmp)
            answers = iter([self.DUP, "`virtctl` クライアントを詳しく説明する段落。"])
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("Bravo edited", lambda t: next(answers))]))
            self.assertEqual(res.code, 0, res)
            self.assertEqual([j[:2] for j in res.ai.jobs], [("body", "outdated"), ("dup", "dup")])
            self.assertEqual({j[3] for j in res.ai.jobs}, {"s/prose/1"})
            self.assertIn("RETRANSLATE s/prose/1", res.out)
            result = r.read(PAGE)
            self.assertEqual(result.count(self.DUP), 1)
            self.assertIn("詳しく説明する段落。", result)

    def test_tr18_failed_duplicate_retranslation(self):
        """TR-18: 重複の訳し直しが失敗したら INCOMPLETE で何も変えない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = self._dup_repos(tmp)
            before = _hash_files(r, PAGE)
            answers = iter([self.DUP, None])
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("Bravo edited", lambda t: next(answers))]))
            self.assertEqual(res.code, 1, res)
            self.assertIn("INCOMPLETE", res.out)
            after = _hash_files(r, PAGE)
            for key in before:
                if key != PROGRESS:
                    self.assertEqual(after[key], before[key], key)

    def test_tr19_kept_heading_matching_another_glossary_entry(self):
        """TR-19: 保持する見出しが別の見出しの用語集の訳と同じなら WARNING だけ。"""
        en = "= T\n\n== Setup\n\nAlpha paragraph about `oc`.\n\n== Usage\n\nBravo paragraph about `virtctl`.\n"
        ja = "= T\n\n== 前提条件\n\n`oc` の段落。\n\n== 使い方\n\n`virtctl` の段落。\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja)})
            r.commit(r.up, {PAGE: _edit(en, ("Bravo paragraph", "Bravo edited paragraph"))})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertIn("  WARNING     setup/section_header/0  (heading may belong to "
                          "another section (review needed))", res.out)
            self.assertIn("== 前提条件\n", r.read(PAGE))
            self.assertEqual(res.ai.ids(), ["usage/prose/0"])

    def test_tr20_incomplete_and_hold_pages_are_not_postfixed(self):
        """TR-20: INCOMPLETE と HOLD のページはステップ 11 でも変わらない。"""
        hold = "modules/m/pages/hold.adoc"
        hold_old = ("= H\n\n== S\n\nUse oc first.\n\nThen continue.\n\nRun virtctl next.\n\n"
                    "NOTE: Keep `oc` handy.\n")
        hold_new = ("= H\n\n== S\n\nThen continue.\n\nUse oc first.\n\nRun virtctl next.\n\n"
                    "NOTE: Keep `oc` handy.\n")
        hold_ja = ("= H\n\n== S\n\noc を使います。\n続けます。\nさらに続けます。\n\n"
                   "virtctl を実行します。\n\n注記: `oc` を手元に置きます。\n\n== S\n\n重複した節。\n")
        inc_en = EN + "\nNOTE: Remember the `virtctl` settings.\n"
        inc_ja = (JA_FULL + "\n注記: `virtctl` の設定を覚えておきます。\n"
                  "\n== はじめに\n\n重複した節の段落。\n")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (inc_en, inc_ja), hold: (hold_old, hold_ja),
                          INDEX: (_index_en(_TOPICS), _INDEX_JA)})
            r.commit(r.up, {PAGE: _edit(inc_en, ("First paragraph", "First edited paragraph")),
                            hold: hold_new,
                            INDEX: _index_en(_TOPICS[:7] + [_TOPIC7_EDITED] + _TOPICS[8:])})
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("First edited", None)]))
            self.assertEqual(res.code, 1, res)
            self.assertIn("HOLD", res.out)
            self.assertIn("INCOMPLETE", res.out)
            self.assertIn(f"{INDEX}:", res.out)
            self.assertEqual(r.read(PAGE), inc_ja)
            self.assertEqual(r.read(hold), hold_ja)

    def test_tr21_unprocessed_page_admonition_is_restored(self):
        """TR-21: 今回処理しないページの日本語のアドモニションキーワードを英語に戻す。"""
        other = "modules/m/pages/other.adoc"
        # 段落の Note: (EN) と 注: (JA) は監査で組になるため、このページは処理しない
        en_o = "= O\n\nNote: Remember `oc`.\n\nExample output:\n----\nNAME\n----\n"
        ja_o = "= O\n\n注: `oc` を覚えておきます。\n\n出力例:\n----\nNAME\n----\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), other: (en_o, ja_o)})
            r.commit(r.up, {PAGE: _edit(EN, ("First paragraph", "First edited paragraph"))})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertNotIn(f"\n{other}:\n", res.out)
            self.assertEqual(r.read(other), "= O\n\nNote: `oc` を覚えておきます。\n\n"
                             "出力例:\n[source,text]\n----\nNAME\n----\n")
            self.assertIn(f"POSTFIX     {other}", res.out)


class TestTranslateAssetsAndConfig(unittest.TestCase):
    """TR-22..30。"""

    def test_tr22_image_only_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            img = "modules/m/images/a.png"
            _site(r, extra_up={img: "old"}, extra_ja={img: "old"})
            r.commit(r.up, {img: "new"})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertNotIn("No changes found", res.out)
            self.assertEqual(r.read(img), "new")
            self.assertIn(f"IMAGE SYNC  {img}: updated from upstream", res.out)
            self.assertIn("1 images copied", res.out)

    def test_tr23_bc21_antora_only_change(self):
        """TR-23 / BC-21: antora.yml の title だけが変わる。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            r.commit(r.up, {"antora.yml": ANTORA_EN.replace("title: Cookbook", "title: Field Guide")
                            .replace("version: ~", "version: '2.0'")})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertNotIn("No changes found", res.out)
            antora = r.read("antora.yml")
            self.assertIn("title: Field Guide", antora)
            self.assertIn("version: '2.0'", antora)
            self.assertIn("name: cookbook-ja", antora)
            self.assertIn("ANTORA      antora.yml: updated from upstream", res.out)
            self.assertIn("antora.yml updated", res.out)

    PDF = "modules/appendix/attachments/ocp-virt-cookbook_ja.pdf"
    APPENDIX = "modules/appendix/pages/index.adoc"

    def test_tr24_generated_pdf_is_kept_in_a_normal_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r, {PAGE: (EN, JA_FULL), self.APPENDIX: ("= A\n\nAppendix.\n", "= A\n\n付録。\n")},
                  extra_ja={self.PDF: "pdf"})
            r.commit(r.up, {PAGE: _edit(EN, ("First paragraph", "First edited paragraph"))})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertEqual(r.read(self.PDF), "pdf")
            self.assertNotIn("WARNING     " + self.PDF, res.out)
            self.assertNotIn(self.PDF, res.out)

    def test_tr25_appendix_module_deleted_upstream(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r, {PAGE: (EN, JA_FULL), self.APPENDIX: ("= A\n\nAppendix.\n", "= A\n\n付録。\n")},
                  extra_ja={self.PDF: "pdf"})
            _git(r.up, "rm", "-q", self.APPENDIX)
            r.commit(r.up, {})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertEqual(r.read(self.PDF), "pdf")
            self.assertFalse(os.path.exists(os.path.join(r.ja, self.APPENDIX)))
            self.assertNotIn(self.APPENDIX, r.manifest()["files"])
            self.assertIn(f"WARNING     {self.PDF} kept (generated by CI)", res.out)

    def test_tr26_image_read_failure_deletes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            img, stale = "modules/m/images/a.png", "modules/m/images/stale.png"
            _site(r, extra_up={img: "old"}, extra_ja={img: "old", stale: "x"})
            r.commit(r.up, {img: "new"})

            def patches(mod):
                real = mod.git_show_binary
                return [mock.patch.object(
                    mod, "git_show_binary",
                    lambda ref, p: None if p == img else real(ref, p))]

            res = _translate(r, "--branch", "translate/test", patches=patches)
            self.assertEqual(res.code, 1, res)
            self.assertIn(f"ERROR       {img} (cannot read at", res.out)
            self.assertTrue(os.path.exists(os.path.join(r.ja, stale)))
            self.assertEqual(r.read(img), "old")
            self.assertIsNotNone(_progress(r))

    def test_tr27_tree_listing_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), INDEX: (_index_en(_TOPICS), _INDEX_JA)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            before = _hash_files(r, PAGE, INDEX)

            def patches(mod):
                def fail(*a, **k):
                    raise mod.GitError("git ls-tree failed: boom")
                return [mock.patch.object(mod, "git_ls_tree_checked", fail)]

            res = _translate(r, "--branch", "translate/test", patches=patches)
            self.assertEqual(res.code, 1, res)
            self.assertIn("cannot list files at", res.err)
            self.assertEqual(_hash_files(r, PAGE, INDEX), before)
            self.assertEqual(_git(r.ja, "branch", "--list", "translate/test"), "")

    def test_tr28_deleted_page_without_ja(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), INDEX: (_index_en(_TOPICS), _INDEX_JA)})
            _git(r.ja, "rm", "-q", INDEX)
            r.commit(r.ja, {}, "remove JA")
            _git(r.up, "rm", "-q", INDEX)
            r.commit(r.up, {})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertNotIn(INDEX, r.manifest()["files"])
            self.assertIsNone(_snapshot(r, INDEX))

    def test_tr29_playbook_only_in_full_runs(self):
        """TR-29: antora-playbook.yml は範囲を指定しない実行だけで同期する。"""
        changed = PLAYBOOK.replace("'4.18'", "'4.20'")
        with tempfile.TemporaryDirectory() as tmp:
            base = _Repos(os.path.join(tmp, "base"))
            _site(base)
            base.commit(base.up, {"antora-playbook.yml": changed,
                                  PAGE: EN_TWO_EDITS})
            # 範囲を指定した実行と、その --resume
            r = base.clone(os.path.join(tmp, "scoped"))
            res = _translate(r, "--branch", "translate/test", "modules/m",
                             ai=_ScriptedAI([("Third edited", None)]))
            self.assertEqual(res.code, 1, res)
            self.assertIn("'4.18'", r.read("antora-playbook.yml"))
            res = _translate(r, "--resume")
            self.assertEqual(res.code, 0, res)
            self.assertIn("'4.18'", r.read("antora-playbook.yml"))
            self.assertNotIn("PLAYBOOK", res.out)
            # 範囲を指定しない実行
            r = base.clone(os.path.join(tmp, "full"))
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            playbook = r.read("antora-playbook.yml")
            self.assertIn("'4.20'", playbook)
            self.assertIn("build-date: '@'", playbook)
            self.assertIn("cookbook-ja::index.adoc", playbook)
            self.assertIn("playbook updated", res.out)

    def test_tr30_scoped_resume_stays_in_scope(self):
        """TR-30: 範囲を指定した実行の --resume は範囲の外を変えない。"""
        other = "modules/n/pages/o.adoc"
        later = "modules/n/pages/later.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), other: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS, other: EN_TWO_EDITS})
            res = _translate(r, "--branch", "translate/test", "modules/m",
                             ai=_ScriptedAI([("Third edited", None)]))
            self.assertEqual(res.code, 1, res)
            r.commit(r.up, {later: "= Later\n\nLater page.\n"})
            commit = r.manifest()["files"][other]["upstream_commit"]
            res = _translate(r, "--resume")
            self.assertEqual(res.code, 0, res)
            self.assertEqual(r.read(other), JA_FULL)
            self.assertEqual(_snapshot(r, other), EN)
            self.assertEqual(set(r.statuses(other).values()), {"synced"})
            self.assertEqual(r.manifest()["files"][other]["upstream_commit"], commit)
            self.assertFalse(os.path.exists(os.path.join(r.ja, later)))



def _load():
    spec = importlib.util.spec_from_file_location(
        "sync_translate_lib", os.path.join(_TOOL_ROOT, "sync-translate.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


EN_THREE_EDITS = _edit(EN_TWO_EDITS, ("Second paragraph", "Second edited paragraph"))


class TestTranslateCacheAndFailures(unittest.TestCase):
    """TR-31..42。"""

    def test_tr31_cache_key(self):
        """TR-31: キャッシュのキーは入力ごとに変わり、指示・SHA・モデル・thinking で全部変わる。"""
        st = _load()
        inputs = {"old_en": "Old A.", "new_en": "New A.", "ref_ja": "旧 A。",
                  "section": "S", "prev": "前。", "next": "後。",
                  "block_id": "s/prose/0", "rel": PAGE}

        def jobs(a: dict, b_section: str = "S") -> list:
            return [
                st._Job(a["rel"], a["block_id"], st._KIND_BODY,
                        st._build_outdated_prompt(a["section"], a["old_en"], a["new_en"],
                                                  a["ref_ja"])),
                st._Job(a["rel"], "s/prose/9", st._KIND_BODY,
                        st._build_new_prompt(a["section"], "New B.", a["prev"], a["next"])),
                st._Job(PAGE, "s/prose/5", st._KIND_BODY,
                        st._build_new_prompt(b_section, "Other C.", "(なし)", "(なし)")),
            ]

        def keys(a: dict, sha="a" * 40, model="m", thinking="low") -> list[str]:
            tr = st._Translator(("k", model), sha, {}, lambda: None)
            with mock.patch.object(st, "_thinking_level", thinking):
                return [tr.key(j) for j in jobs(a)]

        base = keys(inputs)
        self.assertEqual(len(set(base)), 3)
        # 1 つ目のブロックの入力 (旧英語、新英語、参考にした JA、ID) だけを変える
        for name in ("old_en", "new_en", "ref_ja", "block_id"):
            changed = keys({**inputs, name: inputs[name] + "x"})
            self.assertNotEqual(changed[0], base[0], name)
            self.assertEqual(changed[2], base[2], name)
        # 前後の JA は 2 つ目のブロックの入力
        for name in ("prev", "next"):
            changed = keys({**inputs, name: inputs[name] + "x"})
            self.assertEqual((changed[0], changed[2]), (base[0], base[2]), name)
            self.assertNotEqual(changed[1], base[1], name)
        # セクション名とパスは 1 つ目と 2 つ目の両方の入力
        for name in ("section", "rel"):
            changed = keys({**inputs, name: inputs[name] + "x"})
            self.assertNotEqual(changed[0], base[0], name)
            self.assertEqual(changed[2], base[2], name)
        # 指示部分 (用語集)、対象 SHA、モデル、thinking level は全部のキーを変える
        with mock.patch.object(st, "_TERM_GLOSSARY_RULES", st._TERM_GLOSSARY_RULES + "- x\n"):
            changed = keys(inputs)
        self.assertTrue(all(c != b for c, b in zip(changed, base)))
        for kw in ({"sha": "b" * 40}, {"model": "other"}, {"thinking": "high"}):
            changed = keys(inputs, **kw)
            self.assertTrue(all(c != b for c, b in zip(changed, base)), kw)
        # 種類が違えば、同じプロンプトでもキーが違う
        tr = st._Translator(("k", "m"), "a" * 40, {}, lambda: None)
        kinds = {tr.key(st._Job(PAGE, "s/prose/0", kind, "same prompt"))
                 for kind in (st._KIND_BODY, st._KIND_TITLE, st._KIND_COMMENT, st._KIND_DUP)}
        self.assertEqual(len(kinds), 4)

    def test_tr32_hand_edit_before_resume(self):
        """TR-32: INCOMPLETE の後に JA を手で直すと、それを入力に使うブロックだけ訳し直す。"""
        # 編集したブロックが更新のプロンプト (現在の JA を渡す) で訳されるよう、
        # 段落ごとにセクションを分ける (5.5 手順 6b)
        en = ("= T\n\n== A\n\nAlpha about `oc`.\n\n== B\n\nBravo about `virtctl`.\n\n"
              "== C\n\nCharlie about `kubectl`.\n")
        ja = ("= T\n\n== A の節\n\n`oc` の段落。\n\n== B の節\n\n`virtctl` の段落。\n\n"
              "== C の節\n\n`kubectl` の段落。\n")
        new = _edit(en, ("Alpha about", "Alpha edited about"), ("Bravo about", "Bravo edited about"),
                    ("Charlie about", "Charlie edited about"))
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja)})
            r.commit(r.up, {PAGE: new})
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("Charlie edited", None)]))
            self.assertEqual(res.code, 1, res)
            self.assertEqual(res.ai.types(), {"a/prose/0": "outdated", "b/prose/0": "outdated",
                                              "c/prose/0": "outdated"})
            self.assertEqual(len(_progress(r)["cache"]), 2)
            r.write(r.ja, PAGE, r.read(PAGE).replace("`oc` の段落。", "`oc` についての段落。"))
            res2 = _translate(r, "--resume")
            self.assertEqual(res2.code, 0, res2)
            self.assertIn(f"NOTE        {PAGE} changed since the previous run; recomputing",
                          res2.out)
            self.assertEqual(sorted(res2.ai.ids()), ["a/prose/0", "c/prose/0"])

    def test_tr33_unparseable_batch_falls_back(self):
        """TR-33: バッチの応答を解析できず、ブロックごとの呼び出しで成功。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            res = _translate(r, "--branch", "translate/test", ai=_ScriptedAI(batch=INVALID))
            self.assertEqual(res.code, 0, res)
            self.assertEqual([c["kind"] for c in res.ai.calls], ["batch", "single", "single"])
            self.assertEqual(set(r.statuses().values()), {"synced"})
            self.assertIn("FINALIZED", res.out)

    def test_tr34_unparseable_everywhere(self):
        """TR-34: バッチもブロックごとの呼び出しも解析できない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            before = _hash_files(r, PAGE)
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("edited", INVALID)]))
            self.assertEqual(res.code, 1, res)
            self.assertIn("INCOMPLETE", res.out)
            after = _hash_files(r, PAGE)
            self.assertEqual({k: v for k, v in after.items() if k != PROGRESS},
                             {k: v for k, v in before.items() if k != PROGRESS})

    def test_tr35_still_stale_after_refresh(self):
        """TR-35: 訳し直しても属性参照が欠けたままなら stale のまま。"""
        en = EN.replace("about `virtctl`.", "about `virtctl` on OpenShift {ocp-min-version}.")
        ja = JA_FULL.replace("`virtctl` に関する", "OpenShift 4.18 の `virtctl` に関する")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja)})
            r.set_status(PAGE, {FIRST: {"status": "stale"}})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertEqual(res.ai.types(), {FIRST: "refresh"})
            self.assertIn(f"  WARNING     {FIRST}  (lacks {{ocp-min-version}}; still stale "
                          "(review needed))", res.out)
            self.assertEqual(_block(r, PAGE, FIRST)["status"], "stale")

    def test_tr36_code_title_failure(self):
        """TR-36: コードブロックのタイトルの翻訳だけが失敗すると INCOMPLETE。"""
        code = "\n[source,bash]\n.{0}\n----\noc apply -f {1}\n----\n"
        en_old = EN + code.format("Create the VM", "vm.yaml")
        ja = JA_FULL + code.format("VM を作成する", "vm.yaml")
        en_new = EN + code.format("Create the virtual machine", "vm-new.yaml")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en_old, ja)})
            r.commit(r.up, {PAGE: en_new})
            before = _hash_files(r, PAGE)
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("Create the virtual machine", None)]))
            self.assertEqual(res.code, 1, res)
            self.assertEqual([j[0] for j in res.ai.jobs], ["title"])
            self.assertIn("INCOMPLETE", res.out)
            self.assertEqual(_hash_files(r, PAGE)[PAGE], before[PAGE])

    def test_tr37_no_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertIn("No changes found. Nothing to translate.", res.out)
            self.assertEqual(res.ai.jobs, [])
            self.assertIsNone(_progress(r))

    def test_tr38_duplicate_ids_hold(self):
        """TR-38: 解析の時点で ID が重複するページは HOLD。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            before = _hash_files(r, PAGE)

            def patches(mod):
                analysis = sys.modules["_lib.sync_analysis"]
                real_analyze = analysis.analyze_file
                real_dup = analysis.find_duplicate_ids

                def analyze(*a, **k):
                    with mock.patch.object(analysis, "find_duplicate_ids",
                                           lambda b: [(THIRD, 7, 9)] + real_dup(b)):
                        return real_analyze(*a, **k)
                return [mock.patch.object(mod, "analyze_file", analyze)]

            res = _translate(r, "--branch", "translate/test", patches=patches)
            self.assertEqual(res.code, 1, res)
            self.assertIn("duplicate block ID: L7, L9", res.out)
            self.assertIn("HOLD", res.out)
            self.assertEqual(res.ai.jobs, [])
            after = _hash_files(r, PAGE)
            self.assertEqual({k: v for k, v in after.items() if k != PROGRESS},
                             {k: v for k, v in before.items() if k != PROGRESS})

    def test_tr39_ja_surplus_only(self):
        """TR-39: JA の余剰だけのページは処理しない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), INDEX: (_index_en(_TOPICS), _INDEX_JA)})
            r.commit(r.ja, {PAGE: JA_FULL + "\n余分な段落です。\n"}, "surplus")
            r.commit(r.up, {INDEX: _index_en(_TOPICS[:7] + [_TOPIC7_EDITED] + _TOPICS[8:])})
            writes = _Writes()
            res = _translate(r, "--branch", "translate/test", writes=writes)
            self.assertEqual(res.code, 0, res)
            self.assertNotIn(f"\n{PAGE}:\n", res.out)
            self.assertEqual(writes.counts[PAGE], 0)
            self.assertEqual({j[2] for j in res.ai.jobs}, {INDEX})
            self.assertEqual(r.read(PAGE), JA_FULL + "\n余分な段落です。\n")

    def test_tr40_moved_untranslated_and_stale_blocks(self):
        """TR-40: untranslated と stale のブロックが並べ替えで移動する。"""
        paras = {
            "a": "Alpha keeps the `oc` client configuration.",
            "b": "Bravo uses {ocp-version} with `virtctl`.",
            "c": "Charlie needs the `kubectl` client.",
            "d": "Delta changes the `podman` settings.",
        }
        old = "= T\n\n== S\n\n" + "\n\n".join(paras[k] for k in "abcd") + "\n"
        new = "= T\n\n== S\n\n" + "\n\n".join(paras[k] for k in "dcab") + "\n"
        ja = ("= T\n\n== S\n\n`oc` の設定を保つ Alpha。\n\n`virtctl` と 4.18 を使う Bravo。\n\n"
              "`podman` の設定を変える Delta。\n")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (old, ja)})
            r.set_status(PAGE, {"s/prose/1": {"status": "stale"}})
            self.assertEqual(_block(r, PAGE, "s/prose/2")["status"], "untranslated")
            r.commit(r.up, {PAGE: new})
            ai = _ScriptedAI([("Bravo uses", lambda t: "{ocp-version} と `virtctl` を使う Bravo。"),
                              ("Charlie needs", "`kubectl` が必要な Charlie。")])
            res = _translate(r, "--branch", "translate/test", ai=ai)
            self.assertEqual(res.code, 0, res)
            self.assertEqual(res.ai.types(), {"s/prose/1": "new", "s/prose/3": "refresh"})
            refresh = next(t for t in res.ai.sent if "Bravo uses" in t)
            self.assertIn("`virtctl` と 4.18 を使う Bravo。", refresh)
            self.assertNotIn("Delta", refresh.split("## 現在の英語:")[1])
            self.assertEqual(r.read(PAGE), (
                "= T\n\n== S\n\n`podman` の設定を変える Delta。\n\n`kubectl` が必要な Charlie。\n\n"
                "`oc` の設定を保つ Alpha。\n\n{ocp-version} と `virtctl` を使う Bravo。\n"))
            self.assertEqual(set(r.statuses().values()), {"synced"})

    def test_tr41_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS, NEW_PAGE: EN})
            before = _hash_files(r, PAGE)
            res = _translate(r, "--dry-run")
            self.assertEqual(res.code, 0, res)
            self.assertEqual(len(res.ai.jobs), 7)
            self.assertEqual(_hash_files(r, PAGE), before)
            self.assertFalse(os.path.exists(os.path.join(r.ja, NEW_PAGE)))
            self.assertEqual(_git(r.ja, "branch", "--format=%(refname:short)").split(), ["main"])
            self.assertEqual(_git(r.ja, "status", "--porcelain"), "")

    def test_tr42_untranslated_blocks_become_synced(self):
        """TR-42: untranslated (failed / missing) を訳し直して成功すると reason が残らない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL.replace(
                "`StorageClass` オブジェクトに関する 2 番目の段落。\n\n", ""))})
            r.set_status(PAGE, {THIRD: {"status": "untranslated", "reason": "failed"}})
            self.assertEqual(_block(r, PAGE, SECOND)["reason"], "missing")
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertEqual(sorted(res.ai.ids()), [SECOND, THIRD])
            for bid in (SECOND, THIRD):
                info = _block(r, PAGE, bid)
                self.assertEqual(info["status"], "synced")
                self.assertNotIn("reason", info)
                self.assertEqual(info["synced_at"], FIXED_NOW)



# =========================================================================
# 4.8 現行からの動作の変更 — BC (translate の分)
# =========================================================================


class TestTranslateBehaviourChanges(unittest.TestCase):

    def test_bc02_translate_scope(self):
        """BC-02 (translate --dry-run): modules/foo は modules/foobar を扱わない。"""
        foo = "modules/foo/pages/a.adoc"
        foobar = "modules/foobar/pages/a.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({foo: (EN, JA_FULL), foobar: (EN, JA_FULL)})
            r.commit(r.up, {foo: EN_TWO_EDITS, foobar: EN_TWO_EDITS})
            results = []
            for scope in ("modules/foo", "./modules/foo/", os.path.join(r.ja, "modules/foo")):
                res = _translate(r, "--dry-run", scope)
                self.assertEqual(res.code, 0, res)
                self.assertEqual({j[2] for j in res.ai.jobs}, {foo}, scope)
                self.assertNotIn(foobar, res.out)
                results.append(sorted(res.ai.jobs))
            self.assertEqual(results[0], results[1])
            self.assertEqual(results[0], results[2])

    def test_bc06_git_failures_in_preflight(self):
        """BC-06: 前提の確認の Git コマンドが失敗したら、Git のエラーとして終わる。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            for name in ("git_remote_exists", "git_status_clean", "git_current_branch"):
                def patches(mod, name=name):
                    def fail(*a, **k):
                        raise mod.GitError(f"git failed in {name}: fatal: boom")
                    return [mock.patch.object(mod, name, fail)]

                res = _translate(r, "--branch", "translate/test", patches=patches)
                self.assertEqual(res.code, 1, res)
                self.assertIn("fatal: boom", res.err)
                self.assertNotIn("not found", res.err)
                self.assertNotIn("uncommitted changes", res.err)
                self.assertEqual(_git(r.ja, "branch", "--list", "translate/test"), "")
                self.assertIsNone(_progress(r))

    def test_bc08_resume_argument_errors(self):
        """BC-08 (translate): --resume と --branch / --dry-run は一緒に指定できない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            _translate(r, "--branch", "translate/test", ai=_ScriptedAI([("Third", None)]))
            _git(r.ja, "switch", "-q", "main")
            before = _hash_files(r, PAGE)
            for args in (("--resume", "--branch", "other"), ("--resume", "--dry-run")):
                res = _translate(r, *args)
                self.assertEqual(res.code, 2, res)
                self.assertEqual(_git(r.ja, "branch", "--show-current").strip(), "main")
                self.assertEqual(_hash_files(r, PAGE), before)

    def test_bc11_new_module_needs_the_module_path(self):
        """BC-11: 新規モジュールの中のページだけを渡すとエラー。モジュールを渡すと作る。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            r.commit(r.up, {
                "modules/new/nav.adoc": "* xref:a.adoc[]\n* xref:b.adoc[]\n",
                "modules/new/pages/a.adoc": "= A\n\nAlpha page.\n",
                "modules/new/pages/b.adoc": "= B\n\nBravo page.\n",
                "antora.yml": ANTORA_EN + "- modules/new/nav.adoc\n",
            })
            res = _translate(r, "--branch", "translate/one", "modules/new/pages/a.adoc")
            self.assertEqual(res.code, 1, res)
            self.assertIn("Error: modules/new is a new module; pass modules/new to create it",
                          res.err)
            self.assertEqual(_git(r.ja, "branch", "--list", "translate/one"), "")
            res = _translate(r, "--branch", "translate/two", "modules/new")
            self.assertEqual(res.code, 0, res)
            for rel in ("modules/new/nav.adoc", "modules/new/pages/a.adoc",
                        "modules/new/pages/b.adoc"):
                self.assertTrue(os.path.exists(os.path.join(r.ja, rel)), rel)
            self.assertIn("- modules/new/nav.adoc", r.read("antora.yml"))

    def test_bc12_missing_ja_file(self):
        """BC-12: マニフェストにあって日本語ファイルがないページは ERROR。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), INDEX: (_index_en(_TOPICS), _INDEX_JA)})
            _git(r.ja, "rm", "-q", PAGE)
            r.commit(r.ja, {}, "remove JA")
            r.commit(r.up, {INDEX: _index_en(_TOPICS[:7] + [_TOPIC7_EDITED] + _TOPICS[8:])})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 1, res)
            self.assertIn(f"ERROR       {PAGE} (JA file not found)", res.out)
            self.assertIn(f"1 error: {PAGE}", res.out)
            self.assertIsNotNone(_progress(r))
            self.assertEqual(set(r.statuses(INDEX).values()), {"synced"})

    def test_bc13_exit_codes(self):
        """BC-13: 全部成功 / INCOMPLETE / HOLD / 復旧エラー の終了コードは 0 / 1 / 1 / 1。"""
        hold = "modules/m/pages/hold.adoc"
        hold_old = "= H\n\n== S\n\nUse oc first.\n\nThen continue.\n\nRun virtctl next.\n"
        hold_new = "= H\n\n== S\n\nThen continue.\n\nUse oc first.\n\nRun virtctl next.\n"
        hold_ja = "= H\n\n== S\n\noc を使います。\n続けます。\nさらに続けます。\n\nvirtctl を実行します。\n"
        with tempfile.TemporaryDirectory() as tmp:
            base = _Repos(os.path.join(tmp, "base"))
            base.init_pages({PAGE: (EN, JA_FULL)})
            base.commit(base.up, {PAGE: EN_TWO_EDITS})
            # check と status は英語の変化や未訳があっても 0
            self.assertEqual(base.run_script("sync-check.py", "--dry-run", check=False).returncode, 0)
            self.assertEqual(base.run_script("sync-status.py", check=False).returncode, 0)
            r = base.clone(os.path.join(tmp, "ok"))
            self.assertEqual(_translate(r, "--branch", "translate/test").code, 0)
            r = base.clone(os.path.join(tmp, "incomplete"))
            self.assertEqual(_translate(r, "--branch", "translate/test",
                                        ai=_ScriptedAI([("Third", None)])).code, 1)
            r = _Repos(os.path.join(tmp, "hold"))
            r.init_pages({hold: (hold_old, hold_ja)})
            r.commit(r.up, {hold: hold_new})
            self.assertEqual(_translate(r, "--branch", "translate/test").code, 1)
            r = base.clone(os.path.join(tmp, "recovery"))
            res = _translate(r, "--branch", "translate/test", crash=("after_ja_write", PAGE))
            self.assertEqual(res.code, "crash")
            r.write(r.ja, PAGE, r.read(PAGE) + "\n手で足した段落。\n")
            res = _translate(r, "--resume")
            self.assertEqual(res.code, 1, res)
            self.assertIn(f"ERROR       {PAGE} changed after it was written", res.out)

    def test_bc14_summary_counts(self):
        """BC-14: 集計の項目。"""
        dup = "これは十分に長い日本語の段落で、重複の判定の対象になる長さです。"
        en = ("= T\n\n== A\n\nAlpha describes how the `oc` client logs in to a cluster.\n\n"
              "Bravo lists every `virtctl` subcommand with its flags and defaults.\n\n"
              "[source,bash]\n----\n# Create the VM\noc apply -f vm.yaml\n----\n")
        ja = (f"= T\n\n== A の節\n\n{dup}\n\n`virtctl` のサブコマンドの段落。\n\n"
              "[source,bash]\n----\n# VM を作成します\noc apply -f vm.yaml\n----\n")
        new = _edit(en, ("Bravo lists", "Bravo edited lists"),
                    ("vm.yaml", "vm-new.yaml")) + "\n== Summary\n"
        img, att = "modules/m/images/new.png", "modules/m/attachments/a.yaml"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r, {PAGE: (en, ja)}, extra_up={att: "a: 1\n"}, extra_ja={att: "a: 1\n"})
            r.commit(r.up, {PAGE: new, img: "png", att: "a: 2\n",
                            NAV: NAV_EN + "* xref:q.adoc[]\n",
                            "antora.yml": ANTORA_EN.replace("title: Cookbook", "title: Guide")})
            answers = iter([dup, "`virtctl` の全サブコマンドを並べる段落。"])
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("Bravo edited", lambda t: next(answers))]))
            self.assertEqual(res.code, 0, res)
            self.assertIn("RETRANSLATE", res.out)
            self.assertIn("GLOSSARY", res.out)
            summary = next(line for line in res.out.splitlines()
                           if "blocks translated" in line)
            self.assertNotIn("PLAYBOOK", res.out)
            parts = summary.split(", ")
            for item in ("2 blocks translated", "1 code block comments translated",
                         "1 images copied", "1 attachments updated", "1 nav files updated",
                         "antora.yml updated"):
                self.assertIn(item, parts, summary)
            self.assertFalse(any(p.startswith("0 ") for p in parts), summary)

    def test_bc15_bc17_invalid_responses_and_attempts(self):
        """BC-15: 正しくない応答は失敗 (再試行しない)。BC-17: 3 回目の失敗の後に待たない。"""
        st = _load()
        bodies = [b"not json", json.dumps({"candidates": []}).encode(),
                  json.dumps({"candidates": [{"content": {"parts": []}}]}).encode(),
                  json.dumps({"candidates": [{"content": {"parts": [{"text": "  "}]}}]}).encode()]

        class _Resp:
            def __init__(self, body):
                self.body = body

            def getheaders(self):
                return []

            def read(self):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        for body in bodies:
            calls = []
            with mock.patch("urllib.request.urlopen",
                            lambda req, timeout=None: calls.append(1) or _Resp(body)), \
                 mock.patch("time.sleep", lambda s: None), \
                 contextlib.redirect_stderr(io.StringIO()):
                self.assertIsNone(st._call_ai(("k", "m"), "prompt"))
            self.assertEqual(len(calls), 1, body)

        import urllib.error
        sleeps, err = [], io.StringIO()

        def fail(req, timeout=None):
            raise urllib.error.URLError("down")

        with mock.patch("urllib.request.urlopen", fail), \
             mock.patch("time.sleep", sleeps.append), contextlib.redirect_stderr(err):
            self.assertIsNone(st._call_ai(("k", "m"), "prompt"))
        self.assertEqual(len(sleeps), 2)
        self.assertIn("Failed after 3 attempts", err.getvalue())

    def test_bc16_batch_size_from_second_response(self):
        st = _load()
        state = st._RateState()
        state.update_from_headers({})
        self.assertEqual(state.batch_size, 5)
        state.update_from_headers({"x-ratelimit-limit-requests": "20",
                                   "x-ratelimit-limit-tokens": "40000",
                                   "x-ratelimit-remaining-requests": "oops"})
        self.assertEqual(state.batch_size, 10)
        state.update_from_headers({"x-ratelimit-limit-requests": "100",
                                   "x-ratelimit-limit-tokens": "1000000"})
        self.assertEqual(state.batch_size, 10)      # 最初に両方わかった応答でだけ計算する

    def test_bc18_dedup_limit_counts_child_headings(self):
        st = _load()
        from _lib.block_parser import Block
        up = [Block(block_type="section_header", lines=["== A"], start_line=1, end_line=1),
              Block(block_type="section_header", lines=["=== B"], start_line=2, end_line=2)]
        contents = [
            ("section_header", ["== A"]), ("prose", ["本文"]),
            ("section_header", ["=== B"]), ("prose", ["子"]),
            ("section_header", ["== A"]), ("prose", ["本文"]),
            ("section_header", ["=== B"]), ("prose", ["子"]),
        ]
        # 超過数は 2 なので、子を含めて 2 つの見出しを除ける
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(st._dedup_section_indices(contents, up), {4, 5, 6, 7})
        # 超過数が 1 なら、子を持つ重複セクションは除かない (警告する)
        contents3 = contents[:6]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(st._dedup_section_indices(contents3, up), set())
        self.assertIn("duplicate headings with different content kept", out.getvalue())

    def test_bc19_header_attributes_only_in_translated_header(self):
        """BC-19: 文書ヘッダーの中の重複だけを除き、本文の属性定義と処理しないページは残す。"""
        other = "modules/m/pages/other.adoc"
        en = "= Title\n:experimental:\n:icons: font\n\nAlpha about `oc`.\n\n:experimental: false\n\nBravo.\n"
        ja = "= タイトル\n:experimental:\n:icons: font\n\n`oc` の段落。\n\n:experimental: false\n\nブラボー。\n"
        other_ja = "= その他\n:icons: font\n:icons: font\n\n段落。\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja), other: ("= Other\n:icons: font\n\nPara.\n", other_ja)})
            r.commit(r.up, {PAGE: en.replace("= Title", "= New title")})
            res = _translate(r, "--branch", "translate/test", ai=_ScriptedAI([
                ("New title", "= 新しいタイトル\n:experimental:\n:experimental:\n:icons: font")]))
            self.assertEqual(res.code, 0, res)
            result = r.read(PAGE)
            self.assertTrue(result.startswith("= 新しいタイトル\n:experimental:\n:icons: font\n\n"),
                            result)
            self.assertIn("\n:experimental: false\n", result)
            self.assertEqual(r.read(other), other_ja)

    def test_bc20_existing_anchor_is_not_replaced(self):
        """BC-20: 既存のアンカー [[a]] を置き換えず、それを使う参照も切れない。"""
        en = ("= T\n\n== Configure the VM\n\nAlpha about `oc`.\n\n== Usage\n\n"
              "See <<_configure_the_vm>> for `virtctl`.\n")
        ja = ("= T\n\n[[a]]\n== VM を設定する\n\n`oc` の段落。<<a>> と <<a,設定>> を参照。\n\n"
              "== 使い方\n\n`virtctl` の段落。\n")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja)})
            r.commit(r.up, {PAGE: en.replace("for `virtctl`.", "for the `virtctl` tool.")})
            res = _translate(r, "--branch", "translate/test", ai=_ScriptedAI([
                ("the `virtctl` tool", "`virtctl` ツールについては <<_configure_the_vm>> を参照。")]))
            self.assertEqual(res.code, 0, res)
            result = r.read(PAGE)
            self.assertIn("[[a]]\n== VM を設定する\n", result)
            self.assertNotIn("[[_configure_the_vm]]", result)
            self.assertIn("<<a>> と <<a,設定>>", result)
            self.assertIn("`virtctl` ツールについては <<a>> を参照。", result)

    def test_bc22_playbook_warnings(self):
        """BC-22: 対象版に playbook がない / JA の antora.yml の name を読めない。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = _Repos(os.path.join(tmp, "base"))
            _site(base)
            base.commit(base.up, {PAGE: EN_TWO_EDITS})
            r = base.clone(os.path.join(tmp, "no-playbook"))
            _git(r.up, "rm", "-q", "antora-playbook.yml")
            r.commit(r.up, {})
            before = r.read("antora-playbook.yml")
            res = _translate(r, "--branch", "translate/test")
            self.assertIn("WARNING     antora-playbook.yml not found upstream; not synced", res.out)
            self.assertEqual(r.read("antora-playbook.yml"), before)
            r = base.clone(os.path.join(tmp, "no-name"))
            r.commit(r.up, {"antora-playbook.yml": PLAYBOOK.replace("'4.18'", "'4.20'")})
            r.commit(r.ja, {"antora.yml": ANTORA_JA.replace("name: cookbook-ja\n", "")})
            before = r.read("antora-playbook.yml")
            res = _translate(r, "--branch", "translate/test")
            self.assertIn("WARNING     cannot read name from antora.yml; "
                          "antora-playbook.yml not synced", res.out)
            self.assertEqual(r.read("antora-playbook.yml"), before)

    def test_bc23_broken_progress_files(self):
        """BC-23: --resume で、プログレスファイルが壊れている / 旧形式 / 空。"""
        cases = [
            ("{not json", "1", None),
            (json.dumps({"target_sha": "a" * 40, "paths": ["modules"], "full_run": True,
                         "files": {}}), "1", "'branch' is missing or invalid"),
            (json.dumps({"branch": "translate/test", "completed_files": [PAGE]}), "1",
             "written by the previous tool version"),
            ("{}", "1", "Progress file not found"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            _git(r.ja, "branch", "translate/test")
            for content, _, message in cases:
                r.write(r.ja, PROGRESS, content)
                res = _translate(r, "--resume")
                self.assertEqual(res.code, 1, res)
                self.assertIn(message or PROGRESS, res.err)
                self.assertNotIn("Traceback", res.err)
                self.assertEqual(_git(r.ja, "branch", "--show-current").strip(), "main")

    def test_bc30_format_text_matches_format_file(self):
        """BC-30: ブロックごとの整形はファイル全体の整形のその部分と同じ。改行コードを保つ。"""
        from _lib.formatting import format_file, format_text
        blocks = ["日本語とEnglishの混在（例）。\r\n2行目はCRLF。\r\n",
                  "[source,bash]\n----\n# コメント（そのまま）\necho（x）\n----\n",
                  "....\n図（そのまま）\n....\n",
                  "詳細はhttps://example.com/を参照。\n"]
        text = "\n".join(blocks)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.adoc")
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
            format_file(path)
            with open(path, encoding="utf-8", newline="") as fh:
                whole = fh.read()
        self.assertEqual("\n".join(format_text(b) for b in blocks), whole)
        self.assertIn("日本語と English の混在 (例)。\r\n2 行目は CRLF。\r\n", whole)
        self.assertIn("# コメント（そのまま）", whole)



# =========================================================================
# 4.9 中断と復旧 — RC
# =========================================================================


def _state(r: _Repos) -> dict[str, str]:
    """日本語 (modules/ と antora.yml)、マニフェスト、スナップショットのバイト列のハッシュ。"""
    out = dict(r.fingerprint())
    for root in ("modules",):
        for dirpath, _, names in os.walk(os.path.join(r.ja, root)):
            for name in names:
                path = os.path.join(dirpath, name)
                with open(path, "rb") as fh:
                    out[os.path.relpath(path, r.ja)] = hashlib.sha256(fh.read()).hexdigest()
    return out


def _order_patches(log: list[str]):
    """``_recover``、``_finalize_written``、``analyze_file`` の呼び出しの順を記録する。"""
    def patches(mod):
        def wrap(name):
            real = getattr(mod, name)

            def wrapped(*a, **k):
                result = real(*a, **k)
                log.append(name)
                return result
            return mock.patch.object(mod, name, wrapped)
        return [wrap("_recover"), wrap("_finalize_written"), wrap("analyze_file")]
    return patches


class TestRecovery(unittest.TestCase):
    """RC-01..15 (RC-16 は test_lib.py)。"""

    def _compare(self, setup, crash, *, ai_rules=(), resume_jobs=0, code=0, times=True):
        """中断ありと中断なしの実行を、複製した同じ初期状態から行って比べる。

        ``times=False`` なら、マニフェストの時刻を除いて比べる (処理し直した
        ファイルの確定の時刻は、再開した時刻になる)。
        """
        # enterContext は Python 3.11 から。ツールと同じく 3.9 でも動かす
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        tmp = holder.name
        base = _Repos(os.path.join(tmp, "base"))
        setup(base)
        a = base.clone(os.path.join(tmp, "a"))
        b = base.clone(os.path.join(tmp, "b"))
        first = _translate(a, "--branch", "translate/test", crash=crash,
                           ai=_ScriptedAI(list(ai_rules)))
        self.assertEqual(first.code, "crash", first)
        resumed = _translate(a, "--resume", now=NEXT_DAY, ai=_ScriptedAI(list(ai_rules)))
        self.assertEqual(resumed.code, code, resumed)
        self.assertEqual(len(resumed.ai.jobs), resume_jobs, resumed.ai.jobs)
        plain = _translate(b, "--branch", "translate/test", ai=_ScriptedAI(list(ai_rules)))
        self.assertEqual(plain.code, code, plain)
        if times:
            self.assertEqual(_state(a), _state(b))
        else:
            def strip(r):
                data = r.manifest()
                for entry in data["files"].values():
                    entry.pop("initialized_at", None)
                    for info in entry["blocks"].values():
                        info.pop("synced_at", None)
                return data
            self.assertEqual({k: v for k, v in _state(a).items() if k != MANIFEST},
                             {k: v for k, v in _state(b).items() if k != MANIFEST})
            self.assertEqual(strip(a), strip(b))
        if code == 0:
            self.assertIsNone(_progress(a))
        else:
            self.assertIsNotNone(_progress(a))
        return a, first, resumed

    @staticmethod
    def _existing(r: _Repos) -> None:
        r.init_pages({PAGE: (EN, JA_FULL)})
        r.commit(r.up, {PAGE: EN_TWO_EDITS})

    @staticmethod
    def _new_page(r: _Repos) -> None:
        r.init_pages({PAGE: (EN, JA_FULL)})
        r.commit(r.up, {NEW_PAGE: EN.replace("= Title", "= Another")})

    def test_rc01_after_ja_write(self):
        a, _, resumed = self._compare(self._existing, ("after_ja_write", PAGE))
        self.assertIn(f"FINALIZED   {PAGE} (recovered)", resumed.out)
        self.assertEqual(_block(a, PAGE, FIRST)["synced_at"], FIXED_NOW)

    def test_rc02_after_manifest_write(self):
        _, _, resumed = self._compare(self._existing, ("after_manifest_write", PAGE))
        self.assertIn(f"REPAIRED", resumed.out)
        self.assertIn(f"FINALIZED   {PAGE} (recovered)", resumed.out)

    def test_rc03_after_snapshot_write(self):
        self._compare(self._existing, ("after_snapshot_write", PAGE))

    def test_rc04_before_finalized_record(self):
        self._compare(self._existing, ("before_finalized_record", PAGE))

    def test_rc05_new_page_after_writing_record(self):
        a, _, resumed = self._compare(self._new_page, ("after_writing_record", NEW_PAGE),
                                      times=False)
        self.assertIn(f"NEW FILE    {NEW_PAGE}", resumed.out)
        self.assertEqual(_block(a, NEW_PAGE, FIRST)["synced_at"], NEXT_DAY)

    def test_rc06_new_page_after_ja_write_with_failure(self):
        a, _, _ = self._compare(self._new_page, ("after_ja_write", NEW_PAGE),
                                ai_rules=[("StorageClass", None)], code=1)
        info = _block(a, NEW_PAGE, SECOND)
        self.assertEqual((info["status"], info["reason"]), ("untranslated", "failed"))

    def test_rc07_new_page_before_finalized_record(self):
        a, _, resumed = self._compare(self._new_page, ("before_finalized_record", NEW_PAGE))
        self.assertNotIn("NEW FILE", resumed.out)

    def _changed_after_write(self, r: _Repos) -> str:
        """書き出した直後に中断し、日本語を別の内容に書き換える。対象 SHA を返す。"""
        res = _translate(r, "--branch", "translate/test", crash=("after_ja_write", PAGE))
        self.assertEqual(res.code, "crash", res)
        r.write(r.ja, PAGE, r.read(PAGE).replace("訳文", "注記: 手で直した") + "\n")
        return _progress(r)["target_sha"]

    def test_rc08_changed_writing_file_needs_manual_mark(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            self._existing(r)
            sha = self._changed_after_write(r)
            changed = r.read(PAGE)
            for _ in range(2):      # mark しなければ、何度再開してもエラーのまま
                res = _translate(r, "--resume", now=NEXT_DAY)
                self.assertEqual(res.code, 1, res)
                self.assertIn(f"ERROR       {PAGE} changed after it was written", res.out)
                self.assertEqual(r.read(PAGE), changed)      # ステップ 11 も書き換えない
                self.assertEqual(_progress(r)["files"][PAGE]["error"],
                                 "changed after it was written")
                self.assertEqual(res.ai.jobs, [])
            r.run_script("sync-mark.py", "--upstream-ref", sha, PAGE)
            self.assertEqual(_progress(r)["files"][PAGE]["mark_confirmed"]["target_sha"], sha)
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"FINALIZED   {PAGE} (marked by hand)", res.out)
            self.assertIsNone(_progress(r))
            self.assertEqual(r.read(PAGE), changed)

    def test_rc09_mark_confirmed_must_match(self):
        for broken in ("sha", "hash"):
            with self.subTest(broken=broken), tempfile.TemporaryDirectory() as tmp:
                r = _Repos(tmp)
                self._existing(r)
                sha = self._changed_after_write(r)
                _translate(r, "--resume", now=NEXT_DAY)
                r.run_script("sync-mark.py", "--upstream-ref", sha, PAGE)
                if broken == "sha":
                    progress = _progress(r)
                    progress["files"][PAGE]["mark_confirmed"]["target_sha"] = "0" * 40
                    r.write(r.ja, PROGRESS, json.dumps(progress))
                else:
                    r.write(r.ja, PAGE, r.read(PAGE) + "\nさらに直した段落。\n")
                res = _translate(r, "--resume", now=NEXT_DAY)
                self.assertEqual(res.code, 1, res)
                self.assertIn(f"ERROR       {PAGE} changed after it was written", res.out)

    def test_rc10_consistent_snapshot_does_not_resolve_the_error(self):
        """RC-10: 最初から upstream_commit が対象 SHA のページでも、エラーは解消しない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL.replace(
                "`StorageClass` オブジェクトに関する 2 番目の段落。\n\n", ""))})
            sha = _head(r.up)
            self.assertEqual(r.manifest()["files"][PAGE]["upstream_commit"], sha)
            res = _translate(r, "--branch", "translate/test", crash=("after_ja_write", PAGE))
            self.assertEqual(res.code, "crash", res)
            r.write(r.ja, PAGE, r.read(PAGE) + "\n手で足した段落。\n")
            for _ in range(2):
                res = _translate(r, "--resume", now=NEXT_DAY)
                self.assertEqual(res.code, 1, res)
                self.assertIn(f"ERROR       {PAGE} changed after it was written", res.out)

    def test_rc11_restored_ja_is_reprocessed_from_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = _Repos(os.path.join(tmp, "base"))
            self._existing(base)
            a = base.clone(os.path.join(tmp, "a"))
            b = base.clone(os.path.join(tmp, "b"))
            res = _translate(a, "--branch", "translate/test", crash=("after_ja_write", PAGE))
            self.assertEqual(res.code, "crash", res)
            a.write(a.ja, PAGE, JA_FULL)
            res = _translate(a, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 0, res)
            self.assertEqual(res.ai.jobs, [])
            self.assertEqual(_translate(b, "--branch", "translate/test").code, 0)
            # 確定の時刻は処理し直したときの時刻になる
            for bid in (FIRST, THIRD):
                self.assertEqual(_block(a, PAGE, bid)["synced_at"], NEXT_DAY)
            self.assertEqual(a.read(PAGE), b.read(PAGE))
            self.assertEqual(_snapshot(a), _snapshot(b))

    def test_rc12_recovery_runs_before_the_audit(self):
        """RC-12: A B → B のページで、復旧は最初の監査より前に行う。"""
        en = "= T\n\n== S\n\nAlpha about `oc`.\n\nBravo about `virtctl`.\n"
        ja = "= T\n\n== S\n\n`oc` の段落。\n\n`virtctl` の段落。\n"

        def setup(r):
            r.init_pages({PAGE: (en, ja)})
            r.commit(r.up, {PAGE: "= T\n\n== S\n\nBravo about `virtctl`.\n"})

        for point in ("after_ja_write", "after_manifest_write"):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as tmp:
                r = _Repos(tmp)
                setup(r)
                res = _translate(r, "--branch", "translate/test", crash=(point, PAGE))
                self.assertEqual(res.code, "crash", res)
                log: list[str] = []
                res = _translate(r, "--resume", now=NEXT_DAY, patches=_order_patches(log))
                self.assertEqual(res.code, 0, res)
                # 記録は呼び出しが終わった時点 (復旧の中の確定は _recover より前に並ぶ)
                self.assertLess(log.index("_recover"), log.index("analyze_file"), log)
                if point == "after_ja_write":
                    self.assertLess(log.index("_finalize_written"), log.index("analyze_file"))
                self.assertEqual(r.statuses(), {"_root/document_header/0": "synced",
                                                "s/section_header/0": "synced",
                                                "s/prose/0": "synced"})
                self.assertEqual(r.read(PAGE), "= T\n\n== S\n\n`virtctl` の段落。\n")

    def test_rc13_interrupted_manual_mark_is_repaired_before_the_audit(self):
        """RC-13: 手動の mark が after_manifest_write で中断 (空行だけの変更)。"""
        from .test_sync_e2e import _mark_patches, _run_cli
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            marked = EN.replace("\n\nThird", "\n\n\nThird")
            r.commit(r.up, {PAGE: marked})
            with self.assertRaises(_SimulatedCrash):
                _run_cli(r, "sync-mark.py", PAGE,
                         patches=_mark_patches(crash_at="after_manifest_write"))
            self.assertEqual(_snapshot(r), EN)
            log: list[tuple[str, str | None]] = []

            def patches(mod):
                real_verify, real_analyze = mod.verify_snapshots, mod.analyze_file

                def verify(*a, **k):
                    result = real_verify(*a, **k)
                    log.append(("verify", _snapshot(r)))
                    return result

                def analyze(*a, **k):
                    log.append(("analyze", _snapshot(r)))
                    return real_analyze(*a, **k)
                return [mock.patch.object(mod, "verify_snapshots", verify),
                        mock.patch.object(mod, "analyze_file", analyze)]

            out, err, code = _run_cli(r, "sync-check.py", patches=patches)
            self.assertEqual(code, 0, err)
            self.assertIn(f"REPAIRED {PAGE}", out)
            self.assertEqual(log, [("verify", marked), ("analyze", marked)])

    def test_rc14_interrupted_page_deletion(self):
        """RC-14: ページの削除で after_snapshot_delete に中断。旧コミットは読めない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), INDEX: (_index_en(_TOPICS), _INDEX_JA)})
            old = r.manifest()["files"][INDEX]["upstream_commit"]
            _git(r.up, "rm", "-q", INDEX)
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            res = _translate(r, "--branch", "translate/test",
                             crash=("after_snapshot_delete", INDEX))
            self.assertEqual(res.code, "crash", res)
            self.assertIn(INDEX, r.manifest()["files"])

            def patches(mod):
                real = mod.git_show
                return [mock.patch.object(
                    mod, "git_show",
                    lambda ref, p: None if (ref, p) == (old, INDEX) else real(ref, p))]

            res = _translate(r, "--resume", now=NEXT_DAY, patches=patches)
            self.assertEqual(res.code, 0, res)
            self.assertNotIn(INDEX, r.manifest()["files"])
            self.assertIsNone(_snapshot(r, INDEX))
            self.assertFalse(os.path.exists(os.path.join(r.ja, INDEX)))

    def test_rc15_nav_after_ja_write(self):
        def setup(r):
            _site(r)
            r.commit(r.up, {NAV: NAV_EN + "* xref:q.adoc[Queue]\n"})

        a, _, resumed = self._compare(setup, ("after_ja_write", NAV))
        self.assertIn(f"FINALIZED   {NAV} (recovered)", resumed.out)
        self.assertNotIn("NAV SYNC", resumed.out)

    def test_rc17_untranslated_block_at_the_same_sha_after_ja_write(self):
        """RC-17: 英語が変わらず未訳のブロックだけを訳したページ (スナップショットは
        処理の前から対象版) で、マニフェストを書く前に中断しても、再開で確定する。"""
        def setup(r):
            r.init_pages({PAGE: (EN, JA_MISSING)})

        a, _, resumed = self._compare(setup, ("after_ja_write", PAGE))
        self.assertIn(f"FINALIZED   {PAGE} (recovered)", resumed.out)
        self.assertEqual(_block(a, PAGE, SECOND)["status"], "synced")

    def test_rc18_v1_manifest_is_saved_before_deleting(self):
        """RC-18: version 1 のマニフェストの初回の実行で、削除の途中で中断しても再開できる。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), NEW_PAGE: (EN, JA_FULL)})
            _to_v1(r)
            _git(r.up, "rm", "-q", NEW_PAGE)
            _git(r.up, "commit", "-q", "-m", "delete")
            res = _translate(r, "--branch", "translate/test",
                             crash=("after_snapshot_delete", NEW_PAGE))
            self.assertEqual(res.code, "crash", res)
            self.assertIn("NOTE        manifest.json migrated to version 2", res.out)
            self.assertEqual(r.manifest()["version"], 2)
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 0, res)
            self.assertNotIn(NEW_PAGE, r.manifest()["files"])
            self.assertFalse(os.path.exists(os.path.join(r.ja, NEW_PAGE)))

    def test_rc19_changed_new_page_is_registered_then_marked(self):
        """RC-19: 登録の前に中断し、手で直した新規ページは、案内どおり sync-init.py と
        sync-mark.py で確定でき、再開で finalized になる。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            self._new_page(r)
            res = _translate(r, "--branch", "translate/test",
                             crash=("after_ja_write", NEW_PAGE))
            self.assertEqual(res.code, "crash", res)
            sha = _progress(r)["target_sha"]
            r.write(r.ja, NEW_PAGE, r.read(NEW_PAGE).replace("訳文", "手で直した訳文"))
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 1, res)
            self.assertIn(f"run sync-init.py --upstream-ref {sha} {NEW_PAGE} and then "
                          f"sync-mark.py --upstream-ref {sha} {NEW_PAGE}", res.out)
            edited = r.read(NEW_PAGE)
            r.run_script("sync-init.py", "--upstream-ref", sha, NEW_PAGE)
            r.run_script("sync-mark.py", "--upstream-ref", sha, NEW_PAGE)
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"FINALIZED   {NEW_PAGE} (marked by hand)", res.out)
            self.assertEqual(r.read(NEW_PAGE), edited)
            self.assertIsNone(_progress(r))

    def test_rc20_restored_page_after_finalize_needs_manual_mark(self):
        """RC-20: マニフェストを書いた後で中断し、日本語を書き込み前に戻すと、古い日本語を
        新しい基準で確定せずにエラーにする。手で直して mark すれば、再開で確定する。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            self._existing(r)
            res = _translate(r, "--branch", "translate/test",
                             crash=("after_manifest_write", PAGE))
            self.assertEqual(res.code, "crash", res)
            sha = _progress(r)["target_sha"]
            _git(r.ja, "checkout", "--", PAGE)
            for _ in range(2):
                res = _translate(r, "--resume", now=NEXT_DAY)
                self.assertEqual(res.code, 1, res)
                self.assertIn(f"ERROR       {PAGE} was restored to its content before the run",
                              res.out)
                self.assertEqual(r.read(PAGE), JA_FULL)
                self.assertEqual(res.ai.jobs, [])
            r.write(r.ja, PAGE, JA_FULL.replace("最初の段落。", "最初の段落 (改訂)。"))
            r.run_script("sync-mark.py", "--upstream-ref", sha, PAGE)
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"FINALIZED   {PAGE} (marked by hand)", res.out)
            self.assertIsNone(_progress(r))

    def test_rc21_deleted_new_page_after_finalize_is_translated_again(self):
        """RC-21: 新規ページを登録した後で中断し、ファイルを消すと、登録を取り消して
        新規ページとして処理し直す (訳はキャッシュから)。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            self._new_page(r)
            res = _translate(r, "--branch", "translate/test",
                             crash=("after_manifest_write", NEW_PAGE))
            self.assertEqual(res.code, "crash", res)
            self.assertIn(NEW_PAGE, r.manifest()["files"])
            os.remove(os.path.join(r.ja, NEW_PAGE))
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"NEW FILE    {NEW_PAGE}", res.out)
            self.assertEqual(res.ai.jobs, [])
            self.assertTrue(os.path.exists(os.path.join(r.ja, NEW_PAGE)))
            self.assertIsNotNone(_snapshot(r, NEW_PAGE))
            self.assertIsNone(_progress(r))

    def test_rc22_interrupted_before_postfix(self):
        """RC-22: 最後のページを確定した後、事後補正の前に中断しても、再開で事後補正を行う。"""
        other = "modules/m/pages/other.adoc"
        en_o = "= O\n\nNote: Remember `oc`.\n"
        ja_o = "= O\n\n注: `oc` を覚えておきます。\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), other: (en_o, ja_o)})
            r.commit(r.up, {PAGE: _edit(EN, ("First paragraph", "First edited paragraph"))})

            def crash_postfix(mod):
                def boom(run):
                    raise _SimulatedCrash("postfix")
                return [mock.patch.object(mod, "_postfix_and_report", boom)]

            res = _translate(r, "--branch", "translate/test", patches=crash_postfix)
            self.assertEqual(res.code, "crash", res)
            self.assertEqual(r.read(other), ja_o)
            written = r.read(PAGE)
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 0, res)
            self.assertNotIn("No changes found", res.out)
            self.assertEqual(r.read(other), "= O\n\nNote: `oc` を覚えておきます。\n")
            self.assertEqual(r.read(PAGE), written)       # 確定したページは書き換えない
            self.assertIsNone(_progress(r))

    def test_rc23_restored_after_status_only_finalize(self):
        """RC-23: 英語が変わらず、失敗したブロックだけを訳し直した確定処理がマニフェストを
        書いた後で中断し、日本語を戻すと、英語のままのブロックを synced で確定せずにエラーにする。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            self._new_page(r)
            res = _translate(r, "--branch", "translate/test",
                             ai=_ScriptedAI([("StorageClass", None)]))
            self.assertEqual(res.code, 1, res)
            before = r.read(NEW_PAGE)                 # SECOND は英語のまま
            res = _translate(r, "--resume", crash=("after_manifest_write", NEW_PAGE))
            self.assertEqual(res.code, "crash", res)
            self.assertEqual(_block(r, NEW_PAGE, SECOND)["status"], "synced")
            r.write(r.ja, NEW_PAGE, before)
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 1, res)
            self.assertIn(f"ERROR       {NEW_PAGE} was restored to its content before the run",
                          res.out)
            self.assertEqual(r.read(NEW_PAGE), before)

    def test_rc24_new_page_edited_before_its_snapshot_was_written(self):
        """RC-24: 新規ページのマニフェストを書いた後、スナップショットの前に中断し、日本語を
        手で直すと、スナップショットを書いてから mark を案内する (mark で確定できる)。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            self._new_page(r)
            res = _translate(r, "--branch", "translate/test",
                             crash=("after_manifest_write", NEW_PAGE))
            self.assertEqual(res.code, "crash", res)
            self.assertIsNone(_snapshot(r, NEW_PAGE))
            sha = _progress(r)["target_sha"]
            r.write(r.ja, NEW_PAGE, r.read(NEW_PAGE).replace("訳文", "手で直した訳文"))
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 1, res)
            self.assertIn(f"REPAIRED {NEW_PAGE} (snapshot restored to {sha})", res.out)
            self.assertIn(f"ERROR       {NEW_PAGE} changed after it was written", res.out)
            mark = r.run_script("sync-mark.py", "--upstream-ref", sha, NEW_PAGE, check=False)
            self.assertEqual(mark.returncode, 0, mark.stdout + mark.stderr)
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"FINALIZED   {NEW_PAGE} (marked by hand)", res.out)
            self.assertIsNone(_progress(r))

    def test_rc25_asset_only_change_interrupted_before_postfix(self):
        """RC-25: 画像だけの変更を書いた後、事後補正の前に中断しても、再開で事後補正を行う。"""
        other = "modules/m/pages/other.adoc"
        en_o = "= O\n\nNote: Remember `oc`.\n"
        ja_o = "= O\n\n注: `oc` を覚えておきます。\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), other: (en_o, ja_o)})
            r.commit(r.up, {"modules/m/images/a.png": "a"})

            def crash_postfix(mod):
                def boom(run):
                    raise _SimulatedCrash("postfix")
                return [mock.patch.object(mod, "_postfix_and_report", boom)]

            res = _translate(r, "--branch", "translate/test", patches=crash_postfix)
            self.assertEqual(res.code, "crash", res)
            self.assertTrue(os.path.exists(os.path.join(r.ja, "modules/m/images/a.png")))
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 0, res)
            self.assertNotIn("No changes found", res.out)
            self.assertEqual(r.read(other), "= O\n\nNote: `oc` を覚えておきます。\n")
            self.assertIsNone(_progress(r))


class TestReviewFixes(unittest.TestCase):
    """TR-44..71: nav.adoc の扱い、antora.yml、アセットの範囲、事後補正の対象、表示、再開、新規ページの重複、範囲、シンボリックリンク。"""

    def test_tr44_module_nav_removed_upstream_is_kept(self):
        """TR-44: モジュールが残り、nav.adoc だけが upstream で消えたら、JA の nav.adoc を残す。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            _git(r.up, "rm", "-q", NAV)
            _git(r.up, "commit", "-q", "-m", "drop nav")
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertEqual(r.read(NAV), NAV_JA)
            self.assertIn(NAV, r.manifest()["files"])
            self.assertNotIn(f"DELETED     {NAV}", res.out)
            self.assertIn("WARNING     modules/m/nav.adoc not found upstream", res.out)

    def test_tr45_unmanaged_nav_is_registered(self):
        """TR-45: マニフェストにない nav.adoc は、内容が同じでも登録する (check の NEW PAGE が消える)。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            data = r.manifest()
            del data["files"][NAV]
            r.write(r.ja, MANIFEST, json.dumps(data, sort_keys=True, indent=2,
                                               ensure_ascii=False) + "\n")
            os.remove(os.path.join(r.ja, SNAP_DIR, NAV))
            r.commit(r.ja, {}, "unmanage nav")
            check = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertIn(NAV, check.split("NEW PAGE")[-1])
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"NAV SYNC    {NAV}: registered in the manifest", res.out)
            self.assertEqual(r.read(NAV), NAV_JA)
            self.assertEqual(_snapshot(r, NAV), NAV_EN)
            self.assertIn(NAV, r.manifest()["files"])
            check = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertNotIn("NEW PAGE", check)

    def test_tr46_blank_line_between_antora_nav_entries(self):
        """TR-46: antora.yml の nav の項目の間に空行があっても、項目を二重に書かない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            two = "- modules/m/nav.adoc\n- modules/n/nav.adoc\n"
            r.commit(r.up, {"antora.yml": ANTORA_EN.replace("- modules/m/nav.adoc\n", two)})
            r.commit(r.ja, {"antora.yml": ANTORA_JA.replace(
                "- modules/m/nav.adoc\n", "- modules/m/nav.adoc\n\n- modules/n/nav.adoc\n")})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            antora = r.read("antora.yml")
            self.assertEqual(antora.count("modules/n/nav.adoc"), 1, antora)
            self.assertEqual(antora.count("modules/m/nav.adoc"), 1, antora)
            self.assertTrue(antora.endswith("nav:\n" + two), antora)

    def test_tr47_asset_scope_is_checked_per_file(self):
        """TR-47: 範囲がアセットのファイルなら、そのファイルだけを同期する。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r, extra_ja={"modules/m/images/c.png": "c"})
            r.commit(r.up, {"modules/m/images/a.png": "a", "modules/m/images/b.png": "b"})
            res = _translate(r, "--branch", "translate/test", "modules/m/images/a.png")
            self.assertEqual(res.code, 0, res)
            images = os.path.join(r.ja, "modules/m/images")
            self.assertEqual(sorted(os.listdir(images)), ["a.png", "c.png"])
            self.assertIn("IMAGE SYNC  modules/m/images/a.png: copied from upstream", res.out)

    def test_tr48_untracked_page_is_not_postfixed(self):
        """TR-48: UNTRACKED のページは、ほかのページの処理があっても事後補正で書き換えない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            hand = "= 手で訳したページ\n\n注記: 手で訳した注記です。\n"
            r.commit(r.ja, {NEW_PAGE: hand})
            r.commit(r.up, {NEW_PAGE: EN, PAGE: _edit(EN, ("First paragraph", "Edited paragraph"))})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"UNTRACKED   {NEW_PAGE}", res.out)
            self.assertEqual(r.read(NEW_PAGE), hand)

    def test_tr49_inline_check_lines_are_printed(self):
        """TR-49: インライン check のファイルごとの結果を、sync-check.py と同じ形で表示する。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.ja, {PAGE: JA_MISSING})          # synced なのに訳がない (MISSING)
            r.commit(r.up, {PAGE: _edit(EN, ("First paragraph", "Edited paragraph"))})
            check = r.run_script("sync-check.py", "--dry-run").stdout
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            report = [line for line in check.split("\n")
                      if line.startswith((f"{PAGE}:", "  OUTDATED", "  MISSING"))]
            self.assertEqual(len(report), 3, check)
            for line in report:
                self.assertIn(line + "\n", res.out)
            self.assertLess(res.out.index(f"{PAGE}:"), res.out.index("CHECKED"))

    def test_tr50_pages_named_nav_are_pages(self):
        """TR-50: pages/ の中の nav.adoc という名前のページは、ほかのページと同じに訳す。"""
        page = "modules/m/pages/nav.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {page: EN})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"NEW FILE    {page}", res.out)
            self.assertIn(page, r.manifest()["files"])

    def test_tr51_resume_does_not_switch_with_uncommitted_changes(self):
        """TR-51: 別のブランチにいて未コミットの変更があれば、--resume は切り替えない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            res = _translate(r, "--branch", "translate/test", crash=("after_writing_record", PAGE))
            self.assertEqual(res.code, "crash", res)
            _git(r.ja, "stash", "-q")       # プログレスファイル (未追跡) は残す
            _git(r.ja, "switch", "-q", "main")
            r.write(r.ja, "modules/m/attachments/mine.yaml", "a: 1\n")
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 1, res)
            self.assertIn("before --resume switches to 'translate/test'", res.err)
            self.assertEqual(_git(r.ja, "branch", "--show-current").strip(), "main")

    def test_tr52_managed_attachment_is_not_overwritten(self):
        """TR-52: マニフェストで管理する attachments/ の .adoc は、アセットの同期で上書きしない。"""
        att = "modules/m/attachments/a.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), att: (EN, JA_FULL)})
            r.commit(r.up, {att: _edit(EN, ("First paragraph", "First edited paragraph"))})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertNotIn(f"ASSET SYNC  {att}", res.out)
            self.assertIn("訳文", r.read(att))
            self.assertNotIn("First edited paragraph", r.read(att))

    def test_tr53_nested_version_in_antora_yml_is_kept(self):
        """TR-53: antora.yml の入れ子の version: は、最上位の version: で置き換えない。"""
        nested = "asciidoc:\n  attributes:\n    version: nested\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            r.commit(r.up, {"antora.yml": ANTORA_EN.replace("version: ~", "version: '2.0'")
                            + nested})
            r.commit(r.ja, {"antora.yml": ANTORA_JA + nested})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            antora = r.read("antora.yml")
            self.assertIn("\nversion: '2.0'\n", antora)
            self.assertIn("    version: nested\n", antora)
            self.assertEqual(antora.count("version:"), 2, antora)

    def test_tr54_duplicate_translation_in_new_page_is_retranslated(self):
        """TR-54: 新規ページで異なる EN が同じ訳になったら、EN から 1 回だけ訳し直す。"""
        same = "同じ訳になってしまった長い段落の文章です。"
        # 1 回目 (新規ページのバッチ) のブロックは英語だけ、訳し直しはセクション名つきの
        # プロンプト。EN の一致率は 0.67 で、言い回しの違いとはみなさない
        ai = _ScriptedAI([
            ("StorageClass",
             lambda t: "StorageClass の段落です。" if "## セクション:" in t else same),
            ("VolumeSnapshot",
             lambda t: "VolumeSnapshot の段落です。" if "## セクション:" in t else same),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {NEW_PAGE: EN})
            res = _translate(r, "--branch", "translate/test", ai=ai)
            self.assertEqual(res.code, 0, res)
            self.assertEqual(res.out.count("RETRANSLATE"), 2, res)
            self.assertEqual([j[0] for j in ai.jobs].count("dup"), 2)
            page = r.read(NEW_PAGE)
            self.assertNotIn(same, page)
            self.assertIn("StorageClass の段落です。", page)
            self.assertIn("VolumeSnapshot の段落です。", page)

    def test_tr55_dry_run_nav_uses_the_repaired_snapshot(self):
        """TR-55: dry-run の nav.adoc の旧 EN は、整合性の確認が復旧したスナップショット。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            new_en = "* xref:p.adoc[Page guide]\n"
            r.commit(r.up, {NAV: new_en})
            r.commit(r.ja, {NAV: "* xref:p.adoc[ページガイド]\n"})
            r.run_script("sync-mark.py", "--upstream-ref", _head(r.up), NAV)
            r.write(r.ja, os.path.join(SNAP_DIR, NAV), NAV_EN)   # スナップショットの書き込み前に中断した状態
            r.commit(r.ja, {}, "interrupted mark")
            res = _translate(r, "--dry-run")
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"REPAIRED {NAV}", res.out)
            self.assertEqual(res.ai.jobs, [])

    def test_tr56_inline_antora_nav_is_left_alone(self):
        """TR-56: antora.yml の nav: がインラインの形なら、nav を同期せずに残す (消さない)。"""
        inline = "nav: [modules/m/nav.adoc]\n"
        block = "nav:\n- modules/m/nav.adoc\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            r.commit(r.up, {"antora.yml": ANTORA_EN.replace(block, inline)
                            .replace("title: Cookbook", "title: Cookbook 2")})
            r.commit(r.ja, {"antora.yml": ANTORA_JA.replace(block, inline)})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertIn("WARNING     antora.yml nav: is not a block list (upstream, JA); "
                          "nav not synced", res.out)
            antora = r.read("antora.yml")
            self.assertIn(inline, antora)
            self.assertIn("title: Cookbook 2\n", antora)

    def test_tr57_mapped_nav_of_ja_only_module_is_synced(self):
        """TR-57: upstream にない日本語のモジュールの nav.adoc を別の場所の英語に対応づけて
        いれば、その英語で同期する。"""
        local = "modules/local/nav.adoc"
        up_nav = "modules/n/nav.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), local: (NAV_EN, NAV_JA)})
            _git(r.up, "rm", "-q", local)
            r.commit(r.up, {up_nav: NAV_EN}, "move nav")
            data = r.manifest()
            data["files"][local]["upstream_path"] = up_nav
            data["files"][local]["upstream_commit"] = _head(r.up)
            r.write(r.ja, MANIFEST, json.dumps(data, sort_keys=True, indent=2,
                                               ensure_ascii=False) + "\n")
            r.commit(r.ja, {}, "map nav")
            new_en = NAV_EN + "* xref:q.adoc[Q guide]\n"
            r.commit(r.up, {up_nav: new_en})
            res = _translate(r, "--branch", "translate/test", "modules/local")
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"NAV SYNC    {local}: +1 xref lines added", res.out)
            self.assertIn("xref:q.adoc[", r.read(local))
            self.assertEqual(_snapshot(r, local), new_en)

    def test_tr58_nav_block_states_follow_restored_line(self):
        """TR-58: check が nav.adoc の欠けを記録した後で日本語の行を戻すと、英語が変わら
        なくてもブロックの状態を synced に戻す。"""
        nav_en = NAV_EN + "* xref:q.adoc[Q]\n"
        nav_ja = NAV_JA + "* xref:q.adoc[Q のページ]\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r, pages={PAGE: (EN, JA_FULL), NAV: (nav_en, nav_ja)})
            r.commit(r.ja, {NAV: NAV_JA})
            r.run_script("sync-check.py")
            r.commit(r.ja, {}, "check")
            self.assertIn("untranslated", r.statuses(NAV).values())
            r.commit(r.ja, {NAV: nav_ja})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"NAV SYNC    {NAV}: manifest updated (Japanese unchanged)", res.out)
            self.assertEqual(set(r.statuses(NAV).values()), {"synced"})
            self.assertEqual(r.read(NAV), nav_ja)

    def test_tr59_scope_covering_the_new_module(self):
        """TR-59: 新しいモジュール全体を含む範囲があれば、その中のページの指定も受け付ける。"""
        new = "modules/new/pages/a.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {new: EN})
            res = _translate(r, "--branch", "translate/test", "modules/new", new)
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"NEW FILE    {new}", res.out)

    def test_tr60_symlinked_module_is_unlinked(self):
        """TR-60: upstream にないモジュールがディレクトリのシンボリックリンクなら、リンクだけを
        消す (リンク先のファイルを消さない)。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            outside = os.path.join(tmp, "outside")
            os.makedirs(os.path.join(outside, "pages"))
            target = os.path.join(outside, "pages", "x.adoc")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("= X\n")
            os.symlink(outside, os.path.join(r.ja, "modules", "linked"))
            _git(r.ja, "add", "modules/linked")
            _git(r.ja, "commit", "-q", "-m", "link module")
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertFalse(os.path.lexists(os.path.join(r.ja, "modules", "linked")))
            self.assertTrue(os.path.exists(target))

    def test_tr61_directory_symlink_under_pages_is_not_followed(self):
        """TR-61: pages/ の下のディレクトリのシンボリックリンクはたどらない (リンク先の
        .adoc を、日本語にだけあるページとして消さない)。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            outside = os.path.join(tmp, "outside")
            os.makedirs(outside)
            target = os.path.join(outside, "x.adoc")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("= X\n")
            os.symlink(outside, os.path.join(r.ja, "modules", "m", "pages", "shared"))
            _git(r.ja, "add", "modules/m/pages/shared")
            _git(r.ja, "commit", "-q", "-m", "link pages")
            r.commit(r.up, {PAGE: _edit(EN, ("First paragraph", "First edited paragraph"))})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertTrue(os.path.exists(target))
            self.assertNotIn("shared/x.adoc", res.out)

    def test_tr62_dry_run_shows_manifest_only_nav_update(self):
        """TR-62: TR-58 の状態の --dry-run は、nav.adoc のマニフェストの更新を表示する (書かない)。"""
        nav_en = NAV_EN + "* xref:q.adoc[Q]\n"
        nav_ja = NAV_JA + "* xref:q.adoc[Q のページ]\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r, pages={PAGE: (EN, JA_FULL), NAV: (nav_en, nav_ja)})
            r.commit(r.ja, {NAV: NAV_JA})
            r.run_script("sync-check.py")
            r.commit(r.ja, {}, "check")
            r.commit(r.ja, {NAV: nav_ja})
            before = r.manifest()
            res = _translate(r, "--dry-run")
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"NAV SYNC    {NAV}: manifest updated (Japanese unchanged)", res.out)
            self.assertNotIn("No changes found", res.out)
            self.assertEqual(r.manifest(), before)

    def test_tr63_nested_nav_key_in_antora_yml(self):
        """TR-63: antora.yml の入れ子の nav: (asciidoc.attributes.nav) は、最上位の nav と
        取り違えない。"""
        nested = "asciidoc:\n  attributes:\n    nav: plain\n"
        two = "nav:\n- modules/m/nav.adoc\n- modules/n/nav.adoc\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r)
            r.commit(r.up, {"antora.yml": ANTORA_EN.replace("nav:\n- modules/m/nav.adoc\n",
                                                            nested + two)})
            r.commit(r.ja, {"antora.yml": ANTORA_JA.replace(
                "nav:\n- modules/m/nav.adoc\n", nested + "nav:\n- modules/m/nav.adoc\n")})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertNotIn("is not a block list", res.out)
            antora = r.read("antora.yml")
            self.assertIn("    nav: plain\n", antora)
            self.assertTrue(antora.endswith(two), antora)

    def test_tr64_new_page_progress_counts_blocks(self):
        """TR-64: 新規ページの進捗はブロックで数える (タイトルとコメントのあるコードブロックも
        1 つ。再開で cached が全体を超えない)。"""
        code = "\n[source,bash]\n.Create the VM\n----\n# Create the VM\noc apply -f vm.yaml\n----\n"
        pattern = re.compile(r"TRANSLATING \S+ \((\d+) blocks, (\d+) cached\)(\.*)\n")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {NEW_PAGE: EN + code})
            res = _translate(r, "--branch", "translate/test",
                             crash=("after_writing_record", NEW_PAGE))
            self.assertEqual(res.code, "crash", res)
            total, cached, dots = pattern.search(res.out).groups()
            self.assertEqual((cached, len(dots)), ("0", int(total)), res.out)
            # 書き出す前の中断なので、再開は新規ページとして処理し直す (訳はキャッシュから)
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 0, res)
            self.assertEqual(res.ai.jobs, [])
            total2, cached2, dots2 = pattern.search(res.out).groups()
            self.assertEqual(total2, total)
            self.assertLessEqual(int(cached2), int(total2), res.out)
            self.assertGreater(int(cached2), 0)
            self.assertEqual(len(dots2), int(total2), res.out)

    def test_tr65_managed_page_under_symlink_is_not_deleted(self):
        """TR-65: マニフェストから消すページの親ディレクトリがシンボリックリンクなら、リンク先の
        ファイルを消さない (エントリは取り除く)。"""
        sub = "modules/m/pages/sub/x.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), sub: (EN, JA_FULL)})
            outside = os.path.join(tmp, "outside")
            _git(r.ja, "rm", "-q", "-r", "--cached", "modules/m/pages/sub")
            shutil.move(os.path.join(r.ja, "modules/m/pages/sub"), outside)
            os.symlink(outside, os.path.join(r.ja, "modules/m/pages/sub"))
            _git(r.ja, "add", "modules/m/pages/sub")
            _git(r.ja, "commit", "-q", "-m", "link sub")
            _git(r.up, "rm", "-q", sub)
            _git(r.up, "commit", "-q", "-m", "drop sub")
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"WARNING     {sub} is under a symbolic link; not deleted", res.out)
            self.assertTrue(os.path.exists(os.path.join(outside, "x.adoc")))
            self.assertNotIn(sub, r.manifest()["files"])

    def test_tr66_mapped_upstream_nav_is_not_registered_again(self):
        """TR-66: 日本語の nav.adoc に対応づけた英語の nav.adoc を、全体の同期で別の日本語の
        nav.adoc として作らない。"""
        local = "modules/local/nav.adoc"
        up_nav = "modules/n/nav.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), local: (NAV_EN, NAV_JA)})
            _git(r.up, "rm", "-q", local)
            r.commit(r.up, {up_nav: NAV_EN}, "move nav")
            data = r.manifest()
            data["files"][local]["upstream_path"] = up_nav
            data["files"][local]["upstream_commit"] = _head(r.up)
            r.write(r.ja, MANIFEST, json.dumps(data, sort_keys=True, indent=2,
                                               ensure_ascii=False) + "\n")
            r.commit(r.ja, {}, "map nav")
            r.commit(r.up, {up_nav: NAV_EN + "* xref:q.adoc[Q guide]\n"})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertIn(f"NAV SYNC    {local}: +1 xref lines added", res.out)
            self.assertFalse(os.path.exists(os.path.join(r.ja, up_nav)))
            self.assertNotIn(up_nav, r.manifest()["files"])

    def test_tr68_symlinked_asset_is_not_written_through(self):
        """TR-68: attachments/ や images/ の中のファイルやディレクトリがシンボリックリンクなら、
        リンク先に書き込まない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            outside = os.path.join(tmp, "outside.png")
            with open(outside, "w", encoding="utf-8") as fh:
                fh.write("mine")
            images = os.path.join(r.ja, "modules/m/images")
            os.makedirs(images)
            os.symlink(outside, os.path.join(images, "a.png"))
            _git(r.ja, "add", "modules/m/images/a.png")
            _git(r.ja, "commit", "-q", "-m", "link image")
            r.commit(r.up, {"modules/m/images/a.png": "upstream"})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertIn("WARNING     modules/m/images/a.png is a symbolic link or under one; "
                          "not synced", res.out)
            with open(outside, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "mine")

    def test_tr69_antora_nav_uses_the_mapped_ja_nav(self):
        """TR-69: 全体の同期で、antora.yml の nav には、対応づけた英語の nav.adoc の代わりに
        日本語の nav.adoc を載せる。"""
        local = "modules/local/nav.adoc"
        up_nav = "modules/n/nav.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _site(r, pages={PAGE: (EN, JA_FULL), local: (NAV_EN, NAV_JA)})
            _git(r.up, "rm", "-q", local)
            r.commit(r.up, {up_nav: NAV_EN, "antora.yml": ANTORA_EN + f"- {up_nav}\n"},
                     "move nav")
            data = r.manifest()
            data["files"][local]["upstream_path"] = up_nav
            data["files"][local]["upstream_commit"] = _head(r.up)
            r.write(r.ja, MANIFEST, json.dumps(data, sort_keys=True, indent=2,
                                               ensure_ascii=False) + "\n")
            r.commit(r.ja, {"antora.yml": ANTORA_JA + f"- {local}\n"}, "map nav")
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            antora = r.read("antora.yml")
            self.assertIn(f"- {local}\n", antora)
            self.assertNotIn(up_nav, antora)

    def test_tr70_mapped_page_whose_path_appears_upstream_is_held(self):
        """TR-70: 別の英語に対応づけたページで、その英語が日本語のパスに移ったら、消さずに
        HOLD にする。"""
        ja_path = NEW_PAGE
        src = "modules/m/pages/src.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), src: (EN, JA_FULL)})
            data = r.manifest()
            entry = data["files"].pop(src)
            entry["upstream_path"] = src
            data["files"][ja_path] = entry
            snap = os.path.join(r.ja, SNAP_DIR)
            os.rename(os.path.join(snap, src), os.path.join(snap, ja_path))
            os.rename(os.path.join(r.ja, src), os.path.join(r.ja, ja_path))
            r.write(r.ja, MANIFEST, json.dumps(data, sort_keys=True, indent=2,
                                               ensure_ascii=False) + "\n")
            _git(r.ja, "add", "-A")
            _git(r.ja, "commit", "-q", "-m", "map page")
            _git(r.up, "mv", src, ja_path)
            _git(r.up, "commit", "-q", "-m", "move src")
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 1, res)
            self.assertIn(f"HOLD        {ja_path} (mapped to {src}, which was removed upstream",
                          res.out)
            self.assertEqual(r.read(ja_path), JA_FULL)
            self.assertIn(ja_path, r.manifest()["files"])
            self.assertNotIn(f"DELETED     {ja_path}", res.out)

    def test_tr71_module_with_only_the_generated_pdf_is_not_deleted_again(self):
        """TR-71: モジュールの削除で残した CI の PDF だけのディレクトリを、次の実行でまた
        削除の対象にしない。"""
        pdf = "modules/appendix/attachments/ocp-virt-cookbook_ja.pdf"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.ja, {pdf: "pdf"})
            res = _translate(r, "--branch", "translate/test")
            self.assertEqual(res.code, 0, res)
            self.assertNotIn("DELETED", res.out)
            self.assertIn("No changes found", res.out)
            self.assertTrue(os.path.exists(os.path.join(r.ja, pdf)))

    def test_tr67_malformed_progress_record(self):
        """TR-67: プログレスファイルの記録が壊れていれば、ブランチを切り替える前にエラーにする。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            res = _translate(r, "--branch", "translate/test", crash=("after_writing_record", PAGE))
            self.assertEqual(res.code, "crash", res)
            good = _progress(r)
            _git(r.ja, "stash", "-q")
            _git(r.ja, "switch", "-q", "main")
            cases = {
                "null record": ({PAGE: None}, f"files['{PAGE}'] is not a record"),
                "no finalize_time": (
                    {PAGE: {k: v for k, v in good["files"][PAGE].items()
                            if k != "finalize_time"}},
                    f"files['{PAGE}']: 'finalize_time' is missing or invalid"),
                "pair with two items": (
                    {PAGE: {**good["files"][PAGE], "pairs": [[0, 0]]}},
                    f"files['{PAGE}']: 'pairs' is missing or invalid"),
            }
            for name, (files, message) in cases.items():
                with self.subTest(name):
                    r.write(r.ja, PROGRESS, json.dumps({**good, "files": files}))
                    res = _translate(r, "--resume", now=NEXT_DAY)
                    self.assertEqual(res.code, 1, res)
                    self.assertIn(message, res.err)
                    self.assertEqual(_git(r.ja, "branch", "--show-current").strip(), "main")


class TestOtherToolFixes(unittest.TestCase):
    """MK-13、14、MG-08: sync-mark.py と sync-init.py の、Codex のレビューで見つかった問題。"""

    def test_mk13_mark_without_snapshot_is_an_error(self):
        """MK-13: 管理対象なのにスナップショットがないファイルは、空の旧側として確定しない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            before = r.manifest()
            os.remove(os.path.join(r.ja, SNAP_DIR, PAGE))
            res = r.run_script("sync-mark.py", PAGE, check=False)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn(f"ERROR     {PAGE} (snapshot not found)", res.stdout)
            self.assertEqual(r.manifest(), before)

    def test_mk14_mark_on_another_branch_does_not_confirm_recovery(self):
        """MK-14: 中断した翻訳と別のブランチで mark しても、再開の確定 (mark_confirmed) を
        記録しない。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN_TWO_EDITS})
            res = _translate(r, "--branch", "translate/test", crash=("after_ja_write", PAGE))
            self.assertEqual(res.code, "crash", res)
            sha = _progress(r)["target_sha"]
            r.write(r.ja, PAGE, r.read(PAGE).replace("訳文", "手で直した訳文"))
            res = _translate(r, "--resume", now=NEXT_DAY)
            self.assertEqual(res.code, 1, res)
            _commit_all(r, "wip")
            _git(r.ja, "switch", "-q", "-c", "other")
            mark = r.run_script("sync-mark.py", "--upstream-ref", sha, PAGE, check=False)
            self.assertEqual(mark.returncode, 0, mark.stdout + mark.stderr)
            self.assertIn(f"NOTE      {PAGE} is not confirmed for --resume", mark.stdout)
            self.assertNotIn("mark_confirmed", _progress(r)["files"][PAGE])
            # 翻訳のブランチで mark すれば記録する
            _git(r.ja, "switch", "-q", "translate/test")
            mark = r.run_script("sync-mark.py", "--upstream-ref", sha, PAGE, check=False)
            self.assertEqual(mark.returncode, 0, mark.stdout + mark.stderr)
            self.assertIn("mark_confirmed", _progress(r)["files"][PAGE])

    def test_mg08_init_force_on_v1_manifest_survives_interruption(self):
        """MG-08: version 1 のマニフェストで sync-init --force が途中で止まっても、次の check が動く。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), NEW_PAGE: (EN, JA_FULL)})
            _to_v1(r)
            r.commit(r.up, {PAGE: EN_TWO_EDITS, NEW_PAGE: EN_TWO_EDITS})
            spec = importlib.util.spec_from_file_location(
                "sync_init_tr", os.path.join(_TOOL_ROOT, "sync-init.py"))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            writes = []

            def write(path, text, *a, **k):
                writes.append(path)
                if len(writes) == 2:          # 2 つめのファイルのスナップショットで止める
                    raise _SimulatedCrash("init")
                return real(path, text, *a, **k)

            real = mod.atomic_write_text
            cwd = os.getcwd()
            os.chdir(r.ja)
            try:
                with mock.patch.object(mod, "atomic_write_text", write), \
                        mock.patch.object(sys, "argv", ["sync-init.py", "--force", PAGE, NEW_PAGE]), \
                        contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(_SimulatedCrash):
                        mod.main()
            finally:
                os.chdir(cwd)
            self.assertEqual(r.manifest()["version"], 2)
            check = r.run_script("sync-check.py", "--dry-run", check=False)
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)


if __name__ == "__main__":
    unittest.main()
