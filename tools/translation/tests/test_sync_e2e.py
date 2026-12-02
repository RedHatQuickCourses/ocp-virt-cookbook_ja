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

    def run_script(self, name: str, *args: str) -> subprocess.CompletedProcess:
        r = subprocess.run(
            [sys.executable, os.path.join(_TOOL_ROOT, name), *args],
            cwd=self.ja, capture_output=True, text=True,
        )
        if r.returncode != 0:
            raise AssertionError(f"{name} failed:\n{r.stdout}\n{r.stderr}")
        return r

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


if __name__ == "__main__":
    unittest.main()
