#!/usr/bin/env python3
"""翻訳同期ツールの不具合修正のテスト。

各テストは、修正前のコードで実際に起きていた問題を再現する入力を使う。
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOL_ROOT not in sys.path:
    sys.path.insert(0, _TOOL_ROOT)

from _lib.anchor_matching import (  # noqa: E402
    _RE_LATIN_TOKEN,
    ja_only_anchor_blocks,
    split_absorbed_blocks,
)
from _lib.block_parser import generate_block_ids, parse_blocks  # noqa: E402
from _lib.coverage import stale_refs  # noqa: E402
from _lib.sync_analysis import analyze_file, write_audit  # noqa: E402
from _lib.git_utils import git_ls_tree  # noqa: E402

from .test_sync_e2e import (  # noqa: E402
    EN,
    MANIFEST,
    PAGE,
    PROGRESS,
    _FakeAI,
    _FakeHTTP,
    _git,
    _Repos,
    _run_main,
)

ORIGINALS = "tools/translation/originals"


def _load_sync_translate():
    spec = importlib.util.spec_from_file_location(
        "sync_translate_fixes", os.path.join(_TOOL_ROOT, "sync-translate.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


st = _load_sync_translate()


def _blocks(text: str):
    blocks = parse_blocks(text)
    generate_block_ids(blocks)
    return blocks


@contextlib.contextmanager
def _chdir(path: str):
    cwd = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(cwd)


def _init_repo(path: str) -> None:
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "test")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "config", "core.hooksPath", "/dev/null")


def _write(root: str, rel: str, content: str | bytes) -> None:
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(content, bytes) else "w"
    with open(path, mode, **({} if isinstance(content, bytes) else {"encoding": "utf-8"})) as fh:
        fh.write(content)


# ---------------------------------------------------------------------------
# Git: 日本語や空白を含むパス
# ---------------------------------------------------------------------------


class TestNonAsciiPaths(unittest.TestCase):
    def _repo(self, tmp: str) -> None:
        _init_repo(tmp)
        _write(tmp, "modules/demo/images/構成.png", b"\x89PNG")
        _write(tmp, "modules/demo/images/with space.png", b"\x89PNG")
        _git(tmp, "add", "-A")
        _git(tmp, "commit", "-q", "-m", "c")

    def test_ls_tree_returns_real_paths(self):
        with tempfile.TemporaryDirectory() as tmp, _chdir(tmp):
            self._repo(tmp)
            paths = git_ls_tree("HEAD", "modules/")
        self.assertIn("modules/demo/images/構成.png", paths)
        self.assertIn("modules/demo/images/with space.png", paths)

    def test_asset_sync_keeps_identical_non_ascii_image(self):
        with tempfile.TemporaryDirectory() as tmp, _chdir(tmp):
            self._repo(tmp)
            sha = _git(tmp, "rev-parse", "HEAD").strip()
            run = st._Run(dry_run=False, progress={"files": {}, "cache": {}},
                          manifest={"version": 2, "files": {}}, sha=sha,
                          tree=set(git_ls_tree("HEAD", "modules/")),
                          scopes=["modules"], full_run=True)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                st._sync_module_assets(run, "modules/demo")
            self.assertTrue(os.path.exists("modules/demo/images/構成.png"))
        self.assertEqual(run.stats["images"], 0)
        self.assertEqual(run.errors, set())
        self.assertNotIn("deleted", out.getvalue())


class TestFindDuplicates(unittest.TestCase):
    LINE = "これは重複して挿入された十分に長い日本語の文です。"

    def _run(self, cwd: str) -> str:
        r = subprocess.run(
            [sys.executable, os.path.join(_TOOL_ROOT, "find-duplicates.py")],
            cwd=cwd, capture_output=True, text=True,
        )
        return r.stdout

    def test_untracked_new_page_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            _write(tmp, "modules/demo/pages/old.adoc", "= Old\n")
            _git(tmp, "add", "-A")
            _git(tmp, "commit", "-q", "-m", "c")
            _write(tmp, "modules/demo/pages/new.adoc",
                   f"= New\n\n{self.LINE}\n\n{self.LINE}\n")
            out = self._run(tmp)
        self.assertIn("modules/demo/pages/new.adoc:3,5:", out)

    def test_path_with_space_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            _write(tmp, "modules/demo/pages/with space.adoc", "= Page\n")
            _git(tmp, "add", "-A")
            _git(tmp, "commit", "-q", "-m", "c")
            _write(tmp, "modules/demo/pages/with space.adoc",
                   f"= Page\n\n{self.LINE}\n\n{self.LINE}\n")
            out = self._run(tmp)
        self.assertIn("modules/demo/pages/with space.adoc:3,5:", out)


# ---------------------------------------------------------------------------
# --resume: 再開先ブランチの manifest を使う
# ---------------------------------------------------------------------------


class TestResumeLoadsBranchManifest(unittest.TestCase):
    """TR-08: main から --resume すると、記録したブランチに切り替え、そのブランチの
    マニフェストと、記録したモデル・thinking level を使う。"""

    def test_resume_from_main_keeps_translation_branch_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.init_synced(JA)
            sha = _git(r.ja, "rev-parse", "upstream/main").strip()
            # 翻訳ブランチにだけある manifest の記録
            _git(r.ja, "switch", "-q", "-c", "translate/test")
            data = r.manifest()
            data["resume_marker"] = "translate-branch"
            r.commit(r.ja, {MANIFEST: json.dumps(data)}, "progress")
            _git(r.ja, "switch", "-q", "main")
            # upstream の変更 (再開で訳す)
            r.commit(r.up, {PAGE: EN.replace("Third paragraph", "Updated third paragraph")})
            new_sha = _git(r.ja, "rev-parse", "upstream/main").strip()
            r.write(r.ja, PROGRESS, json.dumps({
                "branch": "translate/test", "model": "recorded-model",
                "thinking_level": "high", "target_sha": new_sha,
                "paths": ["modules"], "full_run": True, "files": {}, "cache": {},
                "started_at": "2026-01-01T00:00:00Z",
            }))
            http = _FakeHTTP()
            urls: list[str] = []
            orig = http.urlopen

            def record(req, timeout=None):
                urls.append(req.full_url)
                return orig(req, timeout)

            http.urlopen = record
            out = _run_main(r, "--resume", http=http)

            self.assertNotEqual(sha, new_sha)
            self.assertIn("RESUME      Resuming on branch 'translate/test'", out)
            self.assertIn(f"TARGET      {new_sha} (recorded)", out)
            self.assertEqual(
                _git(r.ja, "branch", "--show-current").strip(), "translate/test"
            )
            self.assertEqual(r.manifest().get("resume_marker"), "translate-branch")
            self.assertTrue(urls)
            for u in urls:
                self.assertIn("/models/recorded-model:generateContent", u)
            for p in http.payloads:
                self.assertEqual(p["generationConfig"]["thinkingConfig"],
                                 {"thinkingLevel": "high"})
            self.assertFalse(os.path.exists(os.path.join(r.ja, PROGRESS)))


# ---------------------------------------------------------------------------
# 照合: 英数字の語
# ---------------------------------------------------------------------------


class TestLatinTokens(unittest.TestCase):
    def test_trailing_period_and_hyphen_are_not_part_of_token(self):
        self.assertEqual(
            _RE_LATIN_TOKEN.findall("Check results. Use api-v1- on 4.20."),
            ["Check", "results", "Use", "api-v1", "on", "4.20"],
        )


# ---------------------------------------------------------------------------
# 古い訳 (英語の属性参照・URL が訳にない)
# ---------------------------------------------------------------------------


class TestStaleRefs(unittest.TestCase):
    def test_attribute_and_url_missing_in_ja(self):
        en = ["* link:https://docs.example.com/{ocp-docs-version}/x[Docs]",
              "* OpenShift {ocp-min-version}+"]
        ja = ["* link:https://docs.example.com/4.20/x[ドキュメント]",
              "* OpenShift 4.18 以上"]
        self.assertEqual(
            stale_refs(en, ja),
            {"{ocp-docs-version}", "{ocp-min-version}",
             "https://docs.example.com/{ocp-docs-version}/x"},
        )

    def test_builtin_attributes_are_ignored(self):
        self.assertEqual(stale_refs(["a{nbsp}b{empty}"], ["ab"]), set())

    def test_audit_marks_only_synced_stale_blocks_stale(self):
        en = ("= T\n\n== Intro\n\n"
              "Requires `virtctl` on OpenShift {ocp-min-version}.\n\n"
              "Uses `StorageClass` objects.\n")
        ja = ("= T\n\n== はじめに\n\n"
              "OpenShift 4.18 の `virtctl` が必要です。\n\n"
              "`StorageClass` を使います。\n")
        entry = {"blocks": {
            "intro/prose/0": {"status": "synced", "en_hash": "x",
                              "synced_at": "t", "type": "prose"},
            "intro/prose/1": {"status": "synced", "en_hash": "y",
                              "synced_at": "t", "type": "prose"},
        }}
        fa = analyze_file("p.adoc", entry, en, en, ja)
        self.assertEqual([fa.old_blocks[i].block_id for i in fa.audit_stale],
                         ["intro/prose/0"])
        self.assertEqual(write_audit(entry, fa), 1)
        self.assertEqual(entry["blocks"]["intro/prose/0"]["status"], "stale")
        self.assertEqual(entry["blocks"]["intro/prose/0"]["synced_at"], "t")
        self.assertEqual(entry["blocks"]["intro/prose/1"]["status"], "synced")


# ---------------------------------------------------------------------------
# 統合された JA ブロックの分割
# ---------------------------------------------------------------------------


class TestSplitAbsorbedBlocks(unittest.TestCase):
    def test_dash_list_merged_into_label_is_split(self):
        en = _blocks(
            "== Causes\n\n**Common Causes** for `DataVolume`:\n\n"
            "- Source `DataSource` not available\n"
            "- `StorageClass` issues\n\nCheck the `CDI` logs.\n"
        )
        ja = _blocks(
            "== 原因\n\n`DataVolume` の**一般的な原因**:\n"
            "- ソース `DataSource` が利用不可\n"
            "- `StorageClass` の問題\n\n`CDI` のログを確認します。\n"
        )
        result = split_absorbed_blocks(en, ja)
        self.assertEqual(result[1], ["`DataVolume` の**一般的な原因**:"])
        self.assertEqual(
            result[2],
            ["- ソース `DataSource` が利用不可", "- `StorageClass` の問題"],
        )

    def test_line_count_mismatch_is_not_split(self):
        en = _blocks(
            "== C\n\n**Causes** for `DataVolume`:\n\n"
            "- `DataSource` missing\n- `StorageClass` issues\n"
        )
        ja = _blocks(
            "== C\n\n`DataVolume` の原因: `DataSource` がない、"
            "`StorageClass` の問題\n"
        )
        self.assertEqual(split_absorbed_blocks(en, ja), {})


# ---------------------------------------------------------------------------
# コードブロック: コードは EN、タイトルとコメントだけ JA
# ---------------------------------------------------------------------------


class TestMergeCodeBlock(unittest.TestCase):
    EN = [
        "[source,yaml]", ".Example VM", "----",
        "metadata:", "  name: vm  # VM name", "  # Labels below", "  labels: {}",
        "----",
    ]

    def test_restores_code_and_keeps_translations(self):
        ja = [
            "[source,yaml]", ".VM の例", "----", "```yaml",
            "metadata:", " name: vm  # VM 名", "# 以下はラベル", " labels: {}",
            "```", "----",
        ]
        self.assertEqual(
            st._merge_code_block(self.EN, ja, True),
            ["[source,yaml]", ".VM の例", "----",
             "metadata:", "  name: vm  # VM 名", "  # 以下はラベル",
             "  labels: {}", "----"],
        )

    def test_title_not_kept_when_en_title_changed(self):
        ja = ["[source,yaml]", ".古いタイトル", "----", "metadata:",
              "  name: vm  # VM 名", "  # 以下はラベル", "  labels: {}", "----"]
        merged = st._merge_code_block(self.EN, ja, True, keep_title=False)
        self.assertEqual(merged[1], ".Example VM")
        self.assertEqual(merged[4], "  name: vm  # VM 名")

    def test_output_block_hash_lines_are_not_comments(self):
        en = ["[source,text]", "----", "# Virtual Machines", "| vm-1 | Running |",
              "----"]
        ja = ["[source,text]", "----", "# 仮想マシン", "| vm-1 | Running |", "----"]
        self.assertFalse(st._comments_translatable(en))
        self.assertEqual(st._merge_code_block(en, ja, False), en)

    def test_hash_inside_quotes_is_not_a_comment(self):
        # 引用符の中の # はコマンドの引数。訳した JA を取り込まない
        en = ["[source,bash]", "----", 'echo "Ticket #old"', "----"]
        self.assertEqual(st._split_inline_comment(en[2]), (en[2], ""))
        self.assertFalse(st._comments_translatable(en))
        ja = ["[source,bash]", "----", 'echo "Ticket #訳"', "----"]
        self.assertEqual(st._merge_code_block(en, ja, st._comments_translatable(en)), en)

    def test_inline_comment_boundaries(self):
        for line, expected in (
            ("oc get vm  # list VMs", ("oc get vm ", " # list VMs")),
            ('echo "a # b"  # print', ('echo "a # b" ', " # print")),
            ("oc get vm\t# list VMs", ("oc get vm", "\t# list VMs")),
            # 引用符を閉じない行 (YAML の Don't など) は、最初の " #" で分ける
            ("msg: Don't panic  # note", ("msg: Don't panic ", " # note")),
            ("  # whole-line comment", ("  # whole-line comment", "")),
        ):
            self.assertEqual(st._split_inline_comment(line), expected, line)

    def test_cloud_config_header_is_not_a_comment(self):
        en = ["[source,yaml]", "----", "#cloud-config", "user: fedora", "----"]
        self.assertFalse(st._comments_translatable(en))

    def test_unrelated_ja_block_is_rejected(self):
        ja = ["[source,yaml]", "----", "kind: Service", "spec:", "  ports: []",
              "----"]
        self.assertIsNone(st._merge_code_block(self.EN, ja, True))

    def test_set_code_title(self):
        self.assertEqual(
            st._set_code_title(["[source,text]", ".Expected output", "----",
                                "x", "----"], "想定される出力\n"),
            ["[source,text]", ".想定される出力", "----", "x", "----"],
        )

    def test_title_needs_translation(self):
        self.assertTrue(st._title_needs_translation(".Expected output"))
        self.assertFalse(st._title_needs_translation(".vm.yaml"))


# ---------------------------------------------------------------------------
# 空行: EN の入れ方を再現する
# ---------------------------------------------------------------------------


class TestEmbeddedCode(unittest.TestCase):
    """リスト項目の中のコードブロックを EN に戻す。"""

    EN = [
        ". Check the `DataVolume` status:",
        "+",
        "[source,text]",
        ".Example output",
        "----",
        "┌──────┬───────┐",
        "│ Name │ Value │",
        "└──────┴───────┘",
        "----",
        "+",
        "[source,bash]",
        "----",
        "# Show the status",
        "oc get dv -n vms",
        "----",
    ]

    def test_ranges_include_attribute_and_title_lines(self):
        self.assertEqual(st._embedded_code_ranges(self.EN), [(2, 9), (10, 15)])
        self.assertEqual(st._embedded_code_ranges(["* text", "more text"]), [])

    def test_restores_code_and_keeps_translations(self):
        ja = [
            ". `DataVolume` の状態を確認します:",
            "+",
            "[source,text]",
            ".出力例",
            "----",
            "┌──┬──┐",
            "│ 名前 │ 値 │",
            "└──┴──┘",
            "----",
            "+",
            "[source,bash]",
            "----",
            "# 状態を表示します",
            "oc get dv   -n vms",
            "----",
        ]
        self.assertEqual(
            st._restore_embedded_code(self.EN, ja),
            [". `DataVolume` の状態を確認します:", "+",
             "[source,text]", ".出力例", "----", *self.EN[5:8], "----",
             "+", "[source,bash]", "----", "# 状態を表示します",
             "oc get dv -n vms", "----"],
        )

    def test_block_count_mismatch_returns_none(self):
        ja = [". `DataVolume` の状態を確認します:", "+", "```", "x", "```"]
        self.assertIsNone(st._restore_embedded_code(self.EN, ja))

    def test_block_without_code_is_unchanged(self):
        self.assertEqual(
            st._restore_embedded_code(["* text"], ["* 訳文"]), ["* 訳文"]
        )

    def test_code_only_in_ja_returns_none(self):
        # EN で消えたコード、または AI が足したコードは、対応しないものとして
        # 警告させる (EN にコードがないからといって JA をそのまま通さない)
        ja = ["* 訳文", "+", "[source,bash]", "----", "oc get vm", "----"]
        self.assertIsNone(st._restore_embedded_code(["* text"], ja))

    def test_inline_comment_only_block_keeps_translation(self):
        en = [". Update networkData:", "+", "[source,yaml]", "----",
              "ethernets:", "  enp1s0:  # Not eth0", "    dhcp4: true", "----"]
        ja = [". networkData を更新します:", "+", "[source,yaml]", "----",
              "ethernets:", "  enp1s0:  # eth0 ではなく", "  dhcp4: true", "----"]
        self.assertEqual(
            st._restore_embedded_code(en, ja),
            [". networkData を更新します:", "+", "[source,yaml]", "----",
             "ethernets:", "  enp1s0:  # eth0 ではなく", "    dhcp4: true",
             "----"],
        )

    def test_comments_translatable_counts_inline_comments(self):
        inline = ["[source,yaml]", "----", "a: 1  # Note", "----"]
        callout = ["[source,yaml]", "----", "a: 1 # <1>", "----"]
        output = ["[source,text]", "----", "a: 1  # Note", "----"]
        self.assertTrue(st._comments_translatable(inline))
        self.assertFalse(st._comments_translatable(callout))
        self.assertFalse(st._comments_translatable(output))

    def test_finalize_translation_restores_code(self):
        block = _blocks("\n".join(self.EN) + "\n")[0]
        translated = "\n".join([
            "`DataVolume` の状態を確認します:", "+", "[source,text]", ".出力例",
            "----", "│ Name │ Value │", "----", "+", "[source,bash]", "----",
            "# 状態を表示します", "oc get dv -n vms", "----",
        ])
        result = st._finalize_translation(block, translated, ". ")
        self.assertEqual(result[0], ". `DataVolume` の状態を確認します:")
        self.assertEqual(result[5:8], self.EN[5:8])
        self.assertIn("# 状態を表示します", result)

    def test_finalize_translation_collects_warning(self):
        block = _blocks("\n".join(self.EN) + "\n")[0]
        warnings: list[str] = []
        result = st._finalize_translation(
            block, "`DataVolume` の状態を確認します。", ". ", warnings=warnings
        )
        self.assertEqual(result, [". `DataVolume` の状態を確認します。"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("code inside the block did not match EN", warnings[0])


# ---------------------------------------------------------------------------
# setext 形式の見出し: 短い行の直後の ---- (SYNC-SPEC 9.36)
# ---------------------------------------------------------------------------

class TestSetextGuard(unittest.TestCase):
    def test_setext_title_rule(self):
        """Asciidoctor の setext_section_title? と同じ条件で判定する。"""
        cases = [
            ("出力例:", "----", True),           # 4 文字と 4 文字
            ("出力:", "----", True),             # 差が 1
            ("例:", "----", False),              # 差が 2
            ("次のように表示されます:", "----", False),
            ("Example output:", "----", False),
            ("出力例:", "-----", True),
            ("出力例:", "....", False),          # . は見出しの下線にならない
            ("出力例:", "~~~~", True),
            ("出力例:", "--=-", False),          # 1 文字の繰り返しではない
            (".出力", "----", False),            # . で始まる行 (タイトル行)
            ("-->", "---", False),               # 英数字がない
            ("出力例:  ", "----", True),         # 行末の空白は数えない
            # Asciidoctor.js は UTF-16 の単位で数える (絵文字は 2)
            ("a😀😀😀", "----", False),
        ]
        for line1, line2, expected in cases:
            with self.subTest(line1=line1, line2=line2):
                self.assertIs(st._is_setext_title(line1, line2), expected)

    def test_only_the_first_line_of_a_paragraph_becomes_a_title(self):
        code = "----\nx\n----"
        cases = {
            "本文。\n\n出力:\n" + code: [3],            # 空行の後
            "== 節\n出力:\n" + code: [2],                # 見出しの直後
            "[[a]]\n出力:\n" + code: [2],                # アンカーの後
            "----\ny\n----\n出力:\n" + code: [4],       # 閉じたブロックの後
            "// コメント\n出力:\n" + code: [2],
            "前の行です。\n出力:\n" + code: [],          # 段落の 2 行目
            "NOTE: 注意。\n出力:\n" + code: [],
            "出力:\n[source,text]\n" + code: [],         # 属性行がある
            "出力:\n.タイトル\n" + code: [],
            "本文。\n\n[source,text]\n----\nabc\n----": [],  # 閉じるデリミタは見ない
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(st._setext_title_delims(text.split("\n")), expected)

    def test_guard_inserts_source_text(self):
        text = "= T\n\n出力:\n----\nNAME\n----\n\n事象:\n----\nx\n----\n"
        guarded, added, _ = st._guard_setext_titles(text)
        self.assertEqual(guarded, (
            "= T\n\n出力:\n[source,text]\n----\nNAME\n----\n\n"
            "事象:\n[source,text]\n----\nx\n----\n"
        ))
        self.assertEqual(added, [4, 10])
        self.assertEqual(st._guard_setext_titles(guarded), (guarded, [], []))

    def test_keeps_ja_only_attrs_after_paragraph_line(self):
        en = ["----", "x", "----"]
        ja = ["[source,text]", "----", "x", "----"]
        self.assertEqual(st._keeps_ja_attrs(en, ja, "次のように表示されます:"), ["[source,text]"])
        self.assertEqual(st._keeps_ja_attrs(en, ja, ""), [])
        self.assertEqual(st._keeps_ja_attrs(en, ja, None), [])
        self.assertEqual(st._keeps_ja_attrs(en, ja, "+"), [])
        # EN に属性行があれば、EN の属性行を使う
        self.assertEqual(st._keeps_ja_attrs(["[source,bash]"] + en, ja, "出力:"), [])
        # [source,text] 以外の属性行は残さない (EN で消えた古い属性行など)
        stale = ["[source,bash,role=execute]"] + en
        self.assertEqual(st._keeps_ja_attrs(en, stale, "次のように表示されます:"), [])

    def test_real_setext_headings_in_en_are_not_guarded(self):
        """EN でも ---- が見出しの下線なら補わない (2 つの下線をコードブロック
        の開始と終了と取り違えるため)。"""
        en = "= T\n\nUsage\n-----\n\nText.\n\nSetup\n-----\n\nMore.\n"
        ja = "= T\n\n使用方法\n-----\n\n本文。\n\n設定手順\n-----\n\n続き。\n"
        self.assertEqual(st._guard_setext_titles(ja, en), (ja, [], []))
        # EN がコードブロックなら補う
        en_code = "= T\n\nExample output:\n-----\nText.\n-----\n"
        ja_code = "= T\n\n使用方法\n-----\nText.\n-----\n"
        self.assertEqual(st._guard_setext_titles(ja_code, en_code)[1], [4])

    def test_unmatched_page_with_real_headings_is_reported_not_guarded(self):
        """コードブロックの数が違い、EN に見出しになる形があれば、補わずに報告する。"""
        en = "= T\n\nUsage\n-----\n\nText.\n\nSetup\n-----\n\nMore.\n"
        ja = ("= T\n\n使用方法\n-----\n\n本文。\n\n設定手順\n-----\n\n続き。\n\n"
              "[source,bash]\n----\noc get vm\n----\n")
        self.assertEqual(st._guard_setext_titles(ja, en), (ja, [], [3]))
        # EN に見出しになる形がなければ、数が違っても補う
        en_plain = "= T\n\nExample output:\n-----\nText.\n-----\n"
        self.assertEqual(st._guard_setext_titles(ja, en_plain)[1], [4])

    def test_guard_keeps_crlf_line_endings(self):
        text = "= T\r\n\r\n出力:\r\n----\r\nx\r\n----\r\n\nLF の行\n"
        guarded, added, _ = st._guard_setext_titles(text)
        self.assertEqual(guarded, text.replace("出力:\r\n", "出力:\r\n[source,text]\r\n"))
        self.assertEqual(added, [4])


class TestBlockGaps(unittest.TestCase):
    def test_reconstruct_reproduces_en_layout(self):
        en = (
            "= T\n\n== Section\n* one `a`\n* two `b`\n\n\nText:\n"
            "[source,bash]\n----\noc get vm\n----\n"
        )
        blocks = _blocks(en)
        entries = [(b.block_type, list(b.lines)) for b in blocks]
        self.assertEqual(
            st._reconstruct_file(entries, st._block_gaps(blocks)), en
        )

    def test_blank_line_forced_when_blocks_would_merge(self):
        self.assertEqual(
            st._reconstruct_file([("prose", ["a"]), ("prose", ["b"])], [0, 0]),
            "a\n\nb\n",
        )

    def test_strip_inner_blank_lines(self):
        self.assertEqual(
            st._strip_inner_blank_lines(["* item", "+", "detail"],
                                        ["* 項目", "+", "", "詳細"]),
            ["* 項目", "+", "詳細"],
        )
        self.assertEqual(
            st._strip_inner_blank_lines(["a", "", "b"], ["あ", "", "い"]),
            ["あ", "", "い"],
        )

    def test_ensure_dash_list(self):
        self.assertEqual(
            st._ensure_dash_list(["- one", "- two"], ["- 1 つ目", "・2 つ目"]),
            ["- 1 つ目", "- 2 つ目"],
        )


# ---------------------------------------------------------------------------
# 重複セクション: 子セクションを持つ見出しは本文ありとみなす
# ---------------------------------------------------------------------------


class TestDedupHasBody(unittest.TestCase):
    def test_heading_with_child_section_is_kept(self):
        en = _blocks("== A\n\n=== Common\n\n==== Child\n\nbody\n")
        contents = [
            ("section_header", ["== A"]),
            ("section_header", ["=== 共通"]),
            ("section_header", ["==== 子"]),
            ("prose", ["本文"]),
            ("section_header", ["=== 共通"]),
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(st._dedup_section_indices(contents, en), {4})


# ---------------------------------------------------------------------------
# アドモニション: NOTE と Note の表記を EN の同じ位置に合わせる
# ---------------------------------------------------------------------------


class TestAdmonitionCase(unittest.TestCase):
    EN = "= T\n\nNOTE: Upper `a`.\n\nNote: lower `b`.\n"

    def test_plan_follows_en_position(self):
        ja = _blocks("= T\n\nNOTE: 大文字 `a`。\n\nNOTE: 小文字 `b`。\n")
        self.assertEqual(
            st._admonition_case_plan(_blocks(self.EN), ja), {1: "NOTE", 2: "Note"}
        )

    def test_plan_empty_when_counts_differ(self):
        ja = _blocks("= T\n\nNOTE: 大文字 `a`。\n")
        self.assertEqual(st._admonition_case_plan(_blocks(self.EN), ja), {})

    def test_postprocess_fixes_case_and_keeps_layout(self):
        ja = "= T\n\nNOTE: 大文字 `a`。\n\n\nNOTE: 小文字 `b`。\n"
        with tempfile.TemporaryDirectory() as tmp, _chdir(tmp):
            _write(tmp, "modules/m/pages/p.adoc", ja)
            with contextlib.redirect_stdout(io.StringIO()):
                changed = st._postfix_page("modules/m/pages/p.adoc", self.EN)
            with open("modules/m/pages/p.adoc", encoding="utf-8") as fh:
                result = fh.read()
        # 2 つ目だけを小文字に。JA の空行 (2 行) はそのまま
        self.assertTrue(changed)
        self.assertEqual(
            result, "= T\n\nNOTE: 大文字 `a`。\n\n\nNote: 小文字 `b`。\n"
        )


# ---------------------------------------------------------------------------
# アンカーとページ内参照
# ---------------------------------------------------------------------------


class TestAnchors(unittest.TestCase):
    def test_keep_ja_heading_anchor(self):
        self.assertEqual(
            st._keep_ja_heading_anchor(["== 旧 [[params]]"], ["== 新"], ["== New"]),
            ["== 新 [[params]]"],
        )
        # EN にもあるアンカーは、訳に含まれていれば二重に付けない
        self.assertEqual(
            st._keep_ja_heading_anchor(
                ["== 旧 [[params]]"], ["== 新 [[params]]"], ["== New [[params]]"]
            ),
            ["== 新 [[params]]"],
        )

    def test_title_reference_is_rewritten_to_id(self):
        en = "= T\n\n<<Storage Profile Parameters>>\n\n== Storage Profile Parameters\n\nx\n"
        ja = "= T\n\n<<Storage Profile Parameters>>\n\n== ストレージプロファイルのパラメーター\n\nx\n"
        text, notes = st._repair_xref_anchors(ja, en)
        self.assertEqual(notes, [])
        self.assertIn("<<_storage_profile_parameters>>", text)
        self.assertIn(
            "== ストレージプロファイルのパラメーター [[_storage_profile_parameters]]",
            text,
        )

    def test_auto_id_reference_gets_anchor(self):
        en = "= T\n\n<<_check_vm,see>>\n\n== Check VM\n"
        ja = "= T\n\n<<_check_vm,参照>>\n\n== VM の確認\n"
        text, notes = st._repair_xref_anchors(ja, en)
        self.assertEqual(notes, [])
        self.assertIn("== VM の確認 [[_check_vm]]", text)
        self.assertIn("<<_check_vm,参照>>", text)

    def test_resolved_references_are_untouched(self):
        ja = "= T\n\n<<quick,確認>>\n\n[[quick]]\n== 確認\n"
        self.assertEqual(st._repair_xref_anchors(ja, "= T\n\n== Check\n"), (ja, []))

    def test_ja_only_anchor_blocks(self):
        ja = _blocks("= T\n\n[[quick]]\n== 確認\n\n本文\n")
        self.assertEqual(ja_only_anchor_blocks(ja, {0, 2, 3}), {2: ["[[quick]]"]})


# ---------------------------------------------------------------------------
# 照合の取り違えによる重複
# ---------------------------------------------------------------------------


class TestConflictingDuplicates(unittest.TestCase):
    def test_same_ja_for_different_en_is_reported(self):
        src = _blocks("* Configure the `DataVolume` source\n"
                      "* Verify the golden image was created\n")
        contents = [("list_item", ["* `DataVolume` のソースを設定します"]),
                    ("list_item", ["* `DataVolume` のソースを設定します"])]
        self.assertEqual(st._find_conflicting_duplicates(contents, src), [0, 1])

    def test_paraphrased_en_is_not_reported(self):
        src = _blocks("Verify the filesystem reflects the expanded size:\n\n"
                      "Confirm the filesystem now reflects the expanded size:\n")
        contents = [("prose", ["ファイルシステムに拡張後のサイズが反映されたことを確認します。"]),
                    ("prose", ["ファイルシステムに拡張後のサイズが反映されたことを確認します。"])]
        self.assertEqual(st._find_conflicting_duplicates(contents, src), [])

    def test_ja_reference_fits(self):
        self.assertFalse(st._ja_reference_fits(
            ["* Configure `DataVolume` source"], ["* `StorageClass` を確認"]))
        self.assertTrue(st._ja_reference_fits(
            ["* Configure `DataVolume` source"], ["* `DataVolume` のソースを設定"]))
        self.assertTrue(st._ja_reference_fits(["* Configure it"], ["* 設定します"]))


# ---------------------------------------------------------------------------
# end-to-end: sync-translate.py main()
# ---------------------------------------------------------------------------

JA = (
    "= タイトル\n\n== はじめに\n\n"
    "`virtctl` に関する最初の段落。\n\n"
    "`StorageClass` オブジェクトに関する 2 番目の段落。\n\n"
    "`VolumeSnapshot` オブジェクトに関する 3 番目の段落。\n"
)
CHANGED_EN = EN.replace("Third paragraph", "Updated third paragraph")


def _init(r: _Repos, en: str, ja: str) -> None:
    r.commit(r.up, {PAGE: en})
    r.commit(r.ja, {PAGE: ja})
    r.run_script("sync-init.py", PAGE)
    r.commit(r.ja, {}, "init manifest")


class TestSyncTranslateFixes(unittest.TestCase):
    def test_layout_only_upstream_change_is_applied(self):
        """ブロックの内容が同じで空行だけが変わった場合も JA に反映する。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, EN, JA)
            r.commit(r.up, {PAGE: EN.replace("== Intro\n\n", "== Intro\n")})
            fake = _FakeAI()
            _run_main(r, "--branch", "translate/test", fake=fake)

            self.assertEqual(fake.calls, [])
            self.assertIn("== はじめに\n`virtctl`", r.read(PAGE))
            self.assertEqual(r.read(f"{ORIGINALS}/{PAGE}"),
                             EN.replace("== Intro\n\n", "== Intro\n"))

    def test_stale_translation_is_refreshed(self):
        en = EN.replace("about `virtctl`.", "about `virtctl` on OpenShift {ocp-min-version}.")
        ja = JA.replace("`virtctl` に関する", "OpenShift 4.18 の `virtctl` に関する")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, en, ja)
            fake = _FakeAI(template="OpenShift {{ocp-min-version}} の訳文{n}。")
            out = _run_main(r, "--branch", "translate/test", fake=fake)

            self.assertIn("  TRANSLATED  intro/prose/0  (stale)", out)
            self.assertEqual(len(fake.calls), 1)
            self.assertIn("現在の日本語翻訳 (古い)", fake.calls[0])
            self.assertIn("OpenShift {ocp-min-version} の訳文", r.read(PAGE))
            self.assertEqual(set(r.statuses().values()), {"synced"})

    CODE_EN = (
        "\n\n[source,bash]\n.Create the VM\n----\n# Create the VM\n"
        "oc apply -f {0}\n----\n"
    )
    # JA のコードは崩れている (Markdown のフェンス、余分な空白)
    CODE_JA = (
        "\n\n[source,bash]\n.VM を作成する\n----\n```bash\n# VM を作成します\n"
        "oc apply -f  vm.yaml\n```\n----\n"
    )

    def test_synced_code_block_is_kept_as_is(self):
        """EN が変わっていないコードブロックは、崩れていても JA のまま残す。"""
        en_old = EN.rstrip("\n") + self.CODE_EN.format("vm.yaml")
        en_new = CHANGED_EN.rstrip("\n") + self.CODE_EN.format("vm.yaml")
        ja = JA.rstrip("\n") + self.CODE_JA
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, en_old, ja)
            r.commit(r.up, {PAGE: en_new})
            out = _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            result = r.read(PAGE)

        self.assertIn("訳文 1。", result)         # ページは処理した
        self.assertIn(self.CODE_JA.strip("\n"), result)
        self.assertNotIn("POSTFIX", out)

    LITERAL_EN = "\n\n....\n1  Base VM  — cloned from {0}\n│\n2  Customize\n....\n"
    # JA は図の本文を訳し、継続行の桁を直している
    LITERAL_JA = "\n\n....\n1  ベース VM  — fedora からクローン\n│\n2  カスタマイズ\n....\n"

    def test_synced_literal_block_is_kept_as_is(self):
        """EN が変わっていないリテラルブロック (図など) は、JA のまま残す。

        旧実装は literal_block を常に EN の行にしていたため、同じページの
        別のブロックが変わっただけで、訳した図が EN に戻っていた。
        """
        en_old = EN.rstrip("\n") + self.LITERAL_EN.format("fedora")
        en_new = CHANGED_EN.rstrip("\n") + self.LITERAL_EN.format("fedora")
        ja = JA.rstrip("\n") + self.LITERAL_JA
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, en_old, ja)
            r.commit(r.up, {PAGE: en_new})
            _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            result = r.read(PAGE)

        self.assertIn("訳文 1。", result)         # ページは処理した
        self.assertIn(self.LITERAL_JA.strip("\n"), result)

    def test_changed_literal_block_uses_en(self):
        """EN が変わったリテラルブロックは EN の行にする (訳し直しは手で行う)。"""
        en_old = EN.rstrip("\n") + self.LITERAL_EN.format("fedora")
        en_new = EN.rstrip("\n") + self.LITERAL_EN.format("rhel")
        ja = JA.rstrip("\n") + self.LITERAL_JA
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, en_old, ja)
            r.commit(r.up, {PAGE: en_new})
            _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            result = r.read(PAGE)

        self.assertIn(self.LITERAL_EN.format("rhel").strip("\n"), result)
        self.assertNotIn("ベース VM", result)

    CODE_A = "\n\n[source,bash]\n----\n# Create the VM\noc apply -f vm.yaml\noc get vm\n----\n"
    CODE_B = ("\n\n[source,yaml]\n----\n# Service definition\napiVersion: v1\n"
              "kind: Service\nmetadata:\n  name: svc\n----\n")
    # コメントを訳した JA (内容が EN と同じでないため、位置で対応づく)
    CODE_A_JA = CODE_A.replace("# Create the VM", "# VM を作成します")
    CODE_B_JA = CODE_B.replace("# Service definition", "# Service の定義")

    def test_code_block_dropped_by_hand_is_not_paired_with_its_neighbour(self):
        """同期の後に JA のコードブロックを手で消しても、隣のブロックと組にしない。

        JA のコードが崩れていて内容で対応づかないとき、位置で対応づけると
        消したブロックの位置に隣のブロックが来るおそれがある。check が
        JA にないブロックを untranslated (missing) にする (MISSING) ため、
        同期済みとして残されることはなく、A は EN から作り直し、B は重複しない。
        """
        drift = lambda block: block.replace("vm.yaml", "vm.yaml ").replace(
            "kind: Service", "kind:  Service")
        en_old = EN.rstrip("\n") + self.CODE_A + self.CODE_B
        en_new = CHANGED_EN.rstrip("\n") + self.CODE_A + self.CODE_B
        ja = JA.rstrip("\n") + drift(self.CODE_A_JA) + drift(self.CODE_B_JA)
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, en_old, ja)
            r.commit(r.ja, {PAGE: JA.rstrip("\n") + drift(self.CODE_B_JA)}, "drop A")
            check = r.run_script("sync-check.py")
            missing = [line for line in check.stdout.splitlines()
                       if line.strip().startswith("MISSING")]
            info = {bid: b for bid, b in r.manifest()["files"][PAGE]["blocks"].items()
                    if b["status"] != "synced"}
            r.commit(r.ja, {}, "audit")
            r.commit(r.up, {PAGE: en_new})
            _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            result = r.read(PAGE)

        self.assertEqual(len(missing), 1, check.stdout)
        self.assertEqual([(b["status"], b["reason"]) for b in info.values()],
                         [("untranslated", "missing")])
        self.assertIn("oc apply -f vm.yaml", result)
        self.assertEqual(result.count("kind:"), 1)

    def test_changed_code_block_restored_and_comments_translated(self):
        """EN が変わったコードブロックは、コードを EN の行で組み立て直す。"""
        en_old = EN.rstrip("\n") + self.CODE_EN.format("vm.yaml")
        en_new = EN.rstrip("\n") + self.CODE_EN.format("vm-new.yaml")
        ja = JA.rstrip("\n") + self.CODE_JA
        fake = _FakeAI()
        fake.translate = lambda text: "# VM を作成します\noc apply -f vm-new.yaml"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, en_old, ja)
            r.commit(r.up, {PAGE: en_new})
            _run_main(r, "--branch", "translate/test", fake=fake)
            result = r.read(PAGE)

        self.assertIn(
            "[source,bash]\n.VM を作成する\n----\n# VM を作成します\n"
            "oc apply -f vm-new.yaml\n----\n",
            result,
        )
        self.assertNotIn("```", result)

    def test_rebuilt_code_block_keeps_ja_only_attribute(self):
        """EN の行で組み立て直しても、直前が段落の行なら JA の属性行を残す。"""
        out_en = "\n\nExpected output:\n----\nNAME   STATUS\nvm1    {0}\n----\n"
        out_ja = ("\n\n次のように表示されます:\n[source,text]\n----\nNAME   STATUS\n"
                  "vm1    Running\n----\n")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, EN.rstrip("\n") + out_en.format("Running"),
                  JA.rstrip("\n") + out_ja)
            r.commit(r.up, {PAGE: EN.rstrip("\n") + out_en.format("Stopped")})
            out = _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            result = r.read(PAGE)
        self.assertTrue(result.endswith(
            "次のように表示されます:\n[source,text]\n----\nNAME   STATUS\n"
            "vm1    Stopped\n----\n"
        ), result)
        self.assertNotIn("SETEXT", out)     # 見出しにならない長さの行

    def test_attribute_removed_upstream_is_not_kept(self):
        """EN で消えた属性行は、直前が段落の行でも残さない ([source,text] 以外)。"""
        out_en = "\n\nExpected output:\n{0}----\nNAME   STATUS\nvm1    {1}\n----\n"
        out_ja = ("\n\n次のように表示されます:\n[source,bash,role=execute]\n----\n"
                  "NAME   STATUS\nvm1    Running\n----\n")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, EN.rstrip("\n") + out_en.format("[source,bash,role=execute]\n", "Running"),
                  JA.rstrip("\n") + out_ja)
            r.commit(r.up, {PAGE: EN.rstrip("\n") + out_en.format("", "Stopped")})
            _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            result = r.read(PAGE)
        self.assertTrue(result.endswith(
            "次のように表示されます:\n----\nNAME   STATUS\nvm1    Stopped\n----\n"
        ), result)

    def test_expected_output_label_becomes_output_example_without_a_heading(self):
        """保持するブロックの手訳「期待される出力:」は、用語の修正で変えない。

        EN の ``Expected output:`` は変わっていないため、JA のまま残す
        (今回訳したブロックの場合は TR-43)。
        """
        out = "\n{0}\n----\nNAME   STATUS\n----\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, EN + out.format("Expected output:"), JA + out.format("期待される出力:"))
            r.commit(r.up, {PAGE: CHANGED_EN + out.format("Expected output:")})
            log = _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            result = r.read(PAGE)
        self.assertTrue(result.endswith(
            "\n期待される出力:\n----\nNAME   STATUS\n----\n"), result)
        self.assertNotIn("TERMFIX", log)
        self.assertNotIn("SETEXT", log)

    def test_tr43_translated_label_becomes_output_example_without_a_heading(self):
        """TR-43: 今回訳したラベルが用語の修正で「出力例:」(短い行) になっても、
        setext の補完が [source,text] を補うため見出しにならない。"""
        out = "\nExpected output:\n----\nNAME   STATUS\n----\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, EN, JA)
            r.commit(r.up, {PAGE: EN + out})
            log = _run_main(r, "--branch", "translate/test",
                            fake=_FakeAI(template="期待される出力:"))
            result = r.read(PAGE)
        self.assertTrue(result.endswith(
            "\n出力例:\n[source,text]\n----\nNAME   STATUS\n----\n"), result)
        self.assertIn("TERMFIX", log)
        self.assertIn(f"SETEXT      {PAGE}:", log)

    def test_source_text_added_where_a_new_line_becomes_a_title(self):
        """新しく訳した短い行の直後に ---- があれば、[source,text] を補う。

        訳文「例1」(2 文字) は、書式整形で「例 1」(3 文字) になってから見出しに
        なる長さになる。そのため書式整形の後に調べる。
        """
        new_en = EN + "\nExample output:\n----\nNAME   STATUS\n----\n"
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, EN, JA)
            r.commit(r.up, {PAGE: new_en})
            out = _run_main(r, "--branch", "translate/test",
                            fake=_FakeAI(template="例{n}"))
            result = r.read(PAGE)
        self.assertTrue(result.endswith(
            "\n例 1\n[source,text]\n----\nNAME   STATUS\n----\n"
        ), result)
        self.assertIn(f"SETEXT      {PAGE}:", out)

    def test_code_in_unprocessed_page_is_left_alone(self):
        """処理しないページのコードも、EN の行に戻さない (以前は step 10a で戻していた)。"""
        other = "modules/m/pages/other.adoc"
        code_en = "\n[source,bash]\n----\noc get vm\noc get vmi\noc get pods\noc get nodes\n----\n"
        code_ja = code_en.replace("oc get pods", "oc get  pods")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            r.commit(r.up, {PAGE: EN, other: EN + code_en})
            r.commit(r.ja, {PAGE: JA, other: JA + code_ja})
            r.run_script("sync-init.py", PAGE, other)
            r.commit(r.ja, {}, "init manifest")
            r.commit(r.up, {PAGE: CHANGED_EN})
            _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            result = r.read(other)
        self.assertEqual(result, JA + code_ja)

    def test_list_item_code_restored_after_translation(self):
        """AI がリスト項目の中の表の空白を詰めても、コードは EN に戻す。"""
        item = (
            "\n. Check the `DataVolume` status{0}:\n+\n[source,text]\n----\n"
            "┌──────┬───────┐\n│ Name │ Value │\n└──────┴───────┘\n----\n"
        )
        en_old = EN + item.format("")
        en_new = EN + item.format(" again")
        ja = JA + (
            "\n. `DataVolume` の状態を確認します:\n+\n[source,text]\n----\n"
            "┌──────┬───────┐\n│ Name │ Value │\n└──────┴───────┘\n----\n"
        )
        fake = _FakeAI()
        broken = (
            "`DataVolume` の状態を再確認します:\n+\n[source,text]\n----\n"
            "┌──┬──┐\n│ Name │ Value │\n└──┴──┘\n----"
        )
        fake.translate = lambda text: broken
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, en_old, ja)
            r.commit(r.up, {PAGE: en_new})
            out = _run_main(r, "--branch", "translate/test", fake=fake)
            result = r.read(PAGE)

        self.assertIn(
            ". `DataVolume` の状態を再確認します:\n+\n[source,text]\n----\n"
            "┌──────┬───────┐\n│ Name │ Value │\n└──────┴───────┘\n----\n",
            result,
        )
        # ページの処理の警告 (コードの復元の失敗など) がない
        self.assertNotIn("  WARNING", out)

    def test_broken_code_in_synced_list_item_is_kept(self):
        """EN が変わっていないリスト項目は、中のコードも JA のまま残す。"""
        item = (
            "\n. Check the `DataVolume` status:\n+\n[source,text]\n----\n"
            "┌──────┬───────┐\n│ Name │ Value │\n└──────┴───────┘\n----\n"
        )
        ja_item = (
            "\n. `DataVolume` の状態を確認します:\n+\n[source,text]\n----\n"
            "┌──┬──┐\n│ Name │ Value │\n└──┴──┘\n----\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, EN + item, JA + ja_item)
            r.commit(r.up, {PAGE: CHANGED_EN + item})
            out = _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            result = r.read(PAGE)

        self.assertNotIn("CODEFIX", out)
        self.assertIn(ja_item.strip("\n"), result)

    def test_ja_only_anchor_is_kept(self):
        ja = JA.replace("== はじめに", "[[intro]]\n== はじめに").replace(
            "最初の段落。", "最初の段落 (<<intro,はじめに>>)。")
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, EN, ja)
            r.commit(r.up, {PAGE: CHANGED_EN})
            out = _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            result = r.read(PAGE)
        self.assertIn("[[intro]]\n== はじめに", result)
        self.assertNotIn("unresolved reference", out)


if __name__ == "__main__":
    unittest.main()
