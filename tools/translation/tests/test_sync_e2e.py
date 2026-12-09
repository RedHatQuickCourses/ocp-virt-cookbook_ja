#!/usr/bin/env python3
"""翻訳同期ツールの end-to-end テスト。

一時ディレクトリに英語版 (upstream) と日本語版の git リポジトリを作り、
``sync-init.py`` / ``sync-check.py`` はそのまま実行し、``sync-translate.py``
は AI 呼び出しだけを差し替えて ``main()`` を実行する。ライブラリ関数の
単体テストでは確かめられない「スクリプトが正しく呼び出しているか」を検証する。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = "modules/m/pages/p.adoc"
NEW_PAGE = "modules/m/pages/q.adoc"
MANIFEST = "tools/translation/manifest.json"
PROGRESS = "tools/translation/.translate-progress.json"

# 各段落に英数字の語 (virtctl / StorageClass / VolumeSnapshot) を入れ、
# 照合が段落を取り違えないようにする
EN = (
    "= Title\n\n== Intro\n\n"
    "First paragraph about `virtctl`.\n\n"
    "Second paragraph about `StorageClass` objects.\n\n"
    "Third paragraph about `VolumeSnapshot` objects.\n"
)
JA_FULL = (
    "= タイトル\n\n== はじめに\n\n"
    "`virtctl` に関する最初の段落。\n\n"
    "`StorageClass` オブジェクトに関する 2 番目の段落。\n\n"
    "`VolumeSnapshot` オブジェクトに関する 3 番目の段落。\n"
)
JA_MISSING = JA_FULL.replace("`StorageClass` オブジェクトに関する 2 番目の段落。\n\n", "")
SECOND = "intro/prose/1"   # JA_MISSING に欠けている EN ブロック


def _git(cwd: str, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout


def _load_sync_translate():
    spec = importlib.util.spec_from_file_location(
        "sync_translate_e2e", os.path.join(_TOOL_ROOT, "sync-translate.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Repos:
    """upstream (英語) と ja のリポジトリ。ja は upstream をリモートに持つ。"""

    def __init__(self, tmp: str) -> None:
        self.up = os.path.join(tmp, "upstream")
        self.ja = os.path.join(tmp, "ja")
        for d in (self.up, self.ja):
            os.makedirs(d)
            _git(d, "init", "-q", "-b", "main")
            _git(d, "config", "user.email", "test@example.invalid")
            _git(d, "config", "user.name", "test")
            _git(d, "config", "commit.gpgsign", "false")
            _git(d, "config", "core.hooksPath", "/dev/null")
        _git(self.ja, "remote", "add", "upstream", self.up)

    def write(self, repo: str, rel: str, content: str) -> None:
        path = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)

    def read(self, rel: str) -> str:
        with open(os.path.join(self.ja, rel), encoding="utf-8") as fh:
            return fh.read()

    def commit(self, repo: str, files: dict[str, str], msg: str = "c") -> None:
        for rel, content in files.items():
            self.write(repo, rel, content)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", msg)
        if repo == self.up:
            _git(self.ja, "fetch", "-q", "upstream")

    def run_script(self, name: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        r = subprocess.run(
            [sys.executable, os.path.join(_TOOL_ROOT, name), *args],
            cwd=self.ja, capture_output=True, text=True,
        )
        if check and r.returncode != 0:
            raise AssertionError(f"{name} failed:\n{r.stdout}\n{r.stderr}")
        return r

    def clone(self, tmp: str) -> "_Repos":
        """同じ初期状態のリポジトリを複製する (コミットの SHA も同じ)。"""
        import shutil
        other = object.__new__(_Repos)
        other.up = os.path.join(tmp, "upstream")
        other.ja = os.path.join(tmp, "ja")
        shutil.copytree(self.up, other.up, symlinks=True)
        shutil.copytree(self.ja, other.ja, symlinks=True)
        _git(other.ja, "remote", "set-url", "upstream", other.up)
        return other

    def init_pages(self, pages: dict[str, tuple[str, str]]) -> None:
        """EN を upstream に、JA を ja に置き、sync-init で登録してコミットする。"""
        self.commit(self.up, {rel: en for rel, (en, _) in pages.items()})
        self.commit(self.ja, {rel: ja for rel, (_, ja) in pages.items()})
        self.run_script("sync-init.py", *pages)
        self.commit(self.ja, {}, "init manifest")

    def fingerprint(self) -> dict[str, str]:
        """マニフェストと originals/ のバイト列のハッシュ。"""
        import hashlib
        out = {}
        tool = os.path.join(self.ja, "tools", "translation")
        for dirpath, _, names in os.walk(tool):
            for name in names:
                path = os.path.join(dirpath, name)
                rel = os.path.relpath(path, self.ja)
                if rel == MANIFEST or rel.startswith("tools/translation/originals/"):
                    with open(path, "rb") as fh:
                        out[rel] = hashlib.sha256(fh.read()).hexdigest()
        return out

    def set_status(self, rel: str, changes: dict[str, dict | None]) -> None:
        """マニフェストのブロックを書き換えてコミットする (None は削除)。"""
        data = self.manifest()
        blocks = data["files"][rel]["blocks"]
        for bid, info in changes.items():
            if info is None:
                blocks.pop(bid, None)
            else:
                blocks.setdefault(bid, {}).update(info)
        self.write(self.ja, MANIFEST, json.dumps(data, sort_keys=True, indent=2,
                                                 ensure_ascii=False) + "\n")
        self.commit(self.ja, {}, "edit manifest")

    def statuses(self, rel: str = PAGE) -> dict[str, str]:
        with open(os.path.join(self.ja, MANIFEST), encoding="utf-8") as fh:
            data = json.load(fh)
        return {k: v["status"] for k, v in data["files"][rel]["blocks"].items()}

    def manifest(self) -> dict:
        with open(os.path.join(self.ja, MANIFEST), encoding="utf-8") as fh:
            return json.load(fh)

    def init_synced(self, ja_content: str) -> None:
        """EN を upstream に置き、ja_content を JA として sync-init で登録する。"""
        self.commit(self.up, {PAGE: EN})
        self.commit(self.ja, {PAGE: ja_content})
        self.run_script("sync-init.py", PAGE)
        self.commit(self.ja, {}, "init manifest")


class _FakeAI:
    """AI 呼び出しの代役。``fail_marker`` を含むテキストは失敗 (None) にする。"""

    def __init__(self, fail_marker: str | None = None,
                 template: str = "訳文{n}。") -> None:
        self.fail_marker = fail_marker
        self.template = template
        self.calls: list[str] = []

    def translate(self, text: str) -> str | None:
        self.calls.append(text)
        if self.fail_marker and self.fail_marker in text:
            return None
        first = text.strip().split("\n")[0]
        m = re.match(r"^(=+ )", first)
        return (m.group(1) if m else "") + self.template.format(n=len(self.calls))

    def patches(self, mod):
        return [
            mock.patch.object(mod, "_call_ai", lambda info, prompt, *a, **k: self.translate(prompt)),
            mock.patch.object(mod, "_call_ai_batch",
                              lambda info, texts, rules: [self.translate(t) for t in texts]),
            mock.patch.object(mod, "_call_ai_batch_full",
                              lambda info, prompts: [self.translate(p) for p in prompts]),
        ]


class _FakeHTTP:
    """Gemini REST API の代役。送られたリクエストの JSON を記録する。"""

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def urlopen(self, req, timeout=None):
        self.payloads.append(json.loads(req.data.decode("utf-8")))
        body = json.dumps(
            {"candidates": [{"content": {"parts": [{"text": "訳文。"}]}}]}
        ).encode("utf-8")

        class _Resp:
            def getheaders(self):
                return []

            def read(self):
                return body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return _Resp()

    def texts(self) -> list[str]:
        return [p["contents"][0]["parts"][0]["text"] for p in self.payloads]


def _run_main(repos: _Repos, *args: str, fake: _FakeAI | None = None,
              http: _FakeHTTP | None = None) -> str:
    """sync-translate.py の main() を ja リポジトリで実行し、標準出力を返す。

    ``fake`` を渡すと AI 呼び出し関数を差し替える。``http`` を渡すと
    HTTP 送信だけを差し替え、プロンプトの組み立てと送信は実際のコードを通す。
    どちらの場合も実際のネットワークには出ない。
    """
    import contextlib
    import io

    mod = _load_sync_translate()
    cwd = os.getcwd()
    out = io.StringIO()
    os.chdir(repos.ja)
    try:
        with contextlib.ExitStack() as stack:
            # 本物の _validate_gemini を通す (既定モデルの決定もテスト対象)
            stack.enter_context(mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}))
            if fake is not None:
                for p in fake.patches(mod):
                    stack.enter_context(p)
            stack.enter_context(mock.patch(
                "urllib.request.urlopen",
                side_effect=http.urlopen if http is not None
                else AssertionError("network access in test"),
            ))
            stack.enter_context(mock.patch("time.sleep", lambda s: None))
            stack.enter_context(mock.patch.object(
                sys, "argv", ["sync-translate.py", *args]))
            stack.enter_context(contextlib.redirect_stdout(out))
            mod.main()
    finally:
        os.chdir(cwd)
    return out.getvalue()


def _run_cli(repos: _Repos, script: str, *args: str, patches=None):
    """スクリプトを同じプロセスで新しくロードして ``main()`` を実行する。

    ``patches`` はロードしたモジュールを受け取り、``mock.patch`` などの
    コンテキストマネージャのリストを返す関数。

    Returns:
        ``(標準出力, 標準エラー, 終了コード)``。
    """
    import contextlib
    import io

    spec = importlib.util.spec_from_file_location(
        script.replace("-", "_").replace(".py", "") + "_cli",
        os.path.join(_TOOL_ROOT, script),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out, err = io.StringIO(), io.StringIO()
    code = 0
    cwd = os.getcwd()
    os.chdir(repos.ja)
    try:
        with contextlib.ExitStack() as stack:
            for p in (patches(mod) if patches else []):
                stack.enter_context(p)
            stack.enter_context(mock.patch.object(sys, "argv", [script, *args]))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            try:
                mod.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    finally:
        os.chdir(cwd)
    return out.getvalue(), err.getvalue(), code


class TestSyncInitCoverage(unittest.TestCase):
    """Bug 1: sync-init.py は JA にないブロックを new で登録する。"""

    def test_missing_block_registered_as_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_synced(JA_MISSING)
            st = r.statuses()
            self.assertEqual(st[SECOND], "new")
            self.assertEqual(
                {k for k, v in st.items() if v != "synced"}, {SECOND}
            )


class TestSyncCheckCoverage(unittest.TestCase):
    """sync-check.py: synced なのに JA にないブロックを検出して new に戻す。"""

    def test_missing_block_detected_and_marked_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_synced(JA_FULL)
            self.assertEqual(set(r.statuses().values()), {"synced"})
            r.write(r.ja, PAGE, JA_MISSING)

            dry = r.run_script("sync-check.py", "--dry-run")
            self.assertIn("MISSING", dry.stdout)
            self.assertEqual(r.statuses()[SECOND], "synced")  # dry-run は書き込まない

            real = r.run_script("sync-check.py")
            self.assertIn(f"MISSING   {SECOND}", real.stdout)
            self.assertEqual(r.statuses()[SECOND], "new")

    def test_new_block_not_downgraded_to_outdated(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_synced(JA_MISSING)   # SECOND は new
            changed = EN.replace("Second paragraph", "Second, revised paragraph").replace(
                "Third paragraph", "Third, revised paragraph")
            r.commit(r.up, {PAGE: changed})
            r.run_script("sync-check.py")
            st = r.statuses()
            self.assertEqual(st[SECOND], "new")
            self.assertEqual(st["intro/prose/2"], "outdated")


class TestSyncTranslateMain(unittest.TestCase):
    """sync-translate.py main(): 訳漏れの検出 → 翻訳 → 完了したファイルだけ synced。"""

    def _setup_gap(self, tmp: str) -> _Repos:
        """旧来の登録 (JA を確認せず全 synced) のあとに訳漏れがある状態。"""
        r = _Repos(tmp)
        r.init_synced(JA_FULL)
        r.commit(r.ja, {PAGE: JA_MISSING}, "lose a paragraph")
        return r

    def test_gap_is_detected_translated_and_marked(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._setup_gap(tmp)
            fake = _FakeAI()
            out = _run_main(r, "--branch", "translate/test", fake=fake)

            self.assertIn(f"MISSING     {PAGE}: 1 blocks", out)
            ja = r.read(PAGE)
            # 欠けていた段落が、1 番目と 3 番目の段落の間に入る
            self.assertRegex(ja, r"最初の段落。\n\n訳文 \d+。\n\n`VolumeSnapshot`")
            self.assertEqual(len(fake.calls), 1)
            self.assertEqual(set(r.statuses().values()), {"synced"})
            self.assertFalse(os.path.exists(os.path.join(r.ja, PROGRESS)))
            self.assertEqual(
                _git(r.ja, "branch", "--show-current").strip(), "translate/test"
            )

    def test_failed_block_stays_pending_and_resume_retries_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._setup_gap(tmp)
            out = _run_main(r, "--branch", "translate/test",
                           fake=_FakeAI(fail_marker="StorageClass"))

            self.assertIn("--resume", out)
            self.assertEqual(r.statuses()[SECOND], "new")
            with open(os.path.join(r.ja, PROGRESS), encoding="utf-8") as fh:
                progress = json.load(fh)
            self.assertNotIn(PAGE, progress.get("completed_files", []))

            # --resume で、失敗したファイルが再処理される
            fake = _FakeAI()
            _run_main(r, "--resume", fake=fake)
            self.assertEqual(len(fake.calls), 1)
            self.assertNotIn("Second paragraph", r.read(PAGE))
            self.assertEqual(set(r.statuses().values()), {"synced"})
            self.assertFalse(os.path.exists(os.path.join(r.ja, PROGRESS)))

    def test_translations_are_formatted(self):
        """step 10: AI の出力に全角括弧や和欧間のスペース抜けがあっても整形される。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = self._setup_gap(tmp)
            _run_main(r, "--branch", "translate/test",
                      fake=_FakeAI(template="訳文{n}（例）でIPを使う。"))
            ja = r.read(PAGE)
            self.assertIn("訳文 1 (例) で IP を使う。", ja)
            self.assertNotIn("（", ja)

    def test_new_file_failed_block_stays_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_synced(JA_FULL)
            r.commit(r.up, {NEW_PAGE: EN.replace("= Title", "= Another")})
            _run_main(r, "--branch", "translate/test",
                      fake=_FakeAI(fail_marker="StorageClass"))

            self.assertTrue(os.path.exists(os.path.join(r.ja, NEW_PAGE)))
            st = r.statuses(NEW_PAGE)
            self.assertEqual(st[SECOND], "new")
            self.assertEqual(
                {k for k, v in st.items() if v != "synced"}, {SECOND}
            )


class TestGeminiRequests(unittest.TestCase):
    """Gemini に送るリクエスト: 用語集と thinking level。"""

    NEW_FILE = (
        "= Another\n\n== Usage\n\n"
        "Use `virtctl` to manage live migration of VMs.\n\n"
        "[source,bash]\n----\n# List the virtual machines\noc get vm\n----\n"
    )

    def _scenario(self, tmp: str) -> _Repos:
        """既存ファイルの訳漏れ (新規ブロックの翻訳) と新規ファイル
        (全文翻訳とコードコメント翻訳) の両方を含む状態。"""
        r = _Repos(tmp)
        r.init_synced(JA_FULL)
        r.commit(r.ja, {PAGE: JA_MISSING}, "lose a paragraph")
        r.commit(r.up, {NEW_PAGE: self.NEW_FILE})
        return r

    def test_glossary_and_thinking_level_in_every_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._scenario(tmp)
            http = _FakeHTTP()
            _run_main(r, "--branch", "translate/test", http=http)

            texts = http.texts()
            # 新規ブロック・新規ファイル・コードコメントの各プロンプトを通っている
            self.assertTrue(any("StorageClass" in t for t in texts))
            self.assertTrue(any("live migration" in t for t in texts))
            self.assertTrue(any("# List the virtual machines" in t for t in texts))
            for t in texts:
                self.assertIn("カタカナ表記:", t)
                self.assertIn("live migration → ライブマイグレーション", t)
            for p in http.payloads:
                self.assertEqual(
                    p.get("generationConfig", {}).get("thinkingConfig"),
                    {"thinkingLevel": "low"},
                )

    def test_thinking_level_none_omits_generation_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._scenario(tmp)
            http = _FakeHTTP()
            _run_main(r, "--branch", "translate/test", "--thinking-level", "none",
                      http=http)
            self.assertTrue(http.payloads)
            for p in http.payloads:
                self.assertNotIn("generationConfig", p)

    def test_default_model_is_used_in_request_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._scenario(tmp)
            urls: list[str] = []
            http = _FakeHTTP()
            orig = http.urlopen

            def record(req, timeout=None):
                urls.append(req.full_url)
                return orig(req, timeout)

            http.urlopen = record
            _run_main(r, "--branch", "translate/test", http=http)
            self.assertTrue(urls)
            for u in urls:
                self.assertIn("/models/gemini-4-hydrogen:generateContent", u)


# =========================================================================
# check と status (SYNC-TEST-SPEC 4.4 CK、4.5 ST、4.8 BC)
# =========================================================================

INDEX = "modules/m/pages/index.adoc"
NAV = "modules/m/nav.adoc"
_RE_LINE = re.compile(r"^  (\S+)\s+(\S+)(?:\s+\((.*)\))?$")


def _index_en(items: list[str]) -> str:
    return "= Title\n\n== Topics\n\n" + "\n\n".join(items) + "\n"


def _topic(k: int) -> str:
    return f"* xref:t{k}.adoc[Topic {k}]: Describes topic {k}."


_TOPICS = [_topic(k) for k in range(15)]
# JA の各項目は 2 行 (前後の項目と行が重ならない)
_INDEX_JA = "= タイトル\n\n== トピック\n\n" + "\n\n".join(
    f"* xref:t{k}.adoc[トピック {k}]: トピック {k} の説明。\n補足 {k}。" for k in range(15)
) + "\n"
_TOPIC7_EDITED = "* xref:t7.adoc[Topic 7]: Describes topic 7 in more detail."
_NEW_TOPIC = "* xref:new.adoc[New topic]: Describes the new topic."


def _ja_lines(text: str, needle: str) -> tuple[int, int]:
    """JA の項目 (needle を含む行から始まる 2 行) の行番号。"""
    lines = text.split("\n")
    start = next(i for i, line in enumerate(lines) if needle in line) + 1
    return start, start + 1


def _report(stdout: str) -> list[tuple[str, str, str]]:
    """ブロックの行を ``(ラベル, ID, 括弧の中)`` のリストにする。"""
    out = []
    for line in stdout.splitlines():
        m = _RE_LINE.match(line)
        if m and m.group(1).isupper():
            out.append((m.group(1), m.group(2), m.group(3) or ""))
    return out


class TestCheckReport(unittest.TestCase):
    """CK-01..08: 新しい対応づけによる check の報告。"""

    def _index_repos(self, tmp: str) -> _Repos:
        r = _Repos(tmp)
        r.init_pages({INDEX: (_index_en(_TOPICS), _INDEX_JA)})
        return r

    def test_ck01_edit_next_to_insert(self):
        """CK-01: 受け入れ条件 1 のページを --dry-run で"""
        with tempfile.TemporaryDirectory() as tmp:
            r = self._index_repos(tmp)
            new = _TOPICS[:7] + [_TOPIC7_EDITED, _NEW_TOPIC] + _TOPICS[8:]
            r.commit(r.up, {INDEX: _index_en(new)})
            before = r.fingerprint()
            out = r.run_script("sync-check.py", "--dry-run").stdout
            a, b = _ja_lines(_INDEX_JA, "トピック 7]")
            self.assertEqual(_report(out), [
                ("OUTDATED", "topics/list_item/7", f"ja: L{a}-{b}"),
                ("NEW", "topics/list_item/8", f"after ja: L{b}"),
            ])
            self.assertIn("  7 blocks kept (IDs shifted)", out)
            self.assertRegex(out, r"^TARGET    upstream/main = [0-9a-f]{40}$"
                             .replace("^", "(?m)^"))
            self.assertEqual(r.fingerprint(), before)

    def test_ck02_insert_before_edit_verbose(self):
        """CK-02: 旧 /7 を編集し、その前に 1 項目を挿入 (--verbose)"""
        with tempfile.TemporaryDirectory() as tmp:
            r = self._index_repos(tmp)
            new = _TOPICS[:7] + [_NEW_TOPIC, _TOPIC7_EDITED] + _TOPICS[8:]
            r.commit(r.up, {INDEX: _index_en(new)})
            out = r.run_script("sync-check.py", "--dry-run", "--verbose").stdout
            a, b = _ja_lines(_INDEX_JA, "トピック 7]")
            report = _report(out)
            self.assertIn(
                ("OUTDATED", "topics/list_item/8", f"ja: L{a}-{b}; was topics/list_item/7"),
                report,
            )
            self.assertIn(f"    -{_topic(7)}", out)
            self.assertIn(f"    +{_TOPIC7_EDITED}", out)
            self.assertIn(("NEW", "topics/list_item/7", f"after ja: L{a - 2}"), report)
            self.assertIn(f"    {_NEW_TOPIC}", out)

    def test_ck03_target_is_fixed(self):
        """CK-03: ref を SHA に解決した直後に upstream/main が進んでも、最初の SHA を読む"""
        nav = "* xref:index.adoc[Index]\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({
                INDEX: (_index_en(_TOPICS), _INDEX_JA),
                NAV: (nav, "* xref:index.adoc[索引]\n"),
            })
            r.commit(r.up, {
                INDEX: _index_en(_TOPICS[:7] + [_TOPIC7_EDITED] + _TOPICS[8:]),
                NAV: nav + "* xref:a.adoc[A]\n",
            })
            first = _git(r.ja, "rev-parse", "upstream/main").strip()

            def patches(mod):
                real = mod.git_resolve_commit

                def resolve_then_advance(ref):
                    sha = real(ref)
                    r.commit(r.up, {
                        INDEX: _index_en(_TOPICS + [_NEW_TOPIC]),
                        NAV: nav + "* xref:a.adoc[A]\n* xref:later.adoc[Later]\n",
                        "modules/m/pages/later.adoc": "= Later\n\nLater page.\n",
                    })
                    return sha
                return [mock.patch.object(mod, "git_resolve_commit", resolve_then_advance)]

            out, _, code = _run_cli(r, "sync-check.py", "--dry-run", patches=patches)
            self.assertEqual(code, 0)
            self.assertIn(f"TARGET    upstream/main = {first}", out)
            self.assertNotEqual(_git(r.ja, "rev-parse", "upstream/main").strip(), first)
            self.assertEqual([x[:2] for x in _report(out)], [
                ("NEW", "_root/list_item/1"),
                ("OUTDATED", "topics/list_item/7"),
            ])
            self.assertNotIn("later", out.lower())

    def test_ck04_tree_listing_fails(self):
        """CK-04: git_ls_tree が失敗する"""
        with tempfile.TemporaryDirectory() as tmp:
            r = self._index_repos(tmp)
            before = r.fingerprint()

            def patches(mod):
                def fail(*a, **k):
                    raise mod.GitError("git ls-tree failed: boom")
                return [mock.patch.object(mod, "git_ls_tree_checked", fail)]

            out, err, code = _run_cli(r, "sync-check.py", patches=patches)
            self.assertEqual(code, 1)
            self.assertIn("cannot list files at", err)
            self.assertNotIn("DELETED PAGE", out)
            self.assertEqual(r.fingerprint(), before)

    def test_ck05_new_and_deleted_pages(self):
        """CK-05: upstream でページを追加・削除"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), INDEX: (_index_en(_TOPICS), _INDEX_JA)})
            _git(r.up, "rm", "-q", INDEX)
            r.commit(r.up, {NEW_PAGE: "= Q\n\nNew page.\n"})
            out = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertIn(f"NEW PAGE  {NEW_PAGE}", out)
            self.assertIn(f"DELETED PAGE  {INDEX}", out)

    def test_ck06_layout_only(self):
        """CK-06: 空行だけの変更"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {PAGE: EN.replace("\n\nThird", "\n\n\nThird")})
            out = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertIn(f"{PAGE}: layout only", out)
            self.assertEqual(_report(out), [])

    def test_ck07_moved_and_renamed(self):
        """CK-07: 入れ替えと見出しの変更"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            changed = EN.replace("== Intro", "== Introduction")
            first = "First paragraph about `virtctl`.\n\n"
            changed = changed.replace(first, "") .rstrip("\n") + "\n\n" + first.rstrip("\n") + "\n"
            r.commit(r.up, {PAGE: changed})
            labels = {x[0] for x in _report(r.run_script("sync-check.py", "--dry-run").stdout)}
            self.assertEqual(labels, {"MOVED", "RENAMED"})

    def test_ck08_review_and_hold(self):
        """CK-08: 曖昧な候補 (同じ英語に異なる手訳) と保留 (統合段落の構成員の入れ替え)"""
        amb = "modules/m/pages/amb.adoc"
        hold = "modules/m/pages/hold.adoc"
        amb_old = ("= A\n\nHeader text.\n\nExpected output:\n\n* Run xref:ra.adoc[a]\n\n"
                   "Expected output:\n\n* Run xref:rb.adoc[b]\n")
        amb_new = ("= A\n\nHeader text.\n\nExpected output:\n\n* Run xref:rb.adoc[b] now\n\n"
                   "Expected output:\n\n* Run xref:ra.adoc[a] now\n")
        amb_ja = ("= A\n\nヘッダー。\n\n出力例:\n\n* xref:ra.adoc[a] を実行\n\n"
                  "期待される出力:\n\n* xref:rb.adoc[b] を実行\n")
        hold_old = "= H\n\n== S\n\nUse oc first.\n\nThen continue.\n\nRun virtctl next.\n"
        hold_new = "= H\n\n== S\n\nThen continue.\n\nUse oc first.\n\nRun virtctl next.\n"
        hold_ja = ("= H\n\n== S\n\noc を使います。\n続けます。\nさらに続けます。\n\n"
                   "virtctl を実行します。\n")
        # 照合の中間結果: 統合先と構成員
        sys.path.insert(0, _TOOL_ROOT)
        from _lib.block_parser import generate_block_ids, parse_blocks
        from _lib.composition import build_ja_view
        en_b, ja_b = parse_blocks(hold_old), parse_blocks(hold_ja)
        generate_block_ids(en_b)
        generate_block_ids(ja_b)
        view = build_ja_view(en_b, ja_b)
        self.assertEqual(view.merges[2].members, (2, 3))
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({amb: (amb_old, amb_ja), hold: (hold_old, hold_ja)})
            r.commit(r.up, {amb: amb_new, hold: hold_new})
            out = r.run_script("sync-check.py", "--dry-run").stdout
            report = _report(out)
            reviews = [x for x in report if x[0] == "REVIEW"]
            self.assertEqual(len(reviews), 2)
            holds = [x for x in report if x[0] == "HOLD"]
            self.assertEqual(len(holds), 1)
            self.assertIn("member order changed", holds[0][2])


class TestCheckTargets(unittest.TestCase):
    """CK-12..16: 管理対象の選び方、削除の判定、保存の対象、集計。"""

    def _move_entry(self, r: _Repos, old: str, new: str, upstream: str | None = None) -> None:
        """マニフェストの日本語のパスを ``new`` に変える (``upstream_path`` は
        ``upstream``、省略時は ``old``)。"""
        data = r.manifest()
        entry = data["files"].pop(old)
        entry["upstream_path"] = upstream or old
        data["files"][new] = entry
        snap = os.path.join(r.ja, "tools", "translation", "originals")
        os.makedirs(os.path.dirname(os.path.join(snap, new)), exist_ok=True)
        os.rename(os.path.join(snap, old), os.path.join(snap, new))
        os.makedirs(os.path.dirname(os.path.join(r.ja, new)), exist_ok=True)
        os.rename(os.path.join(r.ja, old), os.path.join(r.ja, new))
        r.write(r.ja, MANIFEST, json.dumps(data, sort_keys=True, indent=2,
                                           ensure_ascii=False) + "\n")
        r.commit(r.ja, {}, "move entry")

    def test_ck12_existence_uses_whole_tree(self):
        """CK-12: pages/ の外、modules/ の外の管理対象と、日本語のパスが upstream と異なる管理対象"""
        att = "modules/m/attachments/a.adoc"
        ja_path = "modules/m/pages/ja-name.adoc"
        guide = "modules/m/pages/guide.adoc"
        guide_up = "modules/m/pages/guide-src.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), att: (EN, JA_FULL), NEW_PAGE: (EN, JA_FULL),
                          guide_up: (EN, JA_FULL)})
            self.assertIn(att, r.manifest()["files"])
            self._move_entry(r, NEW_PAGE, ja_path)
            # upstream_path が modules/ の外 (USAGEGUIDE.adoc)
            _git(r.up, "mv", guide_up, "USAGEGUIDE.adoc")
            r.commit(r.up, {}, "move guide")
            self._move_entry(r, guide_up, guide, upstream="USAGEGUIDE.adoc")
            out = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertNotIn("DELETED PAGE", out)
            self.assertIn(f"{att}: synced", out)
            self.assertIn(f"{ja_path}: synced", out)
            self.assertIn(f"{guide}: synced", out)
            for scope, managed in (([], 4), ([ja_path], 1), ([NEW_PAGE], 1), ([guide], 1)):
                with self.subTest(scope=scope):
                    status = r.run_script("sync-status.py", *scope).stdout
                    self.assertRegex(status, r"upstream で削除:\s+0\n")
                    self.assertRegex(status, rf"管理対象ファイル:\s+{managed} / {managed} upstream")
                    self.assertRegex(status, rf"同期済み:\s+{managed}\n")
                    check = r.run_script("sync-check.py", "--dry-run", *scope).stdout
                    self.assertNotIn("DELETED PAGE", check)
            before = r.manifest()
            r.run_script("sync-check.py")
            self.assertEqual(r.manifest(), before)

    def test_ck13_deleted_page_without_snapshot(self):
        """CK-13: スナップショットのない削除ページと、削除したブロックの数"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), NEW_PAGE: (EN, JA_FULL)})
            # PAGE はスナップショットがない。NEW_PAGE はスナップショットにない ID の new がある
            os.remove(os.path.join(r.ja, "tools", "translation", "originals", PAGE))
            r.commit(r.ja, {}, "drop snapshot")
            r.set_status(NEW_PAGE, {"ghost/prose/0": {
                "status": "new", "en_hash": "0" * 16, "type": "prose", "synced_at": None}})
            _git(r.up, "rm", "-q", PAGE, NEW_PAGE)
            r.commit(r.up, {}, "delete")
            out = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertIn(f"DELETED PAGE  {PAGE}", out)
            self.assertIn(f"DELETED PAGE  {NEW_PAGE}", out)
            self.assertNotIn("snapshot not found", out)
            # NEW_PAGE はスナップショットの 5 ブロック、PAGE はマニフェストの 5 ブロック
            self.assertIn("10 blocks removed", out)

    def test_ck14_duplicate_ids_are_not_saved(self):
        """CK-14: 重複する ID があるファイルは、非 dry-run でも書き換えない"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), NEW_PAGE: (EN, JA_FULL)})
            changed = EN.replace("Third paragraph", "Third, revised paragraph")
            r.commit(r.up, {PAGE: changed, NEW_PAGE: changed})
            before = r.manifest()

            # どちらのファイルも同じ内容なので、PAGE の分析だけで重複を起こす
            def patches_page(mod):
                analysis = sys.modules["_lib.sync_analysis"]
                real_analyze = analysis.analyze_file
                real_dup = analysis.find_duplicate_ids

                def analyze(rel_path, *a, **k):
                    if rel_path != PAGE:
                        return real_analyze(rel_path, *a, **k)
                    with mock.patch.object(analysis, "find_duplicate_ids",
                                           lambda b: [("intro/prose/2", 7, 9)] + real_dup(b)):
                        return real_analyze(rel_path, *a, **k)
                return [mock.patch.object(mod, "analyze_file", analyze)]

            out, err, code = _run_cli(r, "sync-check.py", patches=patches_page)
            self.assertEqual(code, 0, err)
            self.assertIn("duplicate block ID: L7, L9", out)
            after = r.manifest()
            self.assertEqual(after["files"][PAGE], before["files"][PAGE])
            self.assertEqual(after["files"][NEW_PAGE]["blocks"]["intro/prose/2"]["status"],
                             "outdated")

    def test_ck15_only_unmanaged_page_in_scope(self):
        """CK-15: 範囲の中が管理対象外のページだけ"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {NEW_PAGE: "= Q\n\nNew page.\n"})
            out = r.run_script("sync-check.py", "--dry-run", NEW_PAGE).stdout
            self.assertIn(f"NEW PAGE  {NEW_PAGE}", out)
            self.assertIn("0 files checked, 1 new page", out)
            # スナップショットのない管理対象 (スキップ) と未管理のページだけ
            os.remove(os.path.join(r.ja, "tools", "translation", "originals", PAGE))
            out = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertIn(f"{PAGE}: snapshot not found (skipped)", out)
            self.assertIn("0 files checked, 1 new page", out)

    def test_ck16_layout_with_audit_and_trailing_space(self):
        """CK-16: 空行の変化と訳漏れが重なるページ、行末の空白だけが変わったページ"""
        blank = "modules/m/pages/blank.adoc"
        space = "modules/m/pages/space.adoc"
        attr = "modules/m/pages/attr.adoc"
        head = "modules/m/pages/head.adoc"
        code_en = EN + "\n[source,sh]\n----\noc get vm\n----\n"
        code_ja = JA_FULL + "\n[source,sh]\n----\noc get vm\n----\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({blank: (EN, JA_MISSING), space: (EN, JA_FULL),
                          attr: (code_en, code_ja), head: (EN, JA_FULL)})
            r.commit(r.up, {
                blank: EN.replace("\n\nThird", "\n\n\nThird"),
                space: EN.replace("`virtctl`.", "`virtctl`.  "),
                attr: code_en.replace("[source,sh]", "[source,sh] "),
                head: EN.replace("== Intro", "== Intro "),
            })
            out = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertIn(f"{blank}: 1 untranslated", out)
            self.assertIn("  layout only", out)
            self.assertIn(f"{space}: synced", out)
            # 属性行の行末の空白は属性行のまま (2.4.1)
            self.assertIn(f"{attr}: synced", out)
            # 見出しの行末の空白は slug に残る (既存の ID を変えない)。訳すブロックはない
            self.assertIn(f"{head}: 4 blocks kept (IDs shifted)", out)
            status = r.run_script("sync-status.py").stdout
            changed = sorted(_status_section(status, "要反映:"))
            self.assertEqual(len(changed), 2)
            self.assertTrue(changed[0].startswith(blank), changed)
            self.assertTrue(changed[0].endswith("layout only (0 to translate)"), changed)
            self.assertTrue(changed[1].startswith(head), changed)
            self.assertTrue(changed[1].endswith("4 blocks kept (IDs shifted) (0 to translate)"),
                            changed)
            self.assertTrue(any(line.startswith(blank)
                                for line in _status_section(status, "未訳あり:")))
            self.assertRegex(status, r"同期済み:\s+2\n")


class TestReorderAndHold(unittest.TestCase):
    """CK-17、ST-09: moved の付かない並べ替えと、状態だけが理由の HOLD。"""

    def test_ck17_reorder_of_duplicates(self):
        """CK-17: 重複するブロックの並べ替えを layout only と取り違えない"""
        en = ("= T\n\nNote about `oc`.\n\nNote about `oc`.\n\n"
              "* Item for `virtctl`.\n* Item for `virtctl`.\n")
        new = ("= T\n\n* Item for `virtctl`.\n* Item for `virtctl`.\n\n"
               "Note about `oc`.\n\nNote about `oc`.\n")
        ja = ("= T\n\n`oc` についての注記。\n\n`oc` についての注記。\n\n"
              "* `virtctl` の項目。\n* `virtctl` の項目。\n")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja)})
            r.commit(r.up, {PAGE: new})
            out = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertIn(f"{PAGE}: blocks reordered", out)
            self.assertNotIn("layout only", out)
            self.assertEqual(_report(out), [])
            status = r.run_script("sync-status.py").stdout
            changed = _status_section(status, "要反映:")
            self.assertEqual(len(changed), 1)
            self.assertTrue(changed[0].endswith("blocks reordered (0 to translate)"), changed)

    def test_st09_hold_from_state_only(self):
        """ST-09: 英語が同じで、統合段落の構成員が未訳なだけの HOLD は「未訳あり」"""
        en = "= T\n\nUse `oc` first.\n\nThen continue.\n"
        ja = "= T\n\n`oc` を使います。\n続けます。\nさらに続けます。\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja)})
            r.set_status(PAGE, {"_root/prose/1": {"status": "new"}})
            check = r.run_script("sync-check.py", "--dry-run").stdout
            holds = [x for x in _report(check) if x[0] == "HOLD"]
            self.assertEqual(len(holds), 1)
            self.assertIn("a member is not synced", holds[0][2])
            status = r.run_script("sync-status.py").stdout
            self.assertEqual(_status_section(status, "要反映:"), [])
            body = _status_section(status, "未訳あり:")
            self.assertEqual(len(body), 1)
            self.assertTrue(body[0].endswith("1 hold"), body)


class TestCheckLegacyManifest(unittest.TestCase):
    """CK-09..11: version 1 のマニフェスト。"""

    def test_ck09_dry_run_and_status_do_not_write(self):
        """CK-09: version 1 のマニフェストで --dry-run と sync-status.py"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_MISSING)})
            r.commit(r.up, {PAGE: EN.replace("Third paragraph", "Third, revised paragraph")})
            before = r.fingerprint()
            out = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertIn("OUTDATED", out)
            status = r.run_script("sync-status.py").stdout
            self.assertIn("要反映", status)
            self.assertEqual(r.fingerprint(), before)

    def test_ck10_states_written_by_old_check(self):
        """CK-10: 旧実装の check が書いた状態を --dry-run で読む"""
        en = ("= T\n\n== Intro\n\nFirst about `virtctl`.\n\nSecond about `StorageClass`.\n\n"
              "See https://example.com/docs for `KubeVirt`.\n\nFourth about `VolumeSnapshot`.\n")
        ja = ("= T\n\n== はじめに\n\n`virtctl` について。\n\n"
              "`KubeVirt` のドキュメントを参照。\n\n`VolumeSnapshot` について。\n")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja)})
            r.set_status(PAGE, {
                "intro/prose/0": {"status": "outdated"},
                "intro/prose/1": {"status": "new"},     # 訳がない
                "intro/prose/2": {"status": "new"},     # URL が欠けた訳
                "intro/prose/3": {"status": "new"},     # どちらでもない
                "intro/section_header/0": {"status": "removed"},
                "ghost/prose/0": {"status": "new", "en_hash": "0" * 16,
                                  "type": "prose", "synced_at": None},
            })
            before = r.fingerprint()
            out = r.run_script("sync-check.py", "--dry-run").stdout
            self.assertEqual(sorted(_report(out)), sorted([
                ("UNTRANSLATED", "intro/prose/1", "missing"),
                ("STALE", "intro/prose/2", "ja: L7"),
                ("UNTRANSLATED", "intro/prose/3", "legacy new"),
            ]))
            self.assertNotIn("ghost", out)
            self.assertEqual(r.fingerprint(), before)

    def test_ck11_non_dry_run_writes_like_old_check(self):
        """CK-11: CK-01 と同じ初期状態で、非 dry-run の check"""
        with tempfile.TemporaryDirectory() as tmp:
            base = _Repos(os.path.join(tmp, "a"))
            base.init_pages({INDEX: (_index_en(_TOPICS), _INDEX_JA)})
            new = _TOPICS[:7] + [_TOPIC7_EDITED, _NEW_TOPIC] + _TOPICS[8:]
            base.commit(base.up, {INDEX: _index_en(new)})
            r = base.clone(os.path.join(tmp, "b"))
            dry = base.run_script("sync-check.py", "--dry-run").stdout
            before = r.manifest()
            real = r.run_script("sync-check.py").stdout
            # 報告は dry-run と同じ (ID がずれただけの件数と集計の行を含む)
            self.assertEqual(real, dry)
            self.assertIn("  7 blocks kept (IDs shifted)", real)
            after = r.manifest()
            # PR 1 の前の実装 (08aac8e の sync-check.py) が同じ入力で書いた
            # マニフェスト。ID で比べるため、末尾の Topic 14 が新しい ID /15 に
            # なる。ハッシュはその実装の出力を固定した値
            expected = json.loads(json.dumps(before))
            blocks = expected["files"][INDEX]["blocks"]
            for k in range(7, 15):
                blocks[f"topics/list_item/{k}"]["status"] = "outdated"
            blocks["topics/list_item/15"] = {
                "type": "list_item",
                "en_hash": "ac0ec38347e61f98",
                "status": "new",
                "synced_at": None,
            }
            self.assertEqual(after, expected)

    def test_ck11_ids_follow_new_rule(self):
        """CK-11: 非 dry-run の書き込みの ID は 3.4 の規則で数える (同名の見出し)

        旧実装は同名の 2 つ目のセクションにも ``setup/prose/0`` を付けたため、
        既存の ``setup/prose/0`` を誤って ``outdated`` にした。PR 1 では
        ``setup~2/...`` を ``new`` で加え、既存のブロックは変えない。
        """
        en = "= T\n\n== Setup\n\nA about `oc`.\n"
        ja = "= T\n\n== 設定\n\n`oc` について A。\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja)})
            r.commit(r.up, {PAGE: en + "\n== Setup\n\nB about `virtctl`.\n"})
            before = r.manifest()
            r.run_script("sync-check.py")
            after = r.manifest()
            expected = json.loads(json.dumps(before))
            blocks = expected["files"][PAGE]["blocks"]
            blocks["setup~2/section_header/0"] = {
                "type": "section_header", "en_hash": "e9af3ec0d822cb83",
                "status": "new", "synced_at": None,
            }
            blocks["setup~2/prose/0"] = {
                "type": "prose", "en_hash": "129374053e3f6835",
                "status": "new", "synced_at": None,
            }
            self.assertEqual(after, expected)


def _status_section(out: str, title: str) -> list[str]:
    """status の出力の、``title`` で始まる行の下の明細の行。"""
    lines = out.splitlines()
    i = next(k for k, line in enumerate(lines) if line.startswith(title))
    body = []
    for line in lines[i + 1:]:
        if not line.startswith("  "):
            break
        body.append(line.strip())
    return body


class TestStatus(unittest.TestCase):
    """ST-01..08: sync-status.py。"""

    def _section(self, out: str, title: str) -> list[str]:
        return _status_section(out, title)

    def test_st01_reorder_layout_delete_need_no_translation(self):
        """ST-01: 並べ替えだけ / 空行だけ / 削除だけのページ"""
        pages = {f"modules/m/pages/{n}.adoc": (EN, JA_FULL) for n in ("swap", "blank", "del")}
        first = "First paragraph about `virtctl`.\n\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages(pages)
            r.commit(r.up, {
                "modules/m/pages/swap.adoc": EN.replace(first, "").rstrip("\n")
                + "\n\n" + first.rstrip("\n") + "\n",
                "modules/m/pages/blank.adoc": EN.replace("\n\nThird", "\n\n\nThird"),
                "modules/m/pages/del.adoc": EN.replace(first, ""),
            })
            out = r.run_script("sync-status.py").stdout
            body = self._section(out, "要反映:")
            self.assertEqual(len(body), 3)
            for line in body:
                self.assertTrue(line.endswith("(0 to translate)"), line)

    def test_st02_edit_and_untranslated(self):
        """ST-02: upstream での編集と、訳漏れのブロック (version 1 の new)"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_MISSING)})
            r.commit(r.up, {PAGE: EN.replace("Third paragraph", "Third, revised paragraph")})
            out = r.run_script("sync-status.py").stdout
            self.assertTrue(any(PAGE in line and "1 outdated" in line
                                for line in self._section(out, "要反映:")))
            self.assertTrue(any(PAGE in line and "1 untranslated (missing)" in line
                                for line in self._section(out, "未訳あり:")))

    def test_st03_deleted_page(self):
        """ST-03: upstream で削除されたページ"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), NEW_PAGE: (EN, JA_FULL)})
            _git(r.up, "rm", "-q", NEW_PAGE)
            r.commit(r.up, {}, "delete")
            out = r.run_script("sync-status.py").stdout
            self.assertEqual(self._section(out, "upstream で削除:"), [NEW_PAGE])

    def test_st04_nav_xref_without_label(self):
        """ST-04: nav.adoc に表示テキストのない xref を追加"""
        nav_en = "* xref:index.adoc[]\n** xref:p.adoc[]\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({NAV: (nav_en, nav_en), PAGE: (EN, JA_FULL)})
            r.commit(r.up, {NAV: nav_en + "** xref:q.adoc[]\n"})
            out = r.run_script("sync-status.py").stdout
            body = self._section(out, "要反映:")
            self.assertEqual(len(body), 1)
            self.assertIn(NAV, body[0])
            self.assertTrue(body[0].endswith("1 new (0 to translate: xref without label)"))

    def test_st05_status_does_not_write(self):
        """ST-05: 実行の前後でマニフェストと originals/ が変わらない"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_MISSING)})
            r.commit(r.up, {PAGE: EN.replace("Third paragraph", "Third, revised paragraph")})
            before = r.fingerprint()
            out = r.run_script("sync-status.py").stdout
            self.assertTrue(any(PAGE in line for line in self._section(out, "要反映:")))
            self.assertTrue(any(PAGE in line for line in self._section(out, "未訳あり:")))
            self.assertEqual(r.fingerprint(), before)

    def test_st06_stale_only(self):
        """ST-06: 属性参照が欠けた訳だけがあるページ"""
        en = "= T\n\n== Intro\n\nInstall {product} with `virtctl`.\n"
        ja = "= T\n\n== はじめに\n\n`virtctl` で製品をインストールします。\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (en, ja)})
            out = r.run_script("sync-status.py").stdout
            self.assertEqual(self._section(out, "要反映:"), [])
            body = self._section(out, "未訳あり:")
            self.assertEqual(len(body), 1)
            self.assertTrue(body[0].endswith("1 stale"))

    def test_st07_header_and_counts(self):
        """ST-07: 集計と見出し"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL), INDEX: (_index_en(_TOPICS), _INDEX_JA)})
            r.commit(r.up, {NEW_PAGE: "= Q\n\nNew page.\n"})
            sha = _git(r.ja, "rev-parse", "upstream/main").strip()
            out = r.run_script("sync-status.py").stdout
            self.assertIn(f"=== Translation Status (upstream/main = {sha[:12]}) ===", out)
            self.assertRegex(out, r"同期済み:\s+2\n")
            self.assertRegex(out, r"管理対象ファイル:\s+2 / 3 upstream files")
            self.assertEqual(self._section(out, "未翻訳 upstream ファイル:"), [NEW_PAGE])

    def test_st08_tree_listing_fails(self):
        """ST-08: git_ls_tree が失敗する"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})

            def patches(mod):
                def fail(*a, **k):
                    raise mod.GitError("git ls-tree failed: boom")
                return [mock.patch.object(mod, "git_ls_tree_checked", fail)]

            _, err, code = _run_cli(r, "sync-status.py", patches=patches)
            self.assertEqual(code, 1)
            self.assertIn("cannot list files at", err)


class TestCheckStatusBehaviourChanges(unittest.TestCase):
    """BC-01、04、05、07。"""

    def test_bc01_scope_on_path_components(self):
        """BC-01: modules/foo の指定は modules/foobar に一致しない"""
        foo = "modules/foo/pages/a.adoc"
        foobar = "modules/foobar/pages/b.adoc"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({foo: (EN, JA_FULL), foobar: (EN, JA_FULL)})
            changed = EN.replace("Third paragraph", "Third, revised paragraph")
            r.commit(r.up, {foo: changed, foobar: changed})
            results = []
            for arg in ("modules/foo", "./modules/foo/", os.path.join(r.ja, "modules", "foo")):
                check = r.run_script("sync-check.py", "--dry-run", arg).stdout
                status = r.run_script("sync-status.py", arg).stdout
                self.assertIn(foo, check)
                self.assertNotIn("foobar", check)
                self.assertNotIn("foobar", status)
                changed_lines = _status_section(status, "要反映:")
                self.assertEqual(len(changed_lines), 1)
                self.assertTrue(changed_lines[0].startswith(foo), changed_lines)
                results.append((check, status))
            self.assertEqual(len(set(results)), 1)

    def test_bc04_assets_are_not_pages(self):
        """BC-04: attachments/ と images/ の .adoc はページとして扱わない"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            r.commit(r.up, {
                "modules/m/attachments/x.adoc": "= X\n",
                "modules/m/images/pages/y.adoc": "= Y\n",
            })
            check = r.run_script("sync-check.py", "--dry-run").stdout
            status = r.run_script("sync-status.py").stdout
            for out in (check, status):
                self.assertNotIn("x.adoc", out)
                self.assertNotIn("y.adoc", out)
            self.assertNotIn("NEW PAGE", check)

    def test_bc05_fetch_failure(self):
        """BC-05: check の --fetch で fetch を失敗させる"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            _git(r.ja, "remote", "set-url", "upstream", os.path.join(tmp, "no-such-repo"))
            before = r.fingerprint()
            res = r.run_script("sync-check.py", "--fetch", check=False)
            self.assertEqual(res.returncode, 1)
            self.assertIn("Fetching upstream...", res.stdout)
            self.assertIn("git fetch upstream failed", res.stderr)
            self.assertIn("no-such-repo", res.stderr)
            self.assertNotIn("Traceback", res.stderr)
            self.assertEqual(r.fingerprint(), before)

    def test_bc07_broken_manifest(self):
        """BC-07: 読めないマニフェストで check と status を実行"""
        cases = {
            "not json": ("{", "not valid JSON"),
            "no files": (json.dumps({"version": 1}), "missing 'files'"),
            "files is a list": (json.dumps({"version": 1, "files": []}),
                                "'files' is not an object"),
            "block without en_hash": (json.dumps({"version": 1, "files": {
                PAGE: {"blocks": {"intro/prose/0": {"status": "synced"}}}}}),
                "has no en_hash"),
            "not utf-8": (b'{"version": 1, "files": {"\xff": {}}}', "not valid UTF-8"),
            "entry without blocks": (json.dumps({"version": 1, "files": {PAGE: {}}}),
                                     "has no blocks"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_pages({PAGE: (EN, JA_FULL)})
            for name, (content, reason) in cases.items():
                if isinstance(content, bytes):
                    with open(os.path.join(r.ja, MANIFEST), "wb") as fh:
                        fh.write(content)
                else:
                    r.write(r.ja, MANIFEST, content)
                for script in ("sync-check.py", "sync-status.py"):
                    with self.subTest(case=name, script=script):
                        res = r.run_script(script, check=False)
                        self.assertEqual(res.returncode, 1)
                        self.assertIn("manifest.json", res.stderr)
                        self.assertIn(reason, res.stderr)
                        self.assertNotIn("Traceback", res.stderr)


if __name__ == "__main__":
    unittest.main()
