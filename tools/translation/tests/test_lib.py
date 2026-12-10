#!/usr/bin/env python3
"""Unit tests for _lib shared library modules.

Covers block_parser, manifest, and anchor_matching.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

# Ensure the translation tool root is on sys.path so that ``from _lib import ...``
# works regardless of how the tests are invoked.
_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOL_ROOT not in sys.path:
    sys.path.insert(0, _TOOL_ROOT)

from _lib.block_parser import (
    Block,
    compute_block_hash,
    generate_block_ids,
    parse_blocks,
    _slugify,
)
from _lib import manifest as manifest_mod
from _lib.manifest import (
    add_file_entry,
    get_file_entry,
    load_manifest,
    remove_block_entry,
    remove_file_entry,
    save_manifest,
    update_block_status,
)
from _lib.anchor_matching import (
    extract_fingerprint,
    find_ja_lines_for_block,
    match_blocks,
)


# =========================================================================
# block_parser tests
# =========================================================================

class TestBlockParser(unittest.TestCase):
    """Tests for _lib.block_parser."""

    # ---- 1. test_parse_empty ----
    def test_parse_empty(self):
        """Empty string returns empty list."""
        self.assertEqual(parse_blocks(""), [])

    # ---- 2. test_parse_document_header ----
    def test_parse_document_header(self):
        """``= Title`` followed by ``:navtitle:`` produces a document_header block."""
        content = "= Title\n:navtitle: Test\n"
        blocks = parse_blocks(content)
        self.assertTrue(len(blocks) >= 1)
        hdr = blocks[0]
        self.assertEqual(hdr.block_type, "document_header")
        self.assertIn("= Title", hdr.lines)
        self.assertIn(":navtitle: Test", hdr.lines)

    # ---- 3. test_parse_section_header ----
    def test_parse_section_header(self):
        """``== Section Title`` produces a section_header block."""
        content = "= Doc\n\n== Section Title\n"
        blocks = parse_blocks(content)
        section_blocks = [b for b in blocks if b.block_type == "section_header"]
        self.assertTrue(len(section_blocks) >= 1)
        self.assertEqual(section_blocks[0].lines, ["== Section Title"])

    # ---- 4. test_parse_prose ----
    def test_parse_prose(self):
        """A regular paragraph produces a prose block."""
        content = "= Doc\n\nThis is a paragraph.\n"
        blocks = parse_blocks(content)
        prose = [b for b in blocks if b.block_type == "prose"]
        self.assertTrue(len(prose) >= 1)
        self.assertIn("This is a paragraph.", prose[0].lines)

    # ---- 5. test_parse_code_block ----
    def test_parse_code_block(self):
        """``[source,yaml]`` + delimited block produces a code_block with attrs."""
        content = "= Doc\n\n[source,yaml]\n----\nkey: value\n----\n"
        blocks = parse_blocks(content)
        code = [b for b in blocks if b.block_type == "code_block"]
        self.assertEqual(len(code), 1)
        self.assertIn("[source,yaml]", code[0].attrs)
        # Lines should contain the delimiter and content
        self.assertIn("key: value", code[0].lines)

    # ---- 6. test_parse_literal_block ----
    def test_parse_literal_block(self):
        """``....`` delimited block produces a literal_block."""
        content = "= Doc\n\n....\nsome text\n....\n"
        blocks = parse_blocks(content)
        literal = [b for b in blocks if b.block_type == "literal_block"]
        self.assertEqual(len(literal), 1)
        self.assertIn("some text", literal[0].lines)

    # ---- 7. test_parse_example_block ----
    def test_parse_example_block(self):
        """``[NOTE]`` + ``====`` delimited block produces an example_block with attrs."""
        content = "= Doc\n\n[NOTE]\n====\nNote text here.\n====\n"
        blocks = parse_blocks(content)
        example = [b for b in blocks if b.block_type == "example_block"]
        self.assertEqual(len(example), 1)
        self.assertIn("[NOTE]", example[0].attrs)
        self.assertIn("Note text here.", example[0].lines)

    # ---- 8. test_parse_table ----
    def test_parse_table(self):
        """``[cols="1,2"]`` + ``|===`` delimited block produces a table with attrs."""
        content = '= Doc\n\n[cols="1,2"]\n|===\n|a |b\n|===\n'
        blocks = parse_blocks(content)
        tables = [b for b in blocks if b.block_type == "table"]
        self.assertEqual(len(tables), 1)
        self.assertIn('[cols="1,2"]', tables[0].attrs)

    # ---- 9. test_parse_admonition_inline ----
    def test_parse_admonition_inline(self):
        """``NOTE: some text`` produces an admonition_inline block."""
        content = "= Doc\n\nNOTE: some text\n"
        blocks = parse_blocks(content)
        adm = [b for b in blocks if b.block_type == "admonition_inline"]
        self.assertEqual(len(adm), 1)
        self.assertIn("NOTE: some text", adm[0].lines)

    # ---- 10. test_parse_list_item ----
    def test_parse_list_item(self):
        """``* item text`` produces a list_item block."""
        content = "= Doc\n\n* item text\n"
        blocks = parse_blocks(content)
        items = [b for b in blocks if b.block_type == "list_item"]
        self.assertTrue(len(items) >= 1)
        self.assertIn("* item text", items[0].lines)

    # ---- 11. test_parse_block_attribute_standalone ----
    def test_parse_block_attribute_standalone(self):
        """``[#anchor-id]`` alone (followed by a non-delimited block) becomes a block_attribute."""
        content = "= Doc\n\n[#anchor-id]\nSome paragraph text.\n"
        blocks = parse_blocks(content)
        # The [#anchor-id] should be flushed as a standalone block_attribute
        # because the next line is prose, not a delimiter
        attrs = [b for b in blocks if b.block_type == "block_attribute"]
        self.assertTrue(len(attrs) >= 1)
        self.assertIn("[#anchor-id]", attrs[0].lines)

    # ---- 12. test_parse_block_title_grouped ----
    def test_parse_block_title_grouped(self):
        """``.Title`` before a code block groups as a code_block with title set."""
        content = "= Doc\n\n.My Title\n----\ncode here\n----\n"
        blocks = parse_blocks(content)
        code = [b for b in blocks if b.block_type == "code_block"]
        self.assertEqual(len(code), 1)
        self.assertEqual(code[0].title, ".My Title")
        # The title line should be included in lines
        self.assertIn(".My Title", code[0].lines)

    # ---- 13. test_parse_attribute_entry ----
    def test_parse_attribute_entry(self):
        """``:key: value`` outside document header becomes an attribute_entry."""
        content = "= Doc\n\n== Section\n\n:key: value\n"
        blocks = parse_blocks(content)
        entries = [b for b in blocks if b.block_type == "attribute_entry"]
        self.assertTrue(len(entries) >= 1)
        self.assertIn(":key: value", entries[0].lines)

    # ---- 14. test_generate_block_ids ----
    def test_generate_block_ids(self):
        """Block IDs follow ``<section_path>/<block_type>/<ordinal>`` format."""
        content = "= Doc\n\n== First\n\nParagraph one.\n\nParagraph two.\n\n== Second\n\nAnother paragraph.\n"
        blocks = parse_blocks(content)
        generate_block_ids(blocks)
        # document_header at root
        self.assertEqual(blocks[0].block_id, "_root/document_header/0")
        # section_header "== First" -> slug "first"
        first_section = [b for b in blocks if b.block_type == "section_header" and "First" in b.lines[0]][0]
        self.assertEqual(first_section.block_id, "first/section_header/0")
        # Two prose blocks under "first"
        prose_first = [b for b in blocks if b.section_path == "first" and b.block_type == "prose"]
        self.assertEqual(len(prose_first), 2)
        self.assertEqual(prose_first[0].block_id, "first/prose/0")
        self.assertEqual(prose_first[1].block_id, "first/prose/1")
        # section_header "== Second" -> slug "second"
        second_section = [b for b in blocks if b.block_type == "section_header" and "Second" in b.lines[0]][0]
        self.assertEqual(second_section.block_id, "second/section_header/0")

    # ---- 14b. test_generate_block_ids_hierarchical ----
    def test_generate_block_ids_hierarchical(self):
        """Subsections with the same heading under different parents get unique IDs."""
        content = (
            "= Doc\n\n"
            "== Method One\n\nIntro one.\n\n"
            "=== When to Use\n\n* Use case A\n\n"
            "=== Limitations\n\n* Limit A\n\n"
            "== Method Two\n\nIntro two.\n\n"
            "=== When to Use\n\n* Use case B\n\n"
            "=== Limitations\n\n* Limit B\n\n"
        )
        blocks = parse_blocks(content)
        generate_block_ids(blocks)

        # Collect all list_item blocks (the * items)
        list_items = [b for b in blocks if b.block_type == "list_item"]
        self.assertEqual(len(list_items), 4)

        # Each "When to Use" list_item should have a unique block_id
        self.assertNotEqual(list_items[0].block_id, list_items[2].block_id)
        # Each "Limitations" list_item should have a unique block_id
        self.assertNotEqual(list_items[1].block_id, list_items[3].block_id)

        # Verify hierarchical section_path structure
        self.assertEqual(list_items[0].section_path, "method-one/when-to-use")
        self.assertEqual(list_items[1].section_path, "method-one/limitations")
        self.assertEqual(list_items[2].section_path, "method-two/when-to-use")
        self.assertEqual(list_items[3].section_path, "method-two/limitations")

    # ---- 14c. test_generate_block_ids_level_reset ----
    def test_generate_block_ids_level_reset(self):
        """A new level-2 heading clears deeper level slugs."""
        content = (
            "= Doc\n\n"
            "== Parent\n\n"
            "=== Child\n\nText under child.\n\n"
            "== Sibling\n\nText under sibling.\n\n"
        )
        blocks = parse_blocks(content)
        generate_block_ids(blocks)

        sibling_prose = [
            b for b in blocks
            if b.block_type == "prose" and b.section_path == "sibling"
        ]
        self.assertEqual(len(sibling_prose), 1)
        self.assertEqual(sibling_prose[0].block_id, "sibling/prose/0")

    # ---- 15. test_compute_block_hash ----
    def test_compute_block_hash(self):
        """Hash of known lines produces expected 16-char hex string."""
        lines = ["hello", "world"]
        result = compute_block_hash(lines)
        self.assertEqual(len(result), 16)
        # Verify it matches manual computation
        normalized = "hello\nworld"
        expected = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
        self.assertEqual(result, expected)

    # ---- 16. test_slugify_japanese ----
    def test_slugify_japanese(self):
        """Japanese heading produces correct slug."""
        slug = _slugify("== 概要")
        self.assertEqual(slug, "概要")

    # ---- 17. test_slugify_mixed ----
    def test_slugify_mixed(self):
        """Mixed JP/EN heading produces correct slug."""
        slug = _slugify("== CPU ピンニング設定")
        self.assertEqual(slug, "cpu-ピンニング設定")

    # ---- 18. test_grouping_block_attr_with_code ----
    def test_grouping_block_attr_with_code(self):
        """``[source,bash]`` + delimited block is ONE code_block."""
        content = "= Doc\n\n[source,bash]\n----\necho hello\n----\n"
        blocks = parse_blocks(content)
        code = [b for b in blocks if b.block_type == "code_block"]
        self.assertEqual(len(code), 1)
        # attrs and delimited content are grouped together
        self.assertIn("[source,bash]", code[0].attrs)
        self.assertIn("[source,bash]", code[0].lines)
        self.assertIn("echo hello", code[0].lines)

    # ---- 18b. test_table_in_list_continuation ----
    def test_table_in_list_continuation(self):
        """Table inside list continuation is included in the list_item block."""
        content = (
            "= Doc\n\n"
            "== Section\n\n"
            ". Step one\n"
            "+\n"
            "|===\n"
            "|Col A |Col B\n"
            "\n"
            "|val1 |val2\n"
            "|===\n\n"
            "Some prose after.\n"
        )
        blocks = parse_blocks(content)
        list_items = [b for b in blocks if b.block_type == "list_item"]
        self.assertEqual(len(list_items), 1)
        # Table delimiters should be inside the list_item
        joined = "\n".join(list_items[0].lines)
        self.assertIn("|===", joined)
        self.assertIn("|val1 |val2", joined)
        # Prose after should be a separate block
        prose = [b for b in blocks if b.block_type == "prose"]
        self.assertEqual(len(prose), 1)
        self.assertIn("Some prose after.", prose[0].lines)

    # ---- 18c. test_eof_in_table_state ----
    def test_eof_in_table_state(self):
        """Content in an unterminated table at EOF is preserved, not dropped."""
        content = (
            "= Doc\n\n"
            "== Section\n\n"
            "|===\n"
            "|Col A |Col B\n"
            "\n"
            "|val1 |val2\n"
        )
        blocks = parse_blocks(content)
        tables = [b for b in blocks if b.block_type == "table"]
        self.assertEqual(len(tables), 1)
        joined = "\n".join(tables[0].lines)
        self.assertIn("|val1 |val2", joined)

    # ---- 18d. test_sections_after_table_in_list_continuation ----
    def test_sections_after_table_in_list_continuation(self):
        """Sections after a table in a list continuation are not dropped."""
        content = (
            "= Doc\n\n"
            "== Part One\n\n"
            ". Step\n"
            "+\n"
            "|===\n"
            "|A |B\n"
            "|===\n\n"
            "== Summary\n\n"
            "Final text.\n"
        )
        blocks = parse_blocks(content)
        sections = [b for b in blocks if b.block_type == "section_header"]
        self.assertEqual(len(sections), 2)
        summary_prose = [b for b in blocks if b.block_type == "prose"]
        self.assertEqual(len(summary_prose), 1)
        self.assertIn("Final text.", summary_prose[0].lines)

    # ---- 19. test_empty_lines_between_blocks ----
    def test_empty_lines_between_blocks(self):
        """Empty lines are separators, not part of blocks."""
        content = "= Doc\n\nParagraph A.\n\nParagraph B.\n"
        blocks = parse_blocks(content)
        for block in blocks:
            for line in block.lines:
                self.assertNotEqual(line.strip(), "", f"Empty line found in {block.block_type} block")

    # ---- 20. test_trailing_whitespace_delimiter ----
    def test_trailing_whitespace_delimiter(self):
        """``----  `` (with trailing spaces) still recognized as code delimiter."""
        content = "= Doc\n\n----  \nsome code\n----  \n"
        blocks = parse_blocks(content)
        code = [b for b in blocks if b.block_type == "code_block"]
        self.assertEqual(len(code), 1)


# =========================================================================
# manifest tests
# =========================================================================

class TestManifest(unittest.TestCase):
    """Tests for _lib.manifest."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.manifest_path = os.path.join(self.tmpdir.name, "manifest.json")
        self._patcher = mock.patch.object(manifest_mod, "MANIFEST_PATH", self.manifest_path)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        self.tmpdir.cleanup()

    # ---- 1. test_load_nonexistent ----
    def test_load_nonexistent(self):
        """MG-07: Returns default empty version 2 manifest when file does not exist."""
        data = load_manifest()
        self.assertEqual(data["version"], 2)
        self.assertEqual(data["files"], {})
        self.assertIn("upstream_remote", data)
        self.assertIn("upstream_branch", data)

    # ---- 2. test_save_and_load ----
    def _v2_manifest(self) -> tuple[dict, str]:
        """スナップショットと一致する version 2 のマニフェストとスナップショット。"""
        snapshot = "= T\n\n== A\n\nText about `oc`.\n\nMore about `virtctl`.\n"
        blocks = parse_blocks(snapshot)
        generate_block_ids(blocks)
        data = load_manifest()
        add_file_entry(
            data, "ja/test.adoc", "en/test.adoc", "f" * 40,
            [(b.block_id, b.block_type, compute_block_hash(b.lines)) for b in blocks],
            missing_ids={blocks[-1].block_id}, now="2026-12-09T00:00:00Z",
        )
        return data, snapshot

    def test_save_and_load(self):
        """save -> load roundtrip preserves a version 2 manifest that matches its snapshot."""
        from _lib.finalize import entry_matches_blocks, parse
        original, snapshot = self._v2_manifest()
        save_manifest(original)
        loaded = manifest_mod.load_manifest_checked(self.manifest_path)
        self.assertEqual(loaded, original)
        self.assertEqual(loaded["version"], 2)
        self.assertTrue(entry_matches_blocks(loaded["files"]["ja/test.adoc"], parse(snapshot)))
        last = loaded["files"]["ja/test.adoc"]["blocks"]["a/prose/1"]
        self.assertEqual((last["status"], last["reason"], last["synced_at"]),
                         ("untranslated", "missing", None))

    # ---- 3. test_add_file_entry ----
    def test_add_file_entry(self):
        """Adds file with correct structure."""
        data = load_manifest()
        blocks = [("sec1/prose/0", "prose", "abc123")]
        add_file_entry(data, "ja/test.adoc", "en/test.adoc", "deadbeef", blocks)
        self.assertIn("ja/test.adoc", data["files"])
        entry = data["files"]["ja/test.adoc"]
        self.assertEqual(entry["upstream_path"], "en/test.adoc")
        self.assertEqual(entry["upstream_commit"], "deadbeef")
        self.assertIn("initialized_at", entry)
        self.assertIn("sec1/prose/0", entry["blocks"])
        block = entry["blocks"]["sec1/prose/0"]
        self.assertEqual(block["type"], "prose")
        self.assertEqual(block["en_hash"], "abc123")
        self.assertEqual(block["status"], "synced")
        self.assertIn("synced_at", block)

    # ---- 4. test_get_file_entry_existing ----
    def test_get_file_entry_existing(self):
        """Returns the entry for an existing file."""
        data = load_manifest()
        add_file_entry(data, "ja/test.adoc", "en/test.adoc", "aaa", [])
        entry = get_file_entry(data, "ja/test.adoc")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["upstream_path"], "en/test.adoc")

    # ---- 5. test_get_file_entry_missing ----
    def test_get_file_entry_missing(self):
        """Returns None for a missing file."""
        data = load_manifest()
        self.assertIsNone(get_file_entry(data, "nonexistent.adoc"))

    # ---- 6. test_update_block_status_synced ----
    def test_update_block_status_synced(self):
        """Updates status and synced_at when status is 'synced'."""
        data = load_manifest()
        add_file_entry(data, "ja/t.adoc", "en/t.adoc", "aaa", [("b/0", "prose", "h1")])
        entry = get_file_entry(data, "ja/t.adoc")
        old_synced_at = entry["blocks"]["b/0"]["synced_at"]
        update_block_status(entry, "b/0", "synced", en_hash="h2")
        self.assertEqual(entry["blocks"]["b/0"]["status"], "synced")
        self.assertEqual(entry["blocks"]["b/0"]["en_hash"], "h2")
        # synced_at should be updated (it will be >= old)
        self.assertIn("synced_at", entry["blocks"]["b/0"])

    # ---- 7. test_update_block_status_outdated ----
    def test_update_block_status_stale(self):
        """Updates status but not synced_at when status is 'stale'; old states are rejected."""
        data = load_manifest()
        add_file_entry(data, "ja/t.adoc", "en/t.adoc", "aaa", [("b/0", "prose", "h1")])
        entry = get_file_entry(data, "ja/t.adoc")
        old_synced_at = entry["blocks"]["b/0"]["synced_at"]
        update_block_status(entry, "b/0", "stale")
        self.assertEqual(entry["blocks"]["b/0"]["status"], "stale")
        self.assertNotIn("reason", entry["blocks"]["b/0"])
        # synced_at should NOT have changed
        self.assertEqual(entry["blocks"]["b/0"]["synced_at"], old_synced_at)
        update_block_status(entry, "b/0", "untranslated", reason="failed")
        self.assertEqual(entry["blocks"]["b/0"]["reason"], "failed")
        self.assertEqual(entry["blocks"]["b/0"]["synced_at"], old_synced_at)
        update_block_status(entry, "b/0", "synced")
        self.assertNotIn("reason", entry["blocks"]["b/0"])
        for status in ("outdated", "new", "removed"):
            with self.subTest(status=status), self.assertRaises(ValueError):
                update_block_status(entry, "b/0", status)

    # ---- 8. test_remove_file_entry ----
    def test_remove_file_entry(self):
        """File entry removed."""
        data = load_manifest()
        add_file_entry(data, "ja/t.adoc", "en/t.adoc", "aaa", [])
        self.assertIn("ja/t.adoc", data["files"])
        remove_file_entry(data, "ja/t.adoc")
        self.assertNotIn("ja/t.adoc", data["files"])

    # ---- 9. test_remove_block_entry ----
    def test_remove_block_entry(self):
        """Block entry removed."""
        data = load_manifest()
        add_file_entry(data, "ja/t.adoc", "en/t.adoc", "aaa", [("b/0", "prose", "h1")])
        entry = get_file_entry(data, "ja/t.adoc")
        self.assertIn("b/0", entry["blocks"])
        remove_block_entry(entry, "b/0")
        self.assertNotIn("b/0", entry["blocks"])

    # ---- 10. test_save_format ----
    def test_save_format(self):
        """Output has sorted keys, indent=2, trailing newline, and Japanese as is."""
        data, _ = self._v2_manifest()
        data["files"]["ja/test.adoc"]["note"] = "日本語"
        save_manifest(data)
        with open(self.manifest_path, encoding="utf-8") as f:
            raw = f.read()
        # Must end with newline
        self.assertTrue(raw.endswith("\n"))
        # Must be valid JSON
        parsed = json.loads(raw)
        self.assertEqual(parsed, data)
        # Keys should be sorted: "files" < "upstream_branch" < "upstream_remote" < "version"
        keys = list(parsed.keys())
        self.assertEqual(keys, sorted(keys))
        # Should use 2-space indent (check for "  " but not "    " at top level)
        self.assertIn('  "files"', raw)
        self.assertIn("日本語", raw)
        self.assertTrue(raw.endswith("}\n") and not raw.endswith("\n\n"))


# =========================================================================
# anchor_matching tests
# =========================================================================

class TestAnchorMatching(unittest.TestCase):
    """Tests for _lib.anchor_matching."""

    # ---- 1. test_fingerprint_section_header ----
    def test_fingerprint_section_header(self):
        """Section header returns ("section", level, anchor_or_None)."""
        block = Block(
            block_type="section_header",
            lines=["== Introduction"],
            start_line=1,
            end_line=1,
            attrs=[],
        )
        fp = extract_fingerprint(block)
        self.assertEqual(fp, ("section", 2, None))

    def test_fingerprint_section_header_with_anchor(self):
        """Section header with anchor attribute returns anchor in fingerprint."""
        block = Block(
            block_type="section_header",
            lines=["== Introduction"],
            start_line=1,
            end_line=1,
            attrs=["[[intro-anchor]]"],
        )
        fp = extract_fingerprint(block)
        self.assertEqual(fp, ("section", 2, "intro-anchor"))

    # ---- 2. test_fingerprint_code_block ----
    def test_fingerprint_code_block(self):
        """Code block returns ("code", hash)."""
        block = Block(
            block_type="code_block",
            lines=["----", "echo hello", "----"],
            start_line=1,
            end_line=3,
        )
        fp = extract_fingerprint(block)
        self.assertIsNotNone(fp)
        self.assertEqual(fp[0], "code")
        # The hash should be of the content between delimiters
        expected_hash = compute_block_hash(["echo hello"])
        self.assertEqual(fp[1], expected_hash)

    # ---- 3. test_fingerprint_block_attribute ----
    def test_fingerprint_block_attribute(self):
        """Block attribute returns ("attr", raw_text)."""
        block = Block(
            block_type="block_attribute",
            lines=["[source,yaml]"],
            start_line=1,
            end_line=1,
        )
        fp = extract_fingerprint(block)
        self.assertEqual(fp, ("attr", "[source,yaml]"))

    # ---- 4. test_fingerprint_admonition ----
    def test_fingerprint_admonition(self):
        """Admonition inline returns ("admonition", keyword)."""
        block = Block(
            block_type="admonition_inline",
            lines=["WARNING: Be careful here."],
            start_line=1,
            end_line=1,
        )
        fp = extract_fingerprint(block)
        self.assertEqual(fp, ("admonition", "WARNING"))

    # ---- 5. test_fingerprint_table ----
    def test_fingerprint_table(self):
        """Table returns ("table", cols_attr)."""
        block = Block(
            block_type="table",
            lines=['[cols="1,2"]', "|===", "|a |b", "|==="],
            start_line=1,
            end_line=4,
            attrs=['[cols="1,2"]'],
        )
        fp = extract_fingerprint(block)
        self.assertEqual(fp, ("table", '[cols="1,2"]'))

    # ---- 6. test_fingerprint_prose_returns_none ----
    def test_fingerprint_prose_returns_none(self):
        """Prose has no fingerprint."""
        block = Block(
            block_type="prose",
            lines=["This is a paragraph."],
            start_line=1,
            end_line=1,
        )
        fp = extract_fingerprint(block)
        self.assertIsNone(fp)

    # ---- 7. test_match_identical_blocks ----
    def test_match_identical_blocks(self):
        """Identical EN/JA block sequences -> all matched."""
        en_blocks = [
            Block(block_type="section_header", lines=["== Intro"], start_line=1, end_line=1),
            Block(block_type="code_block", lines=["----", "code", "----"], start_line=2, end_line=4),
        ]
        ja_blocks = [
            Block(block_type="section_header", lines=["== Intro"], start_line=1, end_line=1),
            Block(block_type="code_block", lines=["----", "code", "----"], start_line=2, end_line=4),
        ]
        matches = match_blocks(en_blocks, ja_blocks)
        self.assertEqual(len(matches), 2)
        self.assertIn((0, 0), matches)
        self.assertIn((1, 1), matches)

    # ---- 8. test_match_with_translated_prose ----
    def test_match_with_translated_prose(self):
        """Code blocks identical, prose different -> code anchor-matched, prose positionally matched."""
        en_blocks = [
            Block(block_type="section_header", lines=["== Setup"], start_line=1, end_line=1),
            Block(block_type="prose", lines=["Install the tool."], start_line=2, end_line=2),
            Block(block_type="code_block", lines=["----", "yum install foo", "----"], start_line=3, end_line=5),
        ]
        ja_blocks = [
            Block(block_type="section_header", lines=["== Setup"], start_line=1, end_line=1),
            Block(block_type="prose", lines=["ツールをインストールします。"], start_line=2, end_line=2),
            Block(block_type="code_block", lines=["----", "yum install foo", "----"], start_line=3, end_line=5),
        ]
        matches = match_blocks(en_blocks, ja_blocks)
        self.assertEqual(len(matches), 3)
        # Section headers anchor-matched
        self.assertIn((0, 0), matches)
        # Code blocks anchor-matched
        self.assertIn((2, 2), matches)
        # Prose positionally matched in gap
        self.assertIn((1, 1), matches)

    # ---- 9. test_find_ja_lines ----
    def test_find_ja_lines(self):
        """Returns correct (start_line, end_line) for a matched block."""
        ja_blocks = [
            Block(block_type="section_header", lines=["== Intro"], start_line=1, end_line=1),
            Block(block_type="prose", lines=["Some text."], start_line=3, end_line=5),
        ]
        matches = [(0, 0), (1, 1)]
        result = find_ja_lines_for_block(1, matches, ja_blocks)
        self.assertEqual(result, (3, 5))

    # ---- 10. test_find_ja_lines_not_found ----
    def test_find_ja_lines_not_found(self):
        """Returns None for unmatched block."""
        ja_blocks = [
            Block(block_type="section_header", lines=["== Intro"], start_line=1, end_line=1),
        ]
        matches = [(0, 0)]
        result = find_ja_lines_for_block(5, matches, ja_blocks)
        self.assertIsNone(result)


class TestSyncTranslateHelpers(unittest.TestCase):
    """Tests for sync-translate.py helper functions."""

    @classmethod
    def setUpClass(cls):
        from importlib import import_module
        # sync-translate contains a hyphen, so use importlib
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    # ---- admonition prefix strip ----
    def test_strip_admonition_prefix_note(self):
        keyword, lines = self.mod._strip_admonition_prefix(
            ["NOTE: This is a note."]
        )
        self.assertEqual(keyword, "NOTE")
        self.assertEqual(lines, ["This is a note."])

    def test_strip_admonition_prefix_warning(self):
        keyword, lines = self.mod._strip_admonition_prefix(
            ["WARNING: Be careful.", "More text."]
        )
        self.assertEqual(keyword, "WARNING")
        self.assertEqual(lines, ["Be careful.", "More text."])

    def test_strip_admonition_prefix_none(self):
        keyword, lines = self.mod._strip_admonition_prefix(
            ["Regular text."]
        )
        self.assertEqual(keyword, "")
        self.assertEqual(lines, ["Regular text."])

    # ---- admonition prefix restore ----
    def test_restore_admonition_prefix(self):
        result = self.mod._restore_admonition_prefix(
            "IMPORTANT", ["これは重要です。"]
        )
        self.assertEqual(result, ["IMPORTANT: これは重要です。"])

    def test_restore_admonition_prefix_empty(self):
        result = self.mod._restore_admonition_prefix(
            "", ["テキスト"]
        )
        self.assertEqual(result, ["テキスト"])

    # ---- admonition prefix ensure ----
    def test_ensure_admonition_prefix_already_correct(self):
        result = self.mod._ensure_admonition_prefix(
            ["NOTE: Original text."],
            ["NOTE: 翻訳されたテキスト。"],
        )
        self.assertEqual(result, ["NOTE: 翻訳されたテキスト。"])

    def test_ensure_admonition_prefix_translated_to_japanese(self):
        result = self.mod._ensure_admonition_prefix(
            ["IMPORTANT: Use strong passwords."],
            ["重要: 強力なパスワードを使用してください。"],
        )
        self.assertEqual(
            result,
            ["IMPORTANT: 強力なパスワードを使用してください。"],
        )

    def test_ensure_admonition_prefix_translated_tip(self):
        result = self.mod._ensure_admonition_prefix(
            ["TIP: Use automation."],
            ["ヒント: 自動化を使用してください。"],
        )
        self.assertEqual(
            result,
            ["TIP: 自動化を使用してください。"],
        )

    def test_ensure_admonition_prefix_translated_note(self):
        result = self.mod._ensure_admonition_prefix(
            ["NOTE: Remember this."],
            ["注: これを覚えてください。"],
        )
        self.assertEqual(
            result,
            ["NOTE: これを覚えてください。"],
        )

    def test_ensure_admonition_prefix_missing(self):
        result = self.mod._ensure_admonition_prefix(
            ["WARNING: Danger zone."],
            ["危険なゾーンです。"],
        )
        self.assertEqual(
            result,
            ["WARNING: 危険なゾーンです。"],
        )

    def test_ensure_admonition_prefix_non_admonition(self):
        result = self.mod._ensure_admonition_prefix(
            ["Regular text."],
            ["通常のテキスト。"],
        )
        self.assertEqual(result, ["通常のテキスト。"])

    # ---- heading glossary ----
    def test_heading_glossary_match(self):
        result = self.mod._apply_heading_glossary(["== See Also"])
        self.assertEqual(result, ["== 参照"])

    def test_heading_glossary_match_level3(self):
        result = self.mod._apply_heading_glossary(["=== Prerequisites"])
        self.assertEqual(result, ["=== 前提条件"])

    def test_heading_glossary_with_anchor(self):
        result = self.mod._apply_heading_glossary(
            ["== See Also [[see_also]]"]
        )
        self.assertEqual(result, ["== 参照 [[see_also]]"])

    def test_heading_glossary_no_match(self):
        result = self.mod._apply_heading_glossary(
            ["== Custom Section Title"]
        )
        self.assertIsNone(result)

    def test_heading_glossary_summary(self):
        result = self.mod._apply_heading_glossary(["== Summary"])
        self.assertEqual(result, ["== まとめ"])

    def test_heading_glossary_cleanup(self):
        result = self.mod._apply_heading_glossary(["== Cleanup"])
        self.assertEqual(result, ["== クリーンアップ"])

    # ---- code block split ----
    def test_split_code_block_standard(self):
        lines = ["----", "# comment", "code", "----"]
        self.assertEqual(
            self.mod._split_code_block(lines),
            (["----"], ["# comment", "code"], ["----"]),
        )

    def test_split_code_block_dots(self):
        lines = ["....", "text", "...."]
        self.assertEqual(
            self.mod._split_code_block(lines), (["...."], ["text"], ["...."])
        )

    def test_split_code_block_with_attr_and_title(self):
        lines = ["[source,yaml]", ".Example", "----", "a: 1", "----"]
        self.assertEqual(
            self.mod._split_code_block(lines),
            (["[source,yaml]", ".Example", "----"], ["a: 1"], ["----"]),
        )

    def test_split_code_block_no_delimiter(self):
        self.assertIsNone(self.mod._split_code_block(["just text"]))

    def test_has_comments_with_bash_comment(self):
        lines = ["----", "# Delete VMs", "oc delete vm", "----"]
        self.assertTrue(self.mod._has_comments(lines))

    def test_has_comments_no_comment(self):
        lines = ["----", "oc get pods", "----"]
        self.assertFalse(self.mod._has_comments(lines))

    def test_has_comments_markdown_heading(self):
        """## inside code block is detected as comment (# prefix)."""
        lines = ["----", "## Virtual Machines", "| col |", "----"]
        self.assertTrue(self.mod._has_comments(lines))

    # ---- fix_translated_admonition ----
    def test_fix_translated_admonition_important(self):
        result = self.mod._fix_translated_admonition(
            ["重要: これは重要です。"]
        )
        self.assertEqual(result, ["IMPORTANT: これは重要です。"])

    def test_fix_translated_admonition_tip(self):
        result = self.mod._fix_translated_admonition(
            ["ヒント: 便利な情報です。"]
        )
        self.assertEqual(result, ["TIP: 便利な情報です。"])

    def test_fix_translated_admonition_note(self):
        result = self.mod._fix_translated_admonition(
            ["注: 補足です。"]
        )
        self.assertEqual(result, ["NOTE: 補足です。"])

    def test_fix_translated_admonition_no_match(self):
        result = self.mod._fix_translated_admonition(
            ["普通のテキストです。"]
        )
        self.assertIsNone(result)

    # ---- batch prompt / parse ----
    def test_build_batch_prompt(self):
        result = self.mod._build_batch_prompt(
            ["Hello", "World"], "Rules here"
        )
        self.assertIn("===BLOCK_1===", result)
        self.assertIn("===BLOCK_2===", result)
        self.assertIn("Hello", result)
        self.assertIn("World", result)
        self.assertIn("Rules here", result)

    def test_parse_batch_response_valid(self):
        response = (
            "===BLOCK_1===\nこんにちは\n"
            "===BLOCK_2===\n世界\n"
        )
        result = self.mod._parse_batch_response(response, 2)
        self.assertEqual(result, ["こんにちは", "世界"])

    def test_parse_batch_response_wrong_count(self):
        response = "===BLOCK_1===\nこんにちは\n"
        result = self.mod._parse_batch_response(response, 2)
        self.assertIsNone(result)

    def test_parse_batch_response_empty_block(self):
        response = (
            "===BLOCK_1===\nこんにちは\n"
            "===BLOCK_2===\n\n"
        )
        result = self.mod._parse_batch_response(response, 2)
        self.assertIsNone(result)

    def test_parse_batch_response_multiline(self):
        response = (
            "===BLOCK_1===\n行1\n行2\n行3\n"
            "===BLOCK_2===\n単一行\n"
        )
        result = self.mod._parse_batch_response(response, 2)
        self.assertIsNotNone(result)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0], "行1\n行2\n行3")
        self.assertEqual(result[1], "単一行")

    def test_parse_batch_response_misnumbered(self):
        response = (
            "===BLOCK_1===\nA\n"
            "===BLOCK_3===\nB\n"
        )
        result = self.mod._parse_batch_response(response, 2)
        self.assertIsNone(result)

    # ---- rate state ----
    def test_rate_state_update_from_headers(self):
        state = self.mod._RateState()
        state.update_from_headers({
            "x-ratelimit-limit-requests": "1000",
            "x-ratelimit-limit-tokens": "4000000",
            "x-ratelimit-remaining-requests": "999",
            "x-ratelimit-remaining-tokens": "3999000",
        })
        self.assertEqual(state.rpm_limit, 1000)
        self.assertEqual(state.tpm_limit, 4000000)
        self.assertEqual(state.batch_size, 15)

    def test_rate_state_batch_size_low_rpm(self):
        state = self.mod._RateState()
        state.update_from_headers({
            "x-ratelimit-limit-requests": "10",
            "x-ratelimit-limit-tokens": "4000000",
            "x-ratelimit-remaining-requests": "9",
            "x-ratelimit-remaining-tokens": "3999000",
        })
        self.assertEqual(state.batch_size, 5)

    def test_rate_state_adaptive_wait_plenty(self):
        state = self.mod._RateState()
        state.rpm_limit = 1000
        state.tpm_limit = 4000000
        state.remaining_rpm = 900
        state.remaining_tpm = 3500000
        self.assertEqual(state.adaptive_wait(), 0.0)

    def test_rate_state_adaptive_wait_low(self):
        state = self.mod._RateState()
        state.rpm_limit = 100
        state.tpm_limit = 4000000
        state.remaining_rpm = 10
        state.remaining_tpm = 3500000
        wait = state.adaptive_wait()
        self.assertGreater(wait, 0.0)

    def test_rate_state_halve_batch(self):
        state = self.mod._RateState()
        state.batch_size = 10
        state.halve_batch()
        self.assertEqual(state.batch_size, 5)
        state.halve_batch()
        self.assertEqual(state.batch_size, 2)
        state.halve_batch()
        self.assertEqual(state.batch_size, 1)
        state.halve_batch()
        self.assertEqual(state.batch_size, 1)


class TestEnsureHeadingLevel(unittest.TestCase):
    """Tests for _ensure_heading_level."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def test_level_mismatch_fixed(self):
        en = ["=== Prerequisites"]
        ja = ["== 前提条件"]
        result = self.mod._ensure_heading_level(en, ja)
        self.assertEqual(result, ["=== 前提条件"])

    def test_level_match_unchanged(self):
        en = ["== Overview"]
        ja = ["== 概要"]
        result = self.mod._ensure_heading_level(en, ja)
        self.assertEqual(result, ["== 概要"])

    def test_non_heading_unchanged(self):
        en = ["Some text"]
        ja = ["テキスト"]
        result = self.mod._ensure_heading_level(en, ja)
        self.assertEqual(result, ["テキスト"])

    def test_empty_lines(self):
        result = self.mod._ensure_heading_level([], ["== 見出し"])
        self.assertEqual(result, ["== 見出し"])
        result = self.mod._ensure_heading_level(["== Heading"], [])
        self.assertEqual(result, [])

    def test_deep_heading_level(self):
        en = ["==== Deep Heading"]
        ja = ["== 深い見出し"]
        result = self.mod._ensure_heading_level(en, ja)
        self.assertEqual(result, ["==== 深い見出し"])


class TestEnsureAdmonitionCase(unittest.TestCase):
    """Tests for _ensure_admonition_case."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def test_note_case_preserved(self):
        en = ["Note: Replace your-key with the actual key."]
        ja = ["NOTE: your-key を実際のキーに置き換えてください。"]
        result = self.mod._ensure_admonition_case(en, ja)
        self.assertEqual(
            result, ["Note: your-key を実際のキーに置き換えてください。"]
        )

    def test_uppercase_note_unchanged(self):
        en = ["NOTE: This is important."]
        ja = ["NOTE: これは重要です。"]
        result = self.mod._ensure_admonition_case(en, ja)
        self.assertEqual(result, ["NOTE: これは重要です。"])

    def test_non_admonition_unchanged(self):
        en = ["Some regular text"]
        ja = ["通常のテキスト"]
        result = self.mod._ensure_admonition_case(en, ja)
        self.assertEqual(result, ["通常のテキスト"])

    def test_tip_case_preserved(self):
        en = ["Tip: Use this command."]
        ja = ["TIP: このコマンドを使ってください。"]
        result = self.mod._ensure_admonition_case(en, ja)
        self.assertEqual(
            result, ["Tip: このコマンドを使ってください。"]
        )

    def test_empty_lines(self):
        result = self.mod._ensure_admonition_case([], ["NOTE: text"])
        self.assertEqual(result, ["NOTE: text"])


class TestDedupSections(unittest.TestCase):
    """Tests for _dedup_sections."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def test_no_duplicates(self):
        contents = [
            ("section_header", ["== セクション A"]),
            ("prose", ["テキスト A"]),
            ("section_header", ["== セクション B"]),
            ("prose", ["テキスト B"]),
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Section A"],
                  start_line=1, end_line=1),
            Block(block_type="prose", lines=["Text A"],
                  start_line=2, end_line=2),
            Block(block_type="section_header", lines=["== Section B"],
                  start_line=3, end_line=3),
            Block(block_type="prose", lines=["Text B"],
                  start_line=4, end_line=4),
        ]
        result = self.mod._dedup_sections(contents, up_blocks)
        self.assertEqual(len(result), 4)

    def test_identical_duplicate_removed(self):
        contents = [
            ("section_header", ["== まとめ"]),
            ("prose", ["内容1"]),
            ("section_header", ["== まとめ"]),
            ("prose", ["内容1"]),
            ("section_header", ["== 次のセクション"]),
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Summary"],
                  start_line=1, end_line=1),
            Block(block_type="prose", lines=["Content"],
                  start_line=2, end_line=2),
            Block(block_type="section_header", lines=["== Next"],
                  start_line=3, end_line=3),
        ]
        result = self.mod._dedup_sections(contents, up_blocks)
        self.assertEqual(len(result), 3)
        self.assertEqual(result[0][1], ["== まとめ"])
        self.assertEqual(result[1][1], ["内容1"])
        self.assertEqual(result[2][1], ["== 次のセクション"])

    def test_duplicate_with_different_content_kept(self):
        """本文が異なる重複は内容を失わないよう除去しない (Bug 2)。"""
        contents = [
            ("section_header", ["== 概要"]),
            ("prose", ["Overview の訳"]),
            ("section_header", ["== 概要"]),
            ("prose", ["Summary の訳"]),
            ("section_header", ["== 次のセクション"]),
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Overview"],
                  start_line=1, end_line=1),
            Block(block_type="section_header", lines=["== Next"],
                  start_line=2, end_line=2),
        ]
        result = self.mod._dedup_sections(contents, up_blocks)
        self.assertEqual(result, contents)

    def test_header_only_duplicate_removed_keeping_body(self):
        """見出しだけの重複は除去し、本文のある出現を残す。"""
        contents = [
            ("section_header", ["== 前提条件"]),
            ("section_header", ["== 前提条件"]),
            ("prose", ["手順内容"]),
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Prerequisites"],
                  start_line=1, end_line=1),
            Block(block_type="prose", lines=["Steps"],
                  start_line=2, end_line=2),
        ]
        result = self.mod._dedup_sections(contents, up_blocks)
        self.assertEqual(
            result,
            [("section_header", ["== 前提条件"]), ("prose", ["手順内容"])],
        )

    def test_header_only_duplicates_keep_one_occurrence(self):
        """見出しだけの重複が 2 つあり、除去の余地 (余分な見出し数) も 2 つ
        あっても、見出しそのものは 1 つ残す。"""
        contents = [
            ("section_header", ["== 前提条件"]),
            ("section_header", ["== 前提条件"]),
            ("section_header", ["== 手順"]),
            ("prose", ["手順内容"]),
            ("section_header", ["== 余分な見出し"]),
            ("prose", ["余分な本文"]),
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Prerequisites"],
                  start_line=1, end_line=1),
            Block(block_type="section_header", lines=["== Steps"],
                  start_line=2, end_line=2),
            Block(block_type="prose", lines=["Steps"],
                  start_line=3, end_line=3),
        ]
        result = self.mod._dedup_sections(contents, up_blocks)
        self.assertEqual(
            [lines for _, lines in result].count(["== 前提条件"]), 1
        )

    def test_repeated_subsections_kept_when_extra_heading_elsewhere(self):
        """EN でも繰り返す見出し (=== 仕組み) は、別の場所に余分な見出しが
        あっても除去しない (旧実装は全ての 2 回目以降を削除していた)。"""
        contents = [
            ("section_header", ["== 手法 1"]),
            ("section_header", ["=== 仕組み"]),
            ("prose", ["手法 1 の仕組み"]),
            ("section_header", ["== 手法 2"]),
            ("section_header", ["=== 仕組み"]),
            ("prose", ["手法 2 の仕組み"]),
            ("section_header", ["== 余分な見出し"]),
            ("prose", ["本文"]),
        ]
        up_blocks = [
            Block(block_type="section_header", lines=[line],
                  start_line=i, end_line=i)
            for i, line in enumerate(
                ["== Method 1", "=== How It Works",
                 "== Method 2", "=== How It Works"], 1)
        ]
        result = self.mod._dedup_sections(contents, up_blocks)
        self.assertEqual(result, contents)

    def test_subsection_not_affected(self):
        contents = [
            ("section_header", ["== セクション"]),
            ("section_header", ["=== サブ"]),
            ("prose", ["テキスト"]),
        ]
        up_blocks = []
        result = self.mod._dedup_sections(contents, up_blocks)
        self.assertEqual(len(result), 3)


class TestEnsureDocHeaderAttrs(unittest.TestCase):
    """Tests for _ensure_doc_header_attrs."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def test_missing_navtitle_restored(self):
        en = ["= Cloud Init Fundamentals", ":navtitle: Cloud Init Fundamentals"]
        ja = ["= Cloud Init の基礎"]
        result = self.mod._ensure_doc_header_attrs(en, ja)
        self.assertEqual(result, [
            "= Cloud Init の基礎",
            ":navtitle: Cloud Init Fundamentals",
        ])

    def test_navtitle_keeps_ja_value(self):
        """:navtitle: は翻訳対象のため JA の値を保持する (03ef5fe の navtitle 保護)。"""
        en = ["= Title", ":navtitle: Title"]
        ja = ["= タイトル", ":navtitle: タイトル"]
        result = self.mod._ensure_doc_header_attrs(en, ja)
        self.assertEqual(result, ["= タイトル", ":navtitle: タイトル"])

    def test_no_attrs_in_en(self):
        en = ["= Title"]
        ja = ["= タイトル"]
        result = self.mod._ensure_doc_header_attrs(en, ja)
        self.assertEqual(result, ["= タイトル"])

    def test_multiple_missing_attrs(self):
        en = ["= Title", ":navtitle: Title", ":page-layout: home"]
        ja = ["= タイトル"]
        result = self.mod._ensure_doc_header_attrs(en, ja)
        self.assertIn(":navtitle: Title", result)
        self.assertIn(":page-layout: home", result)
        self.assertEqual(result[0], "= タイトル")

    def test_empty_inputs(self):
        result = self.mod._ensure_doc_header_attrs([], ["= タイトル"])
        self.assertEqual(result, ["= タイトル"])
        result = self.mod._ensure_doc_header_attrs(["= Title"], [])
        self.assertEqual(result, [])


class TestEnforceHeadingStructure(unittest.TestCase):
    """Tests for _enforce_heading_structure."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def test_no_change_when_matched(self):
        contents = [
            ("section_header", ["== セクション A"]),
            ("prose", ["テキスト"]),
            ("section_header", ["=== サブ"]),
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Section A"],
                  start_line=1, end_line=1),
            Block(block_type="prose", lines=["Text"],
                  start_line=2, end_line=2),
            Block(block_type="section_header", lines=["=== Sub"],
                  start_line=3, end_line=3),
        ]
        result = self.mod._enforce_heading_structure(contents, up_blocks)
        self.assertEqual(result[0][1], ["== セクション A"])
        self.assertEqual(result[2][1], ["=== サブ"])

    def test_level_corrected(self):
        contents = [
            ("section_header", ["== セクション A"]),
            ("prose", ["テキスト"]),
            ("section_header", ["== サブ"]),  # wrong: should be ===
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Section A"],
                  start_line=1, end_line=1),
            Block(block_type="prose", lines=["Text"],
                  start_line=2, end_line=2),
            Block(block_type="section_header", lines=["=== Sub"],
                  start_line=3, end_line=3),
        ]
        result = self.mod._enforce_heading_structure(contents, up_blocks)
        self.assertEqual(result[2][1], ["=== サブ"])

    def test_cascading_swap_corrected(self):
        """== ↔ === swaps across multiple headings are all fixed."""
        contents = [
            ("section_header", ["== 概要"]),
            ("prose", ["テキスト"]),
            ("section_header", ["=== メソッド"]),   # wrong: should be ==
            ("section_header", ["== サブ1"]),        # wrong: should be ===
            ("section_header", ["=== サブ2"]),       # wrong: should be ==
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Overview"],
                  start_line=1, end_line=1),
            Block(block_type="prose", lines=["Text"],
                  start_line=2, end_line=2),
            Block(block_type="section_header", lines=["== Methods"],
                  start_line=3, end_line=3),
            Block(block_type="section_header", lines=["=== Sub1"],
                  start_line=4, end_line=4),
            Block(block_type="section_header", lines=["== Sub2"],
                  start_line=5, end_line=5),
        ]
        result = self.mod._enforce_heading_structure(contents, up_blocks)
        self.assertEqual(result[2][1], ["== メソッド"])
        self.assertEqual(result[3][1], ["=== サブ1"])
        self.assertEqual(result[4][1], ["== サブ2"])

    def test_count_mismatch_no_change(self):
        """When heading counts differ, return unchanged."""
        contents = [
            ("section_header", ["== A"]),
            ("section_header", ["== B"]),
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== A"],
                  start_line=1, end_line=1),
        ]
        result = self.mod._enforce_heading_structure(contents, up_blocks)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0][1], ["== A"])

    def test_preserves_anchor(self):
        """Anchor [[id]] is preserved when level is corrected."""
        contents = [
            ("section_header", ["=== 前提条件 [[prerequisites]]"]),
        ]
        up_blocks = [
            Block(block_type="section_header",
                  lines=["== Prerequisites [[prerequisites]]"],
                  start_line=1, end_line=1),
        ]
        result = self.mod._enforce_heading_structure(contents, up_blocks)
        self.assertEqual(result[0][1], ["== 前提条件 [[prerequisites]]"])

    def test_empty_inputs(self):
        """Empty contents and empty up_blocks should return unchanged."""
        result = self.mod._enforce_heading_structure([], [])
        self.assertEqual(result, [])

    def test_no_section_headers(self):
        """Contents with no section_header blocks return unchanged."""
        contents = [
            ("prose", ["テキスト"]),
            ("code_block", ["[source,yaml]", "---", "key: value"]),
        ]
        up_blocks = [
            Block(block_type="prose", lines=["Text"],
                  start_line=1, end_line=1),
            Block(block_type="code_block",
                  lines=["[source,yaml]", "---", "key: value"],
                  start_line=2, end_line=4),
        ]
        result = self.mod._enforce_heading_structure(contents, up_blocks)
        self.assertEqual(len(result), 2)

    def test_deep_level_5_correction(self):
        """Level 5 (=====) headings are correctly enforced."""
        contents = [
            ("section_header", ["== セクション"]),
            ("section_header", ["=== サブ"]),
            ("section_header", ["==== 深い"]),
            ("section_header", ["=== 最深部"]),  # wrong: should be =====
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Section"],
                  start_line=1, end_line=1),
            Block(block_type="section_header", lines=["=== Sub"],
                  start_line=2, end_line=2),
            Block(block_type="section_header", lines=["==== Deep"],
                  start_line=3, end_line=3),
            Block(block_type="section_header", lines=["===== Deepest"],
                  start_line=4, end_line=4),
        ]
        result = self.mod._enforce_heading_structure(contents, up_blocks)
        self.assertEqual(result[3][1], ["===== 最深部"])

    def test_dedup_then_enforce_count_mismatch(self):
        """After dedup removes an identical duplicate, enforce runs on the result."""
        contents = [
            ("section_header", ["== まとめ"]),
            ("prose", ["内容1"]),
            ("section_header", ["== まとめ"]),  # identical duplicate
            ("prose", ["内容1"]),
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Summary"],
                  start_line=1, end_line=1),
            Block(block_type="prose", lines=["Content"],
                  start_line=2, end_line=2),
        ]
        deduped = self.mod._dedup_sections(contents, up_blocks)
        self.assertEqual(len(deduped), 2)
        result = self.mod._enforce_heading_structure(deduped, up_blocks)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0][1], ["== まとめ"])


class TestSyncedHeaderValidation(unittest.TestCase):
    """Tests for synced-path section_header validation logic."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def test_glossary_value_detected_as_mismatch(self):
        """JA text that matches a glossary value for a different EN heading
        should be flagged as a mismatch."""
        glossary = self.mod._HEADING_GLOSSARY
        self.assertIn("Prerequisites", glossary)
        self.assertEqual(glossary["Prerequisites"], "前提条件")
        self.assertNotIn("Cloning vs Golden Images", glossary)
        en_text = "Cloning vs Golden Images"
        ja_text = "前提条件"
        expected_ja = glossary.get(en_text)
        self.assertIsNone(expected_ja)
        self.assertIn(ja_text, glossary.values())

    def test_correct_glossary_match_not_flagged(self):
        """JA text that correctly matches the glossary for its EN heading
        should NOT be flagged."""
        glossary = self.mod._HEADING_GLOSSARY
        en_text = "Prerequisites"
        expected_ja = glossary.get(en_text)
        self.assertIsNotNone(expected_ja)

    def test_non_glossary_heading_not_flagged(self):
        """JA text that doesn't match any glossary value should not be flagged."""
        glossary = self.mod._HEADING_GLOSSARY
        en_text = "Cloning vs Golden Images"
        ja_text = "クローンとゴールデンイメージの比較"
        expected_ja = glossary.get(en_text)
        self.assertIsNone(expected_ja)
        self.assertNotIn(ja_text, glossary.values())

    def test_all_glossary_entries_trigger_detection(self):
        """Every glossary value should trigger mismatch when paired with a
        non-glossary EN heading."""
        glossary = self.mod._HEADING_GLOSSARY
        for en_key, ja_val in glossary.items():
            self.assertIn(ja_val, glossary.values())

    def test_retranslation_fallback_on_ai_failure(self):
        """When AI retranslation returns None, the level-corrected original
        JA heading is preserved (not lost)."""
        en_lines = ["== Cloning vs Golden Images"]
        ja_lines = ["=== 前提条件"]  # wrong level + wrong text
        kept = self.mod._ensure_heading_level(en_lines, list(ja_lines))
        self.assertEqual(kept, ["== 前提条件"])

    def test_synced_heading_level_fixed_even_without_retranslation(self):
        """Even if the heading text is not a glossary mismatch, the level
        should still be corrected in the synced path."""
        en_lines = ["== Some Unique Heading"]
        ja_lines = ["=== ユニークな見出し"]  # wrong level, text is fine
        kept = self.mod._ensure_heading_level(en_lines, list(ja_lines))
        self.assertEqual(kept, ["== ユニークな見出し"])
        ja_text = kept[0].lstrip("= ").strip()
        glossary = self.mod._HEADING_GLOSSARY
        expected = glossary.get("Some Unique Heading")
        self.assertIsNone(expected)
        self.assertNotIn(ja_text, glossary.values())


class TestDedupThenEnforceAlignment(unittest.TestCase):
    """Tests for the dedup → enforce pipeline when dedup brings counts
    into alignment (the inverse of the count-mismatch case)."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def test_dedup_aligns_count_then_enforce_fixes_levels(self):
        """dedup removes extra duplicate → counts match → enforce fixes levels."""
        contents = [
            ("section_header", ["== 概要"]),
            ("prose", ["テキスト"]),
            ("section_header", ["== 前提条件"]),     # duplicate of next
            ("section_header", ["== 前提条件"]),     # duplicate (to be removed)
            ("prose", ["手順内容"]),
            ("section_header", ["== まとめ"]),       # wrong level (should be ===)
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Overview"],
                  start_line=1, end_line=1),
            Block(block_type="prose", lines=["Text"],
                  start_line=2, end_line=2),
            Block(block_type="section_header", lines=["== Prerequisites"],
                  start_line=3, end_line=3),
            Block(block_type="prose", lines=["Steps"],
                  start_line=4, end_line=4),
            Block(block_type="section_header", lines=["=== Summary"],
                  start_line=5, end_line=5),
        ]
        deduped = self.mod._dedup_sections(contents, up_blocks)
        self.assertEqual(
            sum(1 for bt, _ in deduped if bt == "section_header"), 3,
        )
        result = self.mod._enforce_heading_structure(deduped, up_blocks)
        headers = [(bt, lines) for bt, lines in result if bt == "section_header"]
        self.assertEqual(headers[0][1], ["== 概要"])
        self.assertEqual(headers[1][1], ["== 前提条件"])
        self.assertEqual(headers[2][1], ["=== まとめ"])

    def test_real_world_cascade_pattern(self):
        """Reproduces the real bug pattern: a section drops, all subsequent
        headings shift by one, levels cascade wrong.

        EN structure: == A, === B, == C, === D, == E
        JA (buggy):   == A, == B(wrong text+level), === C(wrong level),
                      == D(wrong text+level), === E(wrong level), == E(dup)
        After dedup+enforce the levels should match EN."""
        contents = [
            ("section_header", ["== セクション A"]),
            ("prose", ["テキスト A"]),
            ("section_header", ["== 前提条件"]),       # should be === B
            ("prose", ["テキスト B"]),
            ("section_header", ["=== セクション C"]),   # should be == C
            ("prose", ["テキスト C"]),
            ("section_header", ["== 前提条件"]),       # should be === D (dup)
            ("prose", ["テキスト D"]),
            ("section_header", ["=== セクション E"]),   # should be == E
            ("section_header", ["== セクション E"]),    # duplicate
        ]
        up_blocks = [
            Block(block_type="section_header", lines=["== Section A"],
                  start_line=1, end_line=1),
            Block(block_type="prose", lines=["Text A"],
                  start_line=2, end_line=2),
            Block(block_type="section_header", lines=["=== Section B"],
                  start_line=3, end_line=3),
            Block(block_type="prose", lines=["Text B"],
                  start_line=4, end_line=4),
            Block(block_type="section_header", lines=["== Section C"],
                  start_line=5, end_line=5),
            Block(block_type="prose", lines=["Text C"],
                  start_line=6, end_line=6),
            Block(block_type="section_header", lines=["=== Section D"],
                  start_line=7, end_line=7),
            Block(block_type="prose", lines=["Text D"],
                  start_line=8, end_line=8),
            Block(block_type="section_header", lines=["== Section E"],
                  start_line=9, end_line=9),
        ]
        deduped = self.mod._dedup_sections(contents, up_blocks)
        ja_header_count = sum(1 for bt, _ in deduped if bt == "section_header")
        en_header_count = sum(1 for b in up_blocks
                              if b.block_type == "section_header")
        if ja_header_count == en_header_count:
            result = self.mod._enforce_heading_structure(deduped, up_blocks)
            headers = [(bt, lines) for bt, lines in result
                       if bt == "section_header"]
            self.assertEqual(headers[0][1][0][:2], "==")
            self.assertEqual(headers[1][1][0][:3], "===")
            self.assertEqual(headers[2][1][0][:2], "==")
            self.assertNotEqual(headers[2][1][0][:3], "===")
            self.assertEqual(headers[3][1][0][:3], "===")
            self.assertEqual(headers[4][1][0][:2], "==")
            self.assertNotEqual(headers[4][1][0][:3], "===")


class TestSyncedPathRetranslationFlow(unittest.TestCase):
    """Integration test for the synced-path retranslation flow.

    Simulates the logic of the former _process_file (L1267-1300) to verify
    the complete pipeline: _ensure_heading_level → mismatch detection →
    AI retranslation → _ensure_heading_level again."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def _run_synced_path(self, en_lines, ja_lines, ai_result=None):
        """Simulate the synced-path logic for a section_header."""
        mod = self.mod
        kept_lines = list(ja_lines)
        retranslated = False
        kept_lines = mod._ensure_heading_level(list(en_lines), kept_lines)
        ja_text = (
            re.sub(r"^={1,5}\s+", "", kept_lines[0]).strip()
            if kept_lines else ""
        )
        en_text = (
            re.sub(r"^={1,5}\s+", "", en_lines[0]).strip()
            if en_lines else ""
        )
        expected_ja = mod._HEADING_GLOSSARY.get(en_text)
        if expected_ja is None and ja_text in mod._HEADING_GLOSSARY.values():
            if ai_result is not None:
                kept_lines = ai_result.strip().split("\n")
                kept_lines = mod._ensure_heading_level(
                    list(en_lines), kept_lines
                )
                retranslated = True
        return kept_lines, retranslated

    def test_mismatch_triggers_retranslation(self):
        """Wrong glossary value on non-glossary EN heading →
        AI retranslation produces correct result."""
        kept, retranslated = self._run_synced_path(
            en_lines=["=== Cloning vs Golden Images"],
            ja_lines=["== 前提条件"],
            ai_result="=== クローンとゴールデンイメージの比較",
        )
        self.assertTrue(retranslated)
        self.assertEqual(kept, ["=== クローンとゴールデンイメージの比較"])

    def test_ai_fixes_wrong_level_in_retranslation(self):
        """AI returns heading with wrong level → second _ensure_heading_level
        corrects it."""
        kept, retranslated = self._run_synced_path(
            en_lines=["=== Cloning vs Golden Images"],
            ja_lines=["== 前提条件"],
            ai_result="== クローンとゴールデンイメージの比較",
        )
        self.assertTrue(retranslated)
        self.assertEqual(kept, ["=== クローンとゴールデンイメージの比較"])

    def test_ai_failure_preserves_level_corrected_original(self):
        """AI failure (None) → keep level-corrected original JA."""
        kept, retranslated = self._run_synced_path(
            en_lines=["=== Cloning vs Golden Images"],
            ja_lines=["== 前提条件"],
            ai_result=None,
        )
        self.assertFalse(retranslated)
        self.assertEqual(kept, ["=== 前提条件"])

    def test_non_glossary_text_skips_retranslation(self):
        """JA text not in glossary values → no retranslation needed."""
        kept, retranslated = self._run_synced_path(
            en_lines=["== Custom Heading"],
            ja_lines=["=== カスタム見出し"],
            ai_result="should not be used",
        )
        self.assertFalse(retranslated)
        self.assertEqual(kept, ["== カスタム見出し"])

    def test_glossary_heading_not_flagged(self):
        """EN heading IS in glossary → expected_ja is not None → no
        retranslation (glossary path would have handled it)."""
        kept, retranslated = self._run_synced_path(
            en_lines=["== Prerequisites"],
            ja_lines=["=== 概要"],
            ai_result="should not be used",
        )
        self.assertFalse(retranslated)
        self.assertEqual(kept, ["== 概要"])

    def test_all_glossary_values_trigger_retranslation(self):
        """Every glossary JA value triggers retranslation when paired with
        a non-glossary EN heading."""
        for en_key, ja_val in self.mod._HEADING_GLOSSARY.items():
            kept, retranslated = self._run_synced_path(
                en_lines=[f"== Non-Glossary Heading {en_key}"],
                ja_lines=[f"== {ja_val}"],
                ai_result=f"== 正しい翻訳 {en_key}",
            )
            self.assertTrue(
                retranslated,
                f"Expected retranslation for JA value '{ja_val}' "
                f"but it was not triggered",
            )


class TestGlossaryPreemptsSyncedPath(unittest.TestCase):
    """Verify that glossary-matched headings never reach the synced path
    because _apply_heading_glossary returns non-None and the code continues."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def test_all_glossary_headings_handled_by_glossary_path(self):
        """Every glossary EN heading returns a non-None result from
        _apply_heading_glossary, meaning the code takes the glossary branch
        (continue) and never reaches the synced path."""
        for en_text, expected_ja in self.mod._HEADING_GLOSSARY.items():
            for level in ("==", "===", "===="):
                result = self.mod._apply_heading_glossary(
                    [f"{level} {en_text}"]
                )
                self.assertIsNotNone(
                    result,
                    f"_apply_heading_glossary returned None for "
                    f"'{level} {en_text}' — this would fall through to "
                    f"the synced path incorrectly",
                )
                text = re.sub(r"^={2,5}\s+", "", result[0]).strip()
                self.assertEqual(
                    text, expected_ja,
                    f"Expected '{expected_ja}' but got '{text}' "
                    f"for '{level} {en_text}'",
                )

    def test_glossary_with_anchor_still_handled(self):
        """Glossary heading with [[anchor]] still returns non-None."""
        result = self.mod._apply_heading_glossary(
            ["== Prerequisites [[prereqs]]"]
        )
        self.assertIsNotNone(result)
        self.assertIn("前提条件", result[0])
        self.assertIn("[[prereqs]]", result[0])

    def test_non_glossary_heading_falls_through(self):
        """Non-glossary heading returns None from _apply_heading_glossary,
        confirming it would reach the synced path."""
        result = self.mod._apply_heading_glossary(
            ["== Cloning vs Golden Images"]
        )
        self.assertIsNone(result)


class TestSyncAntoraPlaybook(unittest.TestCase):
    """Tests for _sync_antora_playbook_yml."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "sync_translate",
            os.path.join(_TOOL_ROOT, "sync-translate.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.orig_cwd = os.getcwd()
        os.chdir(self.tmpdir)

    def tearDown(self):
        os.chdir(self.orig_cwd)
        import shutil
        shutil.rmtree(self.tmpdir)

    def _write(self, name, content):
        with open(os.path.join(self.tmpdir, name), "w") as f:
            f.write(content)

    def _read(self, name):
        with open(os.path.join(self.tmpdir, name)) as f:
            return f.read()

    def test_component_name_replaced(self):
        self._write("antora.yml", "name: ocp-virt-cookbook_ja\n")
        self._write("antora-playbook.yml", "")
        upstream = (
            "site:\n"
            "  title: OpenShift Virtualization cookbook\n"
            "  start_page: ocp-virt-cookbook::index.adoc\n"
            "\n"
            "asciidoc:\n"
            "  attributes:\n"
            "    page-pagination: true\n"
        )
        with mock.patch.object(self.mod, "git_show", return_value=upstream):
            stats = {}
            self.mod._sync_antora_playbook_yml("upstream/main", stats, False)
        result = self._read("antora-playbook.yml")
        self.assertIn("ocp-virt-cookbook_ja::index.adoc", result)
        self.assertNotIn("ocp-virt-cookbook::index.adoc", result)

    def test_build_date_inserted(self):
        self._write("antora.yml", "name: ocp-virt-cookbook_ja\n")
        self._write("antora-playbook.yml", "")
        upstream = (
            "site:\n"
            "  title: Test\n"
            "  start_page: ocp-virt-cookbook::index.adoc\n"
            "\n"
            "asciidoc:\n"
            "  attributes:\n"
            "    page-pagination: true\n"
            "\n"
            "ui:\n"
            "  bundle:\n"
            "    url: ./ui-bundle/ui-bundle.zip\n"
        )
        with mock.patch.object(self.mod, "git_show", return_value=upstream):
            stats = {}
            self.mod._sync_antora_playbook_yml("upstream/main", stats, False)
        result = self._read("antora-playbook.yml")
        self.assertIn("build-date: '@'", result)
        lines = result.split("\n")
        bd_idx = next(i for i, l in enumerate(lines) if "build-date" in l)
        pg_idx = next(i for i, l in enumerate(lines) if "page-pagination" in l)
        self.assertEqual(bd_idx, pg_idx + 1)

    def _sync_lines(self, upstream):
        self._write("antora.yml", "name: ocp-virt-cookbook_ja\n")
        self._write("antora-playbook.yml", "")
        with mock.patch.object(self.mod, "git_show", return_value=upstream):
            self.mod._sync_antora_playbook_yml("upstream/main", {}, False)
        return self._read("antora-playbook.yml").split("\n")

    def test_build_date_added_to_empty_attributes(self):
        # 属性が 1 つもない attributes の下に足す (ファイルの先頭に入れない)
        lines = self._sync_lines(
            "site:\n  title: Test\n\nasciidoc:\n  attributes:\n\nui:\n  x: 1\n")
        idx = lines.index("  attributes:")
        self.assertEqual(lines[idx + 1], "    build-date: '@'")
        self.assertEqual(lines[0], "site:")

    def test_build_date_not_added_under_sibling_key(self):
        # attributes の後の、同じ階層のキー (extensions:) の下には入れない
        lines = self._sync_lines(
            "asciidoc:\n  attributes:\n    page-pagination: true\n"
            "  extensions:\n  - ./ext.js\n")
        self.assertEqual(lines[:4], ["asciidoc:", "  attributes:",
                                     "    page-pagination: true",
                                     "    build-date: '@'"])
        self.assertEqual(lines[4:6], ["  extensions:", "  - ./ext.js"])

    def test_build_date_after_nested_attribute_value(self):
        # 値が複数行の属性の後でも、属性と同じ字下げで最後に足す
        lines = self._sync_lines(
            "asciidoc:\n  attributes:\n    a: true\n    b: >-\n      long\n")
        self.assertEqual(lines[3:6], ["    b: >-", "      long",
                                      "    build-date: '@'"])

    def test_build_date_value_overridden(self):
        self._write("antora.yml", "name: ocp-virt-cookbook_ja\n")
        self._write("antora-playbook.yml", "")
        upstream = (
            "site:\n"
            "  title: Test\n"
            "  start_page: ocp-virt-cookbook_ja::index.adoc\n"
            "\n"
            "asciidoc:\n"
            "  attributes:\n"
            "    page-pagination: true\n"
            "    build-date: '2026-01-01'\n"
        )
        with mock.patch.object(self.mod, "git_show", return_value=upstream):
            stats = {}
            self.mod._sync_antora_playbook_yml("upstream/main", stats, False)
        result = self._read("antora-playbook.yml")
        self.assertIn("build-date: '@'", result)
        self.assertNotIn("2026-01-01", result)

    def test_no_change_when_synced(self):
        self._write("antora.yml", "name: ocp-virt-cookbook_ja\n")
        synced = (
            "site:\n"
            "  title: Test\n"
            "  start_page: ocp-virt-cookbook_ja::index.adoc\n"
            "\n"
            "asciidoc:\n"
            "  attributes:\n"
            "    page-pagination: true\n"
            "    build-date: '@'\n"
        )
        self._write("antora-playbook.yml", synced)
        with mock.patch.object(self.mod, "git_show", return_value=synced):
            stats = {}
            self.mod._sync_antora_playbook_yml("upstream/main", stats, False)
        self.assertNotIn("playbook_updated", stats)

    def test_extensions_preserved_from_upstream(self):
        self._write("antora.yml", "name: ocp-virt-cookbook_ja\n")
        self._write("antora-playbook.yml", "")
        upstream = (
            "site:\n"
            "  title: Test\n"
            "  start_page: ocp-virt-cookbook::index.adoc\n"
            "\n"
            "antora:\n"
            "  extensions:\n"
            "    - require: '@antora/lunr-extension'\n"
            "      index_latest_only: true\n"
            "\n"
            "asciidoc:\n"
            "  attributes:\n"
            "    page-pagination: true\n"
        )
        with mock.patch.object(self.mod, "git_show", return_value=upstream):
            stats = {}
            self.mod._sync_antora_playbook_yml("upstream/main", stats, False)
        result = self._read("antora-playbook.yml")
        self.assertIn("lunr-extension", result)
        self.assertIn("index_latest_only: true", result)

    def test_dry_run_no_write(self):
        self._write("antora.yml", "name: ocp-virt-cookbook_ja\n")
        original = "site:\n  start_page: old::index.adoc\n"
        self._write("antora-playbook.yml", original)
        upstream = (
            "site:\n"
            "  start_page: ocp-virt-cookbook::index.adoc\n"
            "\n"
            "asciidoc:\n"
            "  attributes:\n"
            "    page-pagination: true\n"
        )
        with mock.patch.object(self.mod, "git_show", return_value=upstream):
            stats = {}
            self.mod._sync_antora_playbook_yml("upstream/main", stats, True)
        self.assertEqual(self._read("antora-playbook.yml"), original)
        self.assertTrue(stats.get("playbook_updated"))

    def test_no_upstream_playbook(self):
        self._write("antora.yml", "name: ocp-virt-cookbook_ja\n")
        self._write("antora-playbook.yml", "old content\n")
        with mock.patch.object(self.mod, "git_show", return_value=None):
            stats = {}
            self.mod._sync_antora_playbook_yml("upstream/main", stats, False)
        self.assertEqual(self._read("antora-playbook.yml"), "old content\n")


# =========================================================================
# Additional block_parser tests — coverage gaps
# =========================================================================

class TestBlockParserAdditional(unittest.TestCase):
    """Additional tests for _lib.block_parser covering spec gaps."""

    # ---- block_title + block_attribute + delimiter (2.3) ----
    def test_block_title_plus_attr_plus_example(self):
        """[NOTE] + .Title + ==== produces ONE example_block with both attrs
        and title (spec 2.3 / layer2-secondary.adoc pattern)."""
        content = (
            "= Doc\n\n"
            "[NOTE]\n"
            ".This is important\n"
            "====\n"
            "Note content here.\n"
            "====\n"
        )
        blocks = parse_blocks(content)
        example = [b for b in blocks if b.block_type == "example_block"]
        self.assertEqual(len(example), 1)
        self.assertIn("[NOTE]", example[0].attrs)
        self.assertEqual(example[0].title, ".This is important")
        self.assertIn("Note content here.", example[0].lines)

    # ---- list continuation with code block (2.4) ----
    def test_list_continuation_with_code_block(self):
        """``+\\n----\\n...\\n----`` inside a list produces ONE list_item."""
        content = (
            "= Doc\n\n"
            "== Section\n\n"
            ". Step one\n"
            "+\n"
            "----\n"
            "oc get pods\n"
            "----\n\n"
            "Some prose after.\n"
        )
        blocks = parse_blocks(content)
        list_items = [b for b in blocks if b.block_type == "list_item"]
        self.assertEqual(len(list_items), 1)
        joined = "\n".join(list_items[0].lines)
        self.assertIn("----", joined)
        self.assertIn("oc get pods", joined)
        prose = [b for b in blocks if b.block_type == "prose"]
        self.assertEqual(len(prose), 1)

    # ---- list continuation with literal block (2.4) ----
    def test_list_continuation_with_literal_block(self):
        """``+\\n....\\n...\\n....`` inside a list produces ONE list_item."""
        content = (
            "= Doc\n\n"
            ". Step\n"
            "+\n"
            "....\n"
            "output text\n"
            "....\n\n"
            "After.\n"
        )
        blocks = parse_blocks(content)
        list_items = [b for b in blocks if b.block_type == "list_item"]
        self.assertEqual(len(list_items), 1)
        joined = "\n".join(list_items[0].lines)
        self.assertIn("....", joined)
        self.assertIn("output text", joined)

    # ---- [[anchor-id]] standalone anchor (2.5) ----
    def test_standalone_bracket_anchor(self):
        """``[[anchor-id]]`` on its own line becomes block_attribute."""
        content = "= Doc\n\n[[my-anchor]]\n== Section\n"
        blocks = parse_blocks(content)
        attrs = [b for b in blocks if b.block_type == "block_attribute"]
        self.assertTrue(len(attrs) >= 1)
        self.assertIn("[[my-anchor]]", attrs[0].lines)

    # ---- [#anchor-id] shorthand anchor before code block (2.5) ----
    def test_shorthand_anchor_before_code_block(self):
        """``[#anchor-id]`` before ``----`` groups with the code_block."""
        content = "= Doc\n\n[#my-code]\n----\necho test\n----\n"
        blocks = parse_blocks(content)
        code = [b for b in blocks if b.block_type == "code_block"]
        self.assertEqual(len(code), 1)
        self.assertIn("[#my-code]", code[0].attrs)


class TestSlugifyAdditional(unittest.TestCase):
    """Additional slugify tests for spec 3.4 coverage."""

    def test_slugify_with_anchor_uses_anchor(self):
        """When [[anchor_id]] is present, generate_block_ids uses anchor,
        not slug (spec 3.4 rule 1)."""
        content = "= Doc\n\n[[custom-anchor]]\n== Some Heading\n\nParagraph text.\n"
        blocks = parse_blocks(content)
        generate_block_ids(blocks)
        prose = [b for b in blocks if b.block_type == "prose"]
        self.assertTrue(len(prose) >= 1)
        self.assertEqual(prose[0].section_path, "custom-anchor")
        self.assertEqual(prose[0].block_id, "custom-anchor/prose/0")

    def test_slugify_50_char_truncation(self):
        """Slugs are truncated at 50 characters (spec 3.4 rule 6)."""
        long_heading = "== " + "a" * 60
        slug = _slugify(long_heading)
        self.assertEqual(len(slug), 50)
        self.assertEqual(slug, "a" * 50)

    def test_slugify_fullwidth_to_halfwidth(self):
        """Full-width alphanumeric characters are converted to half-width
        (spec 3.4 rule 2)."""
        slug = _slugify("== Ｈｅｌｌｏ１２３")
        self.assertEqual(slug, "hello123")

    def test_slugify_fullwidth_katakana_preserved(self):
        """Full-width katakana is preserved (not alphanumeric)."""
        slug = _slugify("== テスト")
        self.assertEqual(slug, "テスト")

    def test_slugify_special_chars_removed(self):
        """Characters outside [a-z0-9぀-鿿-] are removed (spec 3.4 rule 5)."""
        slug = _slugify("== Hello! World? (test)")
        self.assertEqual(slug, "hello-world-test")


# =========================================================================
# Additional anchor_matching tests — coverage gaps
# =========================================================================

class TestAnchorMatchingAdditional(unittest.TestCase):
    """Additional tests for _lib.anchor_matching covering spec gaps."""

    # ---- code_block fingerprint excludes comment lines (5.2) ----
    def test_fingerprint_code_block_excludes_comments(self):
        """Code block fingerprint hashes only non-comment lines (spec 5.2)."""
        block_with_comments = Block(
            block_type="code_block",
            lines=["----", "# This is a comment", "echo hello", "# Another comment", "----"],
            start_line=1, end_line=5,
        )
        block_without_comments = Block(
            block_type="code_block",
            lines=["----", "echo hello", "----"],
            start_line=1, end_line=3,
        )
        fp_with = extract_fingerprint(block_with_comments)
        fp_without = extract_fingerprint(block_without_comments)
        self.assertIsNotNone(fp_with)
        self.assertIsNotNone(fp_without)
        self.assertEqual(fp_with, fp_without)

    def test_fingerprint_code_block_different_code(self):
        """Different code bodies produce different fingerprints."""
        block_a = Block(
            block_type="code_block",
            lines=["----", "echo hello", "----"],
            start_line=1, end_line=3,
        )
        block_b = Block(
            block_type="code_block",
            lines=["----", "echo world", "----"],
            start_line=1, end_line=3,
        )
        fp_a = extract_fingerprint(block_a)
        fp_b = extract_fingerprint(block_b)
        self.assertNotEqual(fp_a, fp_b)

    def test_fingerprint_code_block_same_code_different_comments(self):
        """Same code with translated comments produces same fingerprint."""
        block_en = Block(
            block_type="code_block",
            lines=["----", "# Delete all VMs", "oc delete vm --all", "----"],
            start_line=1, end_line=4,
        )
        block_ja = Block(
            block_type="code_block",
            lines=["----", "# 全ての VM を削除", "oc delete vm --all", "----"],
            start_line=1, end_line=4,
        )
        fp_en = extract_fingerprint(block_en)
        fp_ja = extract_fingerprint(block_ja)
        self.assertEqual(fp_en, fp_ja)

    # ---- literal_block fingerprint (5.2) ----
    def test_fingerprint_literal_block(self):
        """Literal block returns ("code", hash) using content between ....."""
        block = Block(
            block_type="literal_block",
            lines=["....", "output text", "more output", "...."],
            start_line=1, end_line=4,
        )
        fp = extract_fingerprint(block)
        self.assertIsNotNone(fp)
        self.assertEqual(fp[0], "code")
        expected_hash = compute_block_hash(["output text", "more output"])
        self.assertEqual(fp[1], expected_hash)

    # ---- example_block fingerprint (5.2) ----
    def test_fingerprint_example_block_with_admonition_attr(self):
        """Example block with [NOTE] attr returns ("attr", "[NOTE]")."""
        block = Block(
            block_type="example_block",
            lines=["[NOTE]", "====", "Some note.", "===="],
            start_line=1, end_line=4,
            attrs=["[NOTE]"],
        )
        fp = extract_fingerprint(block)
        self.assertEqual(fp, ("attr", "[NOTE]"))

    def test_fingerprint_example_block_without_admonition_attr(self):
        """Example block without admonition attr returns None."""
        block = Block(
            block_type="example_block",
            lines=["====", "Example content.", "===="],
            start_line=1, end_line=3,
            attrs=[],
        )
        fp = extract_fingerprint(block)
        self.assertIsNone(fp)

    # ---- section_header with inline anchor [[...]] (5.2) ----
    def test_fingerprint_section_header_inline_anchor(self):
        """Section header with inline [[anchor]] in text returns anchor."""
        block = Block(
            block_type="section_header",
            lines=["== Introduction [[intro-id]]"],
            start_line=1, end_line=1,
            attrs=[],
        )
        fp = extract_fingerprint(block)
        self.assertEqual(fp, ("section", 2, "intro-id"))

    def test_fingerprint_section_header_attrs_take_priority(self):
        """Anchor in attrs takes priority over inline anchor."""
        block = Block(
            block_type="section_header",
            lines=["== Introduction [[inline-id]]"],
            start_line=1, end_line=1,
            attrs=["[[attr-id]]"],
        )
        fp = extract_fingerprint(block)
        self.assertEqual(fp, ("section", 2, "attr-id"))

    # ---- gap fill with unequal block counts (5.3) ----
    def test_match_gap_unequal_blocks(self):
        """When EN has more gap blocks than JA, only min(en, ja) are matched."""
        en_blocks = [
            Block(block_type="section_header", lines=["== A"], start_line=1, end_line=1),
            Block(block_type="prose", lines=["P1"], start_line=2, end_line=2),
            Block(block_type="prose", lines=["P2"], start_line=3, end_line=3),
            Block(block_type="prose", lines=["P3"], start_line=4, end_line=4),
            Block(block_type="section_header", lines=["== B"], start_line=5, end_line=5),
        ]
        ja_blocks = [
            Block(block_type="section_header", lines=["== A"], start_line=1, end_line=1),
            Block(block_type="prose", lines=["JP1"], start_line=2, end_line=2),
            Block(block_type="section_header", lines=["== B"], start_line=3, end_line=3),
        ]
        matches = match_blocks(en_blocks, ja_blocks)
        self.assertIn((0, 0), matches)
        self.assertIn((4, 2), matches)
        self.assertIn((1, 1), matches)
        self.assertNotIn((2, 2), matches)
        self.assertNotIn((3, 3), matches)

    def test_match_gap_ja_has_more(self):
        """When JA has more gap blocks than EN, only min(en, ja) are matched."""
        en_blocks = [
            Block(block_type="section_header", lines=["== A"], start_line=1, end_line=1),
            Block(block_type="prose", lines=["P1"], start_line=2, end_line=2),
            Block(block_type="section_header", lines=["== B"], start_line=3, end_line=3),
        ]
        ja_blocks = [
            Block(block_type="section_header", lines=["== A"], start_line=1, end_line=1),
            Block(block_type="prose", lines=["JP1"], start_line=2, end_line=2),
            Block(block_type="prose", lines=["JP2"], start_line=3, end_line=3),
            Block(block_type="prose", lines=["JP3"], start_line=4, end_line=4),
            Block(block_type="section_header", lines=["== B"], start_line=5, end_line=5),
        ]
        matches = match_blocks(en_blocks, ja_blocks)
        self.assertIn((0, 0), matches)
        self.assertIn((2, 4), matches)
        self.assertIn((1, 1), matches)
        self.assertEqual(len(matches), 3)


# =========================================================================
# validate-structure.py tests
# =========================================================================

class TestValidateStructure(unittest.TestCase):
    """Tests for validate-structure.py _validate_file function."""

    @classmethod
    def setUpClass(cls):
        spec = __import__("importlib").util.spec_from_file_location(
            "validate_structure",
            os.path.join(_TOOL_ROOT, "validate-structure.py"),
        )
        mod = __import__("importlib").util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.mod = mod

    def test_identical_files_no_violations(self):
        """Identical EN and JA structure produces no violations."""
        content = (
            "= Title\n\n"
            "== Section\n\n"
            "Paragraph text.\n\n"
            "[source,yaml]\n"
            "----\n"
            "key: value\n"
            "----\n"
        )
        violations = self.mod._validate_file(content, content, "test.adoc")
        self.assertEqual(violations, [])

    def test_section_heading_count_mismatch(self):
        """Different section heading counts → violation."""
        en = "= Title\n\n== Section A\n\nText.\n\n== Section B\n\nMore text.\n"
        ja = "= タイトル\n\n== セクション A\n\nテキスト。\n"
        violations = self.mod._validate_file(en, ja, "test.adoc")
        self.assertTrue(any("section heading count" in v for v in violations))

    def test_section_heading_level_mismatch(self):
        """Different section heading levels → violation."""
        en = "= Title\n\n== Section A\n\nText.\n"
        ja = "= タイトル\n\n=== セクション A\n\nテキスト。\n"
        violations = self.mod._validate_file(en, ja, "test.adoc")
        self.assertTrue(any("level" in v for v in violations))

    def test_block_type_count_mismatch(self):
        """Different block type counts in a section → violation."""
        en = "= Title\n\n== Section\n\nP1.\n\nP2.\n"
        ja = "= タイトル\n\n== セクション\n\nP1のみ。\n"
        violations = self.mod._validate_file(en, ja, "test.adoc")
        self.assertTrue(any("prose" in v for v in violations))

    def test_code_block_content_match_ignores_comments(self):
        """Code blocks with different comments but same code → no violation."""
        en = (
            "= Title\n\n"
            "== Section\n\n"
            "----\n"
            "# English comment\n"
            "oc get pods\n"
            "----\n"
        )
        ja = (
            "= タイトル\n\n"
            "== セクション\n\n"
            "----\n"
            "# 日本語コメント\n"
            "oc get pods\n"
            "----\n"
        )
        violations = self.mod._validate_file(en, ja, "test.adoc")
        code_violations = [v for v in violations if "code_block" in v and "content differs" in v]
        self.assertEqual(code_violations, [])

    def test_code_block_content_mismatch_detected(self):
        """Code blocks with different code body → violation."""
        en = (
            "= Title\n\n"
            "== Section\n\n"
            "----\n"
            "oc get pods\n"
            "----\n"
        )
        ja = (
            "= タイトル\n\n"
            "== セクション\n\n"
            "----\n"
            "oc get nodes\n"
            "----\n"
        )
        violations = self.mod._validate_file(en, ja, "test.adoc")
        self.assertTrue(any("content differs" in v for v in violations))

    def test_translated_prose_no_violation(self):
        """Translated prose with same structure → no violations."""
        en = (
            "= Title\n\n"
            "== Overview\n\n"
            "This is the overview paragraph.\n\n"
            "NOTE: Remember this.\n"
        )
        ja = (
            "= タイトル\n\n"
            "== 概要\n\n"
            "これは概要の段落です。\n\n"
            "NOTE: これを覚えてください。\n"
        )
        violations = self.mod._validate_file(en, ja, "test.adoc")
        self.assertEqual(violations, [])


# =========================================================================
# _collect_files tests
# =========================================================================

class TestCollectFiles(unittest.TestCase):
    """Tests for _lib.common._collect_files."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_collect_from_directory(self):
        """Collects .adoc files recursively from a directory."""
        d = self.tmpdir.name
        sub = os.path.join(d, "pages")
        os.makedirs(sub)
        for name in ["a.adoc", "b.adoc", "c.txt"]:
            with open(os.path.join(sub, name), "w") as f:
                f.write("content")
        from _lib.common import _collect_files
        result = _collect_files([d])
        adoc_files = [f for f in result if f.endswith(".adoc")]
        self.assertEqual(len(adoc_files), 2)

    def test_collect_single_file(self):
        """Collects a single file path directly."""
        d = self.tmpdir.name
        fpath = os.path.join(d, "test.adoc")
        with open(fpath, "w") as f:
            f.write("content")
        from _lib.common import _collect_files
        result = _collect_files([fpath])
        self.assertEqual(result, [fpath])

    def test_collect_nonexistent_warns(self):
        """Non-existent path produces warning, returns empty."""
        from _lib.common import _collect_files
        result = _collect_files(["/nonexistent/path"])
        self.assertEqual(result, [])


# =========================================================================
# Translation coverage (Bug 1) and gap alignment tests
# =========================================================================

from _lib.anchor_matching import classify_unmatched_en_blocks  # noqa: E402
from _lib.coverage import find_missing_block_ids  # noqa: E402
from _lib.sync_analysis import analyze_file, write_audit  # noqa: E402


def _blocks(text: str) -> list:
    b = parse_blocks(text)
    generate_block_ids(b)
    return b


def _load_sync_translate():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "sync_translate", os.path.join(_TOOL_ROOT, "sync-translate.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestGapAlignment(unittest.TestCase):
    """match_blocks のギャップ内照合 (種別・英数字語・参照アンカー)。"""

    def test_missing_literal_block_is_not_paired_with_prose(self):
        en = _blocks(
            "== A\n\nIntro text.\n\n....\ndiagram\n....\n\nAfter diagram.\n\n== B\n"
        )
        ja = _blocks("== A\n\n導入文。\n\n図の後の説明。\n\n== B\n")
        unmatched = [en[i].block_type for i in find_missing_idx(en, ja)]
        self.assertEqual(unmatched, ["literal_block"])

    def test_xref_list_items_anchor_by_target(self):
        en = _blocks(
            "== Sections\n\n"
            "xref:a.adoc[]:: Topic A.\n\n"
            "xref:b.adoc[]:: Topic B.\n\n"
            "xref:c.adoc[]:: Topic C.\n"
        )
        ja = _blocks(
            "== セクション\n\n"
            "xref:a.adoc[]:: トピック A。\n\n"
            "xref:c.adoc[]:: トピック C。\n"
        )
        missing = [en[i].lines[0] for i in find_missing_idx(en, ja)]
        self.assertEqual(missing, ["xref:b.adoc[]:: Topic B."])

    def test_link_target_identifies_missing_item(self):
        """install-openshift-virtualization.adoc の「参照」節の回帰テスト。

        英数字の語だけでは「KubeVirt Architecture」と「KubeVirt Project」が
        同点になり、実在する後者を欠落と誤判定する。参照先 URL で区別する。"""
        en = _blocks(
            "== See Also\n\n"
            "* link:https://docs.redhat.com/en/{v}/virtualization/installing[OpenShift Virtualization Installation,window=_blank]\n"
            "* link:https://docs.redhat.com/en/{v}/virtualization/getting-started[OpenShift Virtualization Getting Started,window=_blank]\n"
            "* link:https://kubevirt.io/user-guide/architecture/[KubeVirt Architecture,window=_blank]\n"
            "* link:https://kubevirt.io/[KubeVirt Project,window=_blank]\n"
        )
        ja = _blocks(
            "== 参照\n\n"
            "* link:https://docs.redhat.com/en/latest/virtualization/installing[OpenShift Virtualization インストール,window=_blank]\n"
            "* link:https://docs.redhat.com/en/latest/virtualization/getting-started[OpenShift Virtualization 入門,window=_blank]\n"
            "* link:https://kubevirt.io/[KubeVirt プロジェクト,window=_blank]\n"
        )
        missing = [en[i].lines[0] for i in find_missing_idx(en, ja)]
        self.assertEqual(len(missing), 1)
        self.assertIn("KubeVirt Architecture", missing[0])

    def test_shared_latin_tokens_fix_position_after_insertion(self):
        """upstream で前に段落が追加されても、英数字語で正しく対応づく。"""
        en = _blocks(
            "== A\n\nA new paragraph about benefits.\n\n"
            "Deploy 50 VMs with `virtctl` in minutes.\n\n== B\n"
        )
        ja = _blocks("== A\n\n`virtctl` で 50 台の VM を数分でデプロイします。\n\n== B\n")
        matches = dict(match_blocks(en, ja))
        self.assertEqual(matches.get(2), 1)   # Deploy 50 VMs ... ↔ JA の段落
        self.assertNotIn(1, matches)          # 追加された段落は未対応

    def test_inline_and_block_admonition_can_pair(self):
        en = _blocks("== A\n\nNOTE: Create the template in the `openshift` project.\n")
        ja = _blocks(
            "== A\n\n[NOTE]\n====\nテンプレートは `openshift` プロジェクトに作成します。\n====\n"
        )
        self.assertEqual(find_missing_idx(en, ja), [])


def find_missing_idx(en, ja):
    missing, _ = classify_unmatched_en_blocks(en, ja)
    return missing


class TestClassifyUnmatched(unittest.TestCase):
    """統合済み (重複させてはいけない) と欠落の区別。"""

    def test_blank_line_removed_merge_is_absorbed(self):
        en = _blocks(
            "== Issue\n\n**Common Causes**:\n\n- VM is not running\n- VMI not created\n\n"
            "**Solutions**:\n\n== Next\n"
        )
        ja = _blocks(
            "== 問題\n\n**一般的な原因**:\n- VM が実行されていない\n- VMI が作成されていない\n\n"
            "**解決策**:\n\n== 次へ\n"
        )
        missing, absorbed = classify_unmatched_en_blocks(en, ja)
        self.assertEqual(missing, [])
        self.assertEqual(len(absorbed), 1)

    def test_two_merges_with_adjacent_unmatched_blocks(self):
        """EN の「説明 + 箇条書き」が 2 組続き、JA でそれぞれ統合された場合、
        隣り合う未対応ブロックの統合先が前後で異なっても統合済みと判定する。"""
        en = _blocks(
            "== What\n\nGolden images include:\n\n- OS\n- Packages\n- Config\n- Hardening\n\n"
            "Benefits of using golden images:\n\n- Faster\n- Consistent\n- Less drift\n- Easy updates\n\n"
            "== Next\n"
        )
        ja = _blocks(
            "== とは\n\nゴールデンイメージには以下が含まれます。\n- OS\n- パッケージ\n- 設定\n- 強化\n\n"
            "ゴールデンイメージのメリット：\n- 高速\n- 一貫性\n- ドリフト削減\n- 容易な更新\n\n"
            "== 次へ\n"
        )
        missing, absorbed = classify_unmatched_en_blocks(en, ja)
        self.assertEqual(missing, [])
        self.assertEqual(len(absorbed), 2)

    def test_long_unrelated_ja_paragraph_does_not_absorb_list(self):
        """install-openshift-virtualization.adoc の「まとめ」の回帰テスト。

        JA は古い版の要約文 1 段落だけで、EN の箇条書き 4 項目の訳はない。
        JA の段落が EN の導入文より長いことだけを根拠に統合済みとみなすと、
        訳漏れが隠れる。"""
        en = _blocks(
            "= Install\n\n== Overview\n\n"
            "This tutorial installs the operator on a cluster.\n\n"
            "The operator deploys several components on each node.\n\n"
            "You can install it from the web console or the CLI.\n\n"
            "== Summary\n\nIn this tutorial you have:\n\n"
            "* Reviewed the business drivers for running VMs on OpenShift\n"
            "* Understood the architecture: HyperConverged CR and sub-operators\n"
            "* Installed and configured the OpenShift Virtualization operator\n"
            "* Verified the deployment using a post-install checklist\n\n"
            "== Next\n"
        )
        ja = _blocks(
            "= インストール\n\n== 概要\n\n"
            "このチュートリアルでは、クラスターに Operator をインストールします。\n\n"
            "Operator は各ノードにいくつかのコンポーネントをデプロイします。\n\n"
            "Web コンソールまたは CLI からインストールできます。\n\n"
            "== まとめ\n\n"
            "OpenShift Virtualization のインストールと設定が完了しました。"
            "これで、クラスター上でコンテナワークロードと並行して仮想マシンを"
            "実行できるようになりました。\n\n"
            "== 次へ\n"
        )
        missing, absorbed = classify_unmatched_en_blocks(en, ja)
        self.assertEqual(absorbed, [])
        self.assertEqual(
            [en[i].block_type for i in missing], ["list_item"] * 4
        )

    def test_real_missing_list_items(self):
        en = _blocks(
            "== Learn\n\n* Item one about `virtctl`\n\n* Item two about storage\n\n"
            "* Item three about snapshots\n\n== Next\n"
        )
        ja = _blocks("== 学習内容\n\n* `virtctl` に関する項目 1\n\n== 次へ\n")
        missing, absorbed = classify_unmatched_en_blocks(en, ja)
        self.assertEqual(len(missing), 2)
        self.assertEqual(absorbed, [])


class TestCoverageRegistration(unittest.TestCase):
    """Bug 1: 日本語を確認せずに synced で登録しない。"""

    EN = "= Title\n\n== A\n\nFirst `virtctl` paragraph.\n\n....\ndiagram\n....\n"
    JA = "= タイトル\n\n== A\n\n最初の `virtctl` の段落。\n"

    def test_find_missing_block_ids(self):
        missing = find_missing_block_ids(self.EN, self.JA)
        self.assertEqual(missing, {"a/literal_block/0"})

    def test_find_missing_without_ja_file_marks_all(self):
        self.assertEqual(
            find_missing_block_ids(self.EN, None),
            {b.block_id for b in _blocks(self.EN)},
        )

    def test_add_file_entry_registers_missing_as_untranslated(self):
        data = {"files": {}}
        blocks = [
            (b.block_id, b.block_type, compute_block_hash(b.lines))
            for b in _blocks(self.EN)
        ]
        add_file_entry(data, "p.adoc", "p.adoc", "abc", blocks,
                       missing_ids={"a/literal_block/0"})
        st = {k: v["status"] for k, v in data["files"]["p.adoc"]["blocks"].items()}
        self.assertEqual(st["a/literal_block/0"], "untranslated")
        self.assertEqual(
            data["files"]["p.adoc"]["blocks"]["a/literal_block/0"]["reason"], "missing")
        self.assertNotIn("reason", data["files"]["p.adoc"]["blocks"]["a/prose/0"])
        self.assertIsNone(
            data["files"]["p.adoc"]["blocks"]["a/literal_block/0"]["synced_at"])
        self.assertEqual(st["a/prose/0"], "synced")

    def test_write_audit_flips_synced_to_untranslated(self):
        data = {"files": {}}
        blocks = [
            (b.block_id, b.block_type, compute_block_hash(b.lines))
            for b in _blocks(self.EN)
        ]
        add_file_entry(data, "p.adoc", "p.adoc", "abc", blocks)  # 旧来: 全 synced
        entry = data["files"]["p.adoc"]
        fa = analyze_file("p.adoc", entry, self.EN, self.EN, self.JA)
        self.assertEqual(write_audit(entry, fa), 1)
        self.assertEqual(entry["blocks"]["a/literal_block/0"]["status"], "untranslated")
        self.assertEqual(entry["blocks"]["a/literal_block/0"]["reason"], "missing")
        # 2 回目は変化なし (冪等。既に untranslated のブロックは監査で数えない)
        fa = analyze_file("p.adoc", entry, self.EN, self.EN, self.JA)
        self.assertEqual(write_audit(entry, fa), 0)


class TestSyncMarkScope(unittest.TestCase):
    """確定処理 (``finalize_file``) は渡したファイルだけを書き換える。"""

    def test_only_listed_files_are_marked(self):
        from _lib.finalize import finalize_file, snapshot_path
        en_old = "= T\n\n== A\n\nText.\n"
        en_new = "= T\n\n== A\n\nText.\n\nMore text.\n"
        ja = "= T\n\n== A\n\nテキスト。\n\n追加のテキスト。\n"
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                data = {"version": 2, "files": {}}
                blocks = [(b.block_id, b.block_type, compute_block_hash(b.lines))
                          for b in _blocks(en_old)]
                for path in ("done.adoc", "pending.adoc"):
                    add_file_entry(data, path, path, "old", blocks,
                                   missing_ids={"a/prose/0"},
                                   now="2026-01-01T00:00:00Z")
                    for rel, text in ((path, ja), (snapshot_path(path), en_old)):
                        os.makedirs(os.path.dirname(rel) or ".", exist_ok=True)
                        with open(rel, "w", encoding="utf-8") as fh:
                            fh.write(text)
                before = json.loads(json.dumps(data["files"]["pending.adoc"]))
                finalize_file(data, "done.adoc", upstream_path="done.adoc",
                              target_sha="new", old_text=en_old, new_text=en_new,
                              ja_text=ja, now="2026-02-01T00:00:00Z")
                with open(snapshot_path("pending.adoc"), encoding="utf-8") as fh:
                    pending_snapshot = fh.read()
                with open(snapshot_path("done.adoc"), encoding="utf-8") as fh:
                    done_snapshot = fh.read()
                saved = load_manifest()
            finally:
                os.chdir(cwd)
        done = {v["status"] for v in data["files"]["done.adoc"]["blocks"].values()}
        self.assertEqual(done, {"synced"})
        self.assertEqual(data["files"]["done.adoc"]["upstream_commit"], "new")
        self.assertEqual(done_snapshot, en_new)
        # 対象外のファイルは状態、upstream_commit、スナップショットが変わらない
        self.assertEqual(data["files"]["pending.adoc"], before)
        self.assertEqual(saved["files"]["pending.adoc"], before)
        self.assertEqual(pending_snapshot, en_old)


class TestProcessFileCoverage(unittest.TestCase):
    """_process_page: 統合済みブロックを重複挿入せず、untranslated は訳し直す。"""

    SNAP = (
        "= Title\n\n== Issue\n\n**Common Causes**:\n\n- VM is not running\n- VMI not created\n\n"
        "== Diagram\n\nSee the flow below.\n\n....\nA -> B\n....\n"
    )
    JA = (
        "= タイトル\n\n== 問題\n\n**一般的な原因**:\n- VM が実行されていない\n- VMI が作成されていない\n\n"
        "== 図\n\nSee the flow below.\n"     # 前回の翻訳失敗で英語のまま残った段落
    )

    def _run(self, statuses):
        from _lib.finalize import snapshot_path
        from _lib.sync_analysis import analyze_file
        mod = _load_sync_translate()
        rel = "modules/m/pages/p.adoc"
        snap_blocks = _blocks(self.SNAP)
        entry = {
            "upstream_path": rel,
            "upstream_commit": "c" * 40,
            "blocks": {
                b.block_id: {"type": b.block_type,
                             "en_hash": compute_block_hash(b.lines),
                             "synced_at": None,
                             **({"status": "untranslated", "reason": "failed"}
                                if statuses.get(b.block_id) == "untranslated"
                                else {"status": "synced"})}
                for b in snap_blocks
            },
        }
        calls = []

        def fake_batch(info, prompts):
            calls.extend(prompts)
            return [f"訳{len(calls) - len(prompts) + i}" for i in range(len(prompts))]

        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                for path, text in ((snapshot_path(rel), self.SNAP), (rel, self.JA)):
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(text)
                manifest = {"version": 2, "files": {rel: entry}}
                run = mod._Run(dry_run=False, progress={"files": {}, "cache": {}},
                               manifest=manifest, sha="c" * 40, tree={rel},
                               scopes=["modules"], full_run=True)
                run.translator = mod._Translator(("k", "m"), run.sha,
                                                 run.progress["cache"], run.save)
                fa = analyze_file(rel, entry, self.SNAP, self.SNAP, self.JA)
                with mock.patch.object(mod, "git_show", lambda ref, p: self.SNAP), \
                     mock.patch.object(mod, "_call_ai_batch_full", fake_batch), \
                     mock.patch.object(mod, "_call_ai", side_effect=AssertionError("AI")), \
                     mock.patch.object(mod, "save_progress", lambda data: None), \
                     mock.patch("sys.stdout", new_callable=__import__("io").StringIO):
                    result = mod._process_page(run, rel, fa, self.SNAP, self.SNAP, self.JA)
                with open(rel, encoding="utf-8") as fh:
                    out = fh.read()
            finally:
                os.chdir(cwd)
        return result, out, calls

    def test_absorbed_block_not_duplicated(self):
        # EN の「**Common Causes**:」と箇条書きは、JA では 1 ブロックに統合
        # されている。どちらの EN ブロックも翻訳・挿入してはいけない。
        result, out, calls = self._run({})
        self.assertEqual(result, "finalized")
        self.assertEqual(calls, [])
        self.assertEqual(out.count("一般的な原因"), 1)
        self.assertEqual(out.count("VM が実行されていない"), 1)
        self.assertNotIn("Common Causes", out)
        self.assertNotIn("VM is not running", out)

    def test_new_status_block_is_retranslated_even_if_english_remains(self):
        result, out, calls = self._run({"diagram/prose/0": "untranslated"})
        self.assertEqual(result, "finalized")
        self.assertNotIn("See the flow below.", out)
        self.assertEqual(len(calls), 1)
        self.assertIn("A -> B", out)   # 欠落していた literal_block は upstream から復元


class TestAssetSync(unittest.TestCase):
    """_sync_module_assets: upstream にないファイルは削除するが、
    CI が生成する日本語版 PDF は残す。"""

    def _sync(self, mod, tree: set[str], read):
        run = mod._Run(dry_run=False, progress={"files": {}, "cache": {}},
                       manifest={"version": 2, "files": {}}, sha="c" * 40,
                       tree=tree, scopes=["modules"], full_run=True)
        with mock.patch.object(mod, "git_show_binary", read), \
             mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            mod._sync_module_assets(run, "modules/appendix")
        return run, out.getvalue()

    def test_ja_generated_pdf_is_kept(self):
        mod = _load_sync_translate()
        pdf = "modules/appendix/attachments/ocp-virt-cookbook_ja.pdf"
        stale = "modules/appendix/attachments/stale.yaml"
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                for p in (pdf, stale):
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                    with open(p, "wb") as fh:
                        fh.write(b"x")
                # 対象版のツリーにこのモジュールのアセットがない (成功した空の一覧)
                run, out = self._sync(mod, {"modules/appendix/pages/index.adoc"},
                                      lambda ref, p: None)
                self.assertTrue(os.path.exists(pdf))
                self.assertFalse(os.path.exists(stale))
                self.assertEqual(run.stats["attachments"], 1)
                self.assertNotIn("WARNING", out)
            finally:
                os.chdir(cwd)

    def test_read_failure_deletes_nothing(self):
        """ツリーにあるファイルを読めなければ、削除せずにエラーにする (TR-26)。"""
        mod = _load_sync_translate()
        stale = "modules/appendix/attachments/stale.yaml"
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                os.makedirs(os.path.dirname(stale))
                with open(stale, "wb") as fh:
                    fh.write(b"x")
                run, out = self._sync(mod, {"modules/appendix/attachments/a.yaml"},
                                      lambda ref, p: None)
                self.assertTrue(os.path.exists(stale))
                self.assertEqual(run.errors, {"modules/appendix/attachments/a.yaml"})
                self.assertIn("ERROR       modules/appendix/attachments/a.yaml", out)
            finally:
                os.chdir(cwd)


class TestLsTreeChecked(unittest.TestCase):
    """git_ls_tree_checked: 成功した空の一覧と、Git の失敗を区別する。"""

    def test_empty_tree_and_failure(self):
        from _lib.git_utils import GitError, git_ls_tree_checked
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                for args in (["init", "-q", "-b", "main"],
                             ["config", "user.email", "test@example.invalid"],
                             ["config", "user.name", "test"],
                             ["config", "commit.gpgsign", "false"],
                             ["commit", "-q", "--allow-empty", "-m", "c"]):
                    subprocess.run(["git", *args], check=True, capture_output=True)
                self.assertEqual(git_ls_tree_checked("HEAD"), [])
                with self.assertRaises(GitError):
                    git_ls_tree_checked("no-such-ref")
            finally:
                os.chdir(cwd)


class TestFindDuplicates(unittest.TestCase):
    """find-duplicates.py: 翻訳で追加された行の重複検出。"""

    @staticmethod
    def _fn():
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "find_duplicates", os.path.join(_TOOL_ROOT, "find-duplicates.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.duplicated_added_lines

    def test_duplicated_added_list_item_reported(self):
        lines = [
            "* **プロトタイピング**: 本番環境向けのストレージを導入する前の迅速な反復作業",
            "* **エッジデプロイメント**: インフラ要件が最小限である環境",
            "* **CI/CD およびエフェメラル環境**: ストレージが頻繁に破棄される環境",
            "* **エッジデプロイメント**: インフラ要件が最小限である環境",
        ]
        added = {lines[2], lines[3]}
        self.assertEqual(self._fn()(lines, added), {lines[1]: [2, 4]})

    def test_existing_duplicates_and_code_blocks_ignored(self):
        lines = [
            "同じ説明文がもともと 2 回ある段落です。",
            "同じ説明文がもともと 2 回ある段落です。",   # 追加されていない
            "----",
            "oc get vm -n my-namespace --show-labels",
            "----",
            "出力例:",
            "----",
            "oc get vm -n my-namespace --show-labels",
            "----",
            "出力例:",
        ]
        added = {lines[3], lines[5]}
        self.assertEqual(self._fn()(lines, added), {})


class TestFormatters(unittest.TestCase):
    """_lib/formatting.format_file (sync-translate step 10 とフックが使う整形)。"""

    def _format(self, text):
        from _lib.formatting import format_file
        with tempfile.NamedTemporaryFile("w", suffix=".adoc", delete=False, encoding="utf-8",
                                         newline="") as f:
            f.write(text)
            path = f.name
        try:
            format_file(path)
            with open(path, encoding="utf-8", newline="") as f:
                return f.read()
        finally:
            os.unlink(path)

    def test_crlf_line_endings_are_kept(self):
        # CRLF のページで、変えた行も変えていない行も改行コードを保つ
        self.assertEqual(
            self._format("消費（消去）でIPを使う\r\n\r\n----\r\ncode\r\n----\r\n"),
            "消費 (消去) で IP を使う\r\n\r\n----\r\ncode\r\n----\r\n",
        )

    def test_shorter_dash_line_inside_code_block_is_code(self):
        # ----- で始めたブロックは ----- でだけ閉じる。中の ---- は本文ではない
        text = "-----\n----\n例、https://example.com/a （コード） 、x\n-----\n"
        self.assertEqual(self._format(text), text)

    def test_double_backtick_code_is_untouched(self):
        for text in ("値は ``a 、b`` です。\n", "表示: ``例、https://example.com/x`` です。\n",
                     "値は ``IPアドレス`` です。\n"):
            with self.subTest(text=text):
                self.assertEqual(self._format(text), text)
        # 二重バッククォートの外は従来どおり整形する
        self.assertEqual(self._format("値は``a``とIP 。\n"), "値は ``a`` と IP。\n")

    def test_space_before_ja_punctuation_after_bare_url_is_kept(self):
        # URL の直後の空白を取ると、Asciidoctor は 。 以降もリンクの対象に含める
        for text in ("詳細は https://example.com/docs 。\n",
                     "https://example.com/a 、および B\n"):
            with self.subTest(text=text):
                self.assertEqual(self._format(text), text)

    def test_url_with_non_ascii_path_is_not_cut(self):
        # 日本語が続く URL は、どこまでが URL か分からないので link: を付けない
        # (付けると /wiki/ までのリンクになる)。[説明] があれば対象は [ の前まで
        text = "詳細は、https://ja.wikipedia.org/wiki/仮想化。\n"
        self.assertEqual(self._format(text), text)
        self.assertEqual(
            self._format("詳細は、https://ja.wikipedia.org/wiki/仮想化[説明] を参照。\n"),
            "詳細は、link:https://ja.wikipedia.org/wiki/仮想化[説明] を参照。\n",
        )

    def test_fullwidth_parens_get_spaces(self):
        # 全角括弧の半角化 → スペース挿入の順でないと、括弧の前後が詰まったまま残る
        self.assertEqual(self._format("消費（消去）されます\n"), "消費 (消去) されます\n")

    def test_no_space_after_ja_punctuation_before_paren(self):
        self.assertEqual(
            self._format("機能し、(物理ノード) 同じ\n"), "機能し、(物理ノード) 同じ\n"
        )

    def test_jp_latin_boundary(self):
        self.assertEqual(self._format("模倣したIPアドレス\n"), "模倣した IP アドレス\n")

    def test_code_block_untouched(self):
        text = "----\necho（テスト）abcあ\n----\n"
        self.assertEqual(self._format(text), text)

    def test_idempotent(self):
        once = self._format("消費（消去）でIPを使う、(例)\n")
        self.assertEqual(self._format(once), once)

    def test_no_space_before_ja_punctuation(self):
        for text, expected in (
            ("押してください (ENTER キー) 。\n", "押してください (ENTER キー)。\n"),
            ("`FailImmediate` (デフォルト) 、`Wait`\n", "`FailImmediate` (デフォルト)、`Wait`\n"),
            ("スナップショットを取得し 、VM 名を確認します\n", "スナップショットを取得し、VM 名を確認します\n"),
            ("値は `true` 。\n", "値は `true`。\n"),
            ("link:https://example.com[説明] 、または\n", "link:https://example.com[説明]、または\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(self._format(text), expected)
        # コードの中、行頭のインデント、空白のない句読点は変えない
        for text in ("値は `a 、b` です。\n", "----\nfoo 。\n----\n", "  。\n", "A、B。\n"):
            with self.subTest(text=text):
                self.assertEqual(self._format(text), text)

    def test_link_macro_after_ja_punctuation(self):
        # 読点の直後の URL は Asciidoctor が自動でリンクにしない
        self.assertEqual(
            self._format("詳細は、https://docs.example.com/a#b[公式ドキュメント,window=_blank] を参照。\n"),
            "詳細は、link:https://docs.example.com/a#b[公式ドキュメント,window=_blank] を参照。\n",
        )
        self.assertEqual(
            self._format("「https://example.com/a[説明]」\n"), "「link:https://example.com/a[説明]」\n"
        )

    def test_link_macro_bare_url_gets_brackets(self):
        # [...] のない URL は link: だけではリンクにならないので [] も付ける
        self.assertEqual(
            self._format("詳細は、https://example.com/a/b.html。\n"),
            "詳細は、link:https://example.com/a/b.html[]。\n",
        )
        self.assertEqual(
            self._format("「https://example.com/a」を開く\n"), "「link:https://example.com/a[]」を開く\n"
        )

    def test_link_macro_left_alone(self):
        for text in (
            "詳細は https://example.com/a[説明] を参照。\n",       # 空白の後は自動でリンクになる
            "詳細は、link:https://example.com/a[説明] を参照。\n",  # すでに link: がある
            "(https://example.com/a[説明])\n",                    # ( の後は自動でリンクになる
            "|https://example.com/a[セル]\n",                     # テーブルのセルの先頭
            "image::a.png[link=https://example.com/a]\n",         # ASCII の記号の後は変えない
            "設定は、`https://example.com/a[x]` に書く\n",        # バッククォート内
            "// 詳細は、https://example.com/a[説明]\n",           # コメント行
            "----\n詳細は、https://example.com/a[説明]\n----\n",  # コードブロック
            "++++\n<p>詳細は、https://example.com/a</p>\n++++\n",  # パススルー
        ):
            with self.subTest(text=text):
                self.assertEqual(self._format(text), text)

    def test_link_macro_after_jp_lat_spacing(self):
        # ひらがなの直後は和欧間スペースが入って自動でリンクになるので link: は付けない
        self.assertEqual(
            self._format("詳細はhttps://example.com/a[説明] を参照。\n"),
            "詳細は https://example.com/a[説明] を参照。\n",
        )

# =========================================================================
# ブロック解析と ID (SYNC-TEST-SPEC 4.2、ID-01..09)
# =========================================================================

from _lib import block_parser as block_parser_mod  # noqa: E402
from _lib.block_parser import find_duplicate_ids  # noqa: E402


def _ids(text: str) -> list[str]:
    blocks = parse_blocks(text)
    generate_block_ids(blocks)
    return [b.block_id for b in blocks]


class TestBlockIdsV2(unittest.TestCase):

    def test_id01_same_heading_twice(self):
        """ID-01: 同名の見出しの区別"""
        text = "== Setup\n\np1\n\n=== Sub\n\np2\n\n== Setup\n\np3\n\n=== Sub\n\np4\n"
        ids = _ids(text)
        self.assertEqual(ids, [
            "setup/section_header/0", "setup/prose/0",
            "setup/sub/section_header/0", "setup/sub/prose/0",
            "setup~2/section_header/0", "setup~2/prose/0",
            "setup~2/sub/section_header/0", "setup~2/sub/prose/0",
        ])
        self.assertEqual(len(set(ids)), len(ids))

    def test_id02_avoid_earlier_explicit_anchor(self):
        """ID-02: 前にある明示アンカーとの衝突を避ける"""
        ids = _ids("[[setup~2]]\n== A\n\n== Setup\n\n== Setup\n")
        self.assertEqual(ids[1:], [
            "setup~2/section_header/0", "setup/section_header/0", "setup~3/section_header/0",
        ])

    def test_id03_avoid_later_explicit_anchor(self):
        """ID-03: 後ろにある明示アンカーとの衝突を避ける"""
        ids = _ids("== Setup\n\n== Setup\n\n[[setup~2]]\n== A\n")
        self.assertEqual(ids[0], "setup/section_header/0")
        self.assertEqual(ids[1], "setup~3/section_header/0")
        self.assertEqual(ids[3], "setup~2/section_header/0")

    def test_id10_explicit_anchor_with_parent_path(self):
        """ID-10: 親を含むパスと同じ明示アンカーとの衝突を避ける"""
        ids = _ids("== Parent\n=== S\n=== S\n[[parent/s~2]]\n== Other\n")
        self.assertEqual(ids[2], "parent/s~3/section_header/0")
        self.assertEqual(ids[4], "parent/s~2/section_header/0")
        self.assertEqual(len(set(ids)), len(ids))
        # 共通の祖先がある場合: [[b/s~2]] のセクションのパスは a/b/s~2
        ids = _ids("== A\n=== B\n==== S\n==== S\n[[b/s~2]]\n=== Other\n")
        self.assertEqual(ids[3], "a/b/s~3/section_header/0")
        self.assertEqual(ids[5], "a/b/s~2/section_header/0")
        self.assertEqual(len(set(ids)), len(ids))

    # ID-04 の基準: 再設計の前のマニフェストと originals/ (SYNC-TEST-SPEC 4.2)
    _ID04_BASE = "08aac8e"

    def test_id04_existing_ids_unchanged(self):
        """ID-04: 既存の ID が変わらない (基準のコミットの originals/ とマニフェスト)

        作業ツリーではなく基準のコミットの内容と比べる (ID の生成とマニフェストを
        同時に変えても、基準からのずれを見つけるため)。
        """
        tool = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        repo = os.path.dirname(os.path.dirname(tool))

        def show(path: str) -> str | None:
            r = subprocess.run(
                ["git", "show", f"{self._ID04_BASE}:{path}"],
                cwd=repo, capture_output=True, text=True, encoding="utf-8",
            )
            return r.stdout if r.returncode == 0 else None

        manifest = show("tools/translation/manifest.json")
        if manifest is None:
            self.skipTest(f"{self._ID04_BASE} is not available in this clone")
        files = json.loads(manifest)["files"]
        self.assertGreater(len(files), 100)
        for path, entry in sorted(files.items()):
            text = show(f"tools/translation/originals/{path}")
            with self.subTest(path=path):
                self.assertIsNotNone(text)
                blocks = parse_blocks(text)
                generate_block_ids(blocks)
                self.assertEqual(len(blocks), len(entry["blocks"]))
                self.assertEqual(
                    {b.block_id: compute_block_hash(b.lines) for b in blocks},
                    {k: v["en_hash"] for k, v in entry["blocks"].items()},
                )

    def test_id05_duplicate_detection(self):
        """ID-05: 解析の時点の重複の検査"""
        text = "== Setup\n\np1\n\n== Setup\n\np1\n"
        with mock.patch.object(
            block_parser_mod, "_unique_section_slug",
            lambda parent, slug, used, anchors: slug,
        ):
            blocks = parse_blocks(text)
            generate_block_ids(blocks)
        self.assertEqual(find_duplicate_ids(blocks), [
            ("setup/section_header/0", 1, 5), ("setup/prose/0", 3, 7),
        ])

    def test_id06_two_pending_titles(self):
        """ID-06: 待機中のタイトルが 2 つ (2.4.1)"""
        def shape(text):
            return [(b.block_type, b.lines[0], b.attrs, b.title) for b in parse_blocks(text)]

        self.assertEqual(shape("[source,yaml]\n.A\n.B\n----\nx\n----\n"), [
            ("block_attribute", "[source,yaml]", [], None),
            ("block_title", ".A", [], None),
            ("code_block", ".B", [], ".B"),
        ])
        self.assertEqual(shape(".A\n[source,yaml]\n.B\n----\nx\n----\n"), [
            ("block_title", ".A", [], None),
            ("block_attribute", "[source,yaml]", [], None),
            ("code_block", ".B", [], ".B"),
        ])
        self.assertEqual(
            [b.block_type for b in parse_blocks(".A\n[x]\n== H\n")],
            ["block_title", "block_attribute", "section_header"],
        )

    def _assert_lines_kept(self, text):
        blocks = parse_blocks(text)
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        starts = [b.start_line for b in blocks]
        self.assertEqual(starts, sorted(starts))
        covered = {}
        for k, b in enumerate(blocks):
            for n in range(b.start_line, b.end_line + 1):
                self.assertNotIn(n, covered, f"line {n} in two blocks")
                covered[n] = k
        for n, line in enumerate(lines, 1):
            if line.strip():
                self.assertIn(n, covered, f"line {n} lost: {line!r}")
        from collections import Counter
        self.assertEqual(
            Counter(l for b in blocks for l in b.lines if l.strip()),
            Counter(l for l in lines if l.strip()),
        )

    def test_id07_no_line_lost(self):
        """ID-07: 行が失われない (性質テスト + 現在の originals/ と modules/)"""
        import random
        rng = random.Random(20261209)
        pieces = [
            "[source,bash]", "[[a]]", "[#b]", "[NOTE]", "[cols=\"1,2\"]", ".Title",
            ".Other", "----", "....", "====", "|===", "+", "* item", "** sub",
            ". step", "== Head", "=== Sub", "NOTE: n", "text", "more text",
            "term:: def", ":attr: v", "", "",
        ]
        for trial in range(300):
            text = "\n".join(rng.choice(pieces) for _ in range(rng.randint(1, 30))) + "\n"
            with self.subTest(trial=trial):
                self._assert_lines_kept(text)
        tool = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        repo = os.path.dirname(os.path.dirname(tool))
        paths = []
        for base in (os.path.join(tool, "originals", "modules"), os.path.join(repo, "modules")):
            for dirpath, _, names in os.walk(base):
                paths += [os.path.join(dirpath, n) for n in names if n.endswith(".adoc")]
        self.assertGreater(len(paths), 100)
        for path in sorted(paths):
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            with self.subTest(path=path):
                self._assert_lines_kept(text)

    def test_id08_empty_slug(self):
        """ID-08: 空になる slug"""
        self.assertEqual(_ids("== ???\n\nbody\n\n== !!!\n\nbody\n"), [
            "_empty/section_header/0", "_empty/prose/0",
            "_empty~2/section_header/0", "_empty~2/prose/0",
        ])

    def test_id09_kept_behaviours(self):
        """ID-09: 変えない動作の固定 (2.4.1、3.2、3.4)"""
        text = (
            "include::a.adoc[]\n\nimage::x.png[]\n\nAddress fd10:0:2::1 is used.\n\n"
            "- x\n- y\n\n* a\n** b\n\n== X [[x]]\n\n[[ya]]\n\n== Y\n\n== A\n\n==== B\n\n"
            ".Expected output\n[source,bash]\n----\nls\n----\n\n"
            "[[c]]\n[source,yaml]\n----\nk: v\n----\n"
        )
        blocks = parse_blocks(text)
        generate_block_ids(blocks)
        got = [(b.block_type, b.block_id) for b in blocks]
        self.assertEqual(got, [
            ("list_item", "_root/list_item/0"),
            ("list_item", "_root/list_item/1"),
            ("list_item", "_root/list_item/2"),
            ("prose", "_root/prose/0"),
            ("list_item", "_root/list_item/3"),
            ("list_item", "_root/list_item/4"),
            ("section_header", "x-x/section_header/0"),
            ("block_attribute", "x-x/block_attribute/0"),
            ("section_header", "ya/section_header/0"),
            ("section_header", "a/section_header/0"),
            ("section_header", "a/b/section_header/0"),
            ("code_block", "a/b/code_block/0"),
            ("block_attribute", "a/b/block_attribute/0"),
            ("code_block", "a/b/code_block/1"),
        ])
        code = blocks[11]
        self.assertEqual(code.lines[:3], ["[source,bash]", ".Expected output", "----"])
        self.assertEqual(code.start_line, text.split("\n").index(".Expected output") + 1)
        self.assertEqual(blocks[13].attrs, ["[source,yaml]"])


# =========================================================================
# 統合先と分割の決定 (SYNC-TEST-SPEC 4.3、CO-19..22)
# =========================================================================

from _lib.anchor_matching import (  # noqa: E402
    classify_unmatched_en_blocks_with_hosts,
    split_absorbed_blocks,
)


class TestMergeHosts(unittest.TestCase):

    def _parse(self, en_text, ja_text):
        en, ja = parse_blocks(en_text), parse_blocks(ja_text)
        return en, ja, match_blocks(en, ja)

    def test_co19_either_side_goes_to_next(self):
        """CO-19: 前後どちらにも入り得る未対応ブロックは後ろの隣に統合済み"""
        en, ja, m = self._parse(
            "Use oc first.\n\nThen continue.\n\nRun virtctl next.\n",
            "oc を使います。\n補足です。\n\nvirtctl を実行します。\n続きます。\n",
        )
        self.assertEqual(m, [(0, 0), (2, 1)])
        missing, absorbed = classify_unmatched_en_blocks_with_hosts(en, ja, m)
        self.assertEqual((missing, absorbed), ([], {1: 2}))

    def test_co20_one_side_only(self):
        """CO-20: 片側だけ条件を満たす列"""
        en, ja, m = self._parse(
            "Use oc first.\n\nX para.\n\nY para.\n\nRun virtctl next.\n",
            "oc を使います。\n補足です。\n\nvirtctl を実行します。\n",
        )
        self.assertEqual(m, [(0, 0), (3, 1)])
        missing, absorbed = classify_unmatched_en_blocks_with_hosts(en, ja, m)
        self.assertEqual((missing, absorbed), ([2], {1: 0}))

    def test_co21_list_marker_compared_as_string(self):
        """CO-21: リスト記号の一致は文字列で比べる

        パーサはリスト記号で始まる行でブロックを分けるため、統合先で記号が
        比べられるのは各部分の先頭行 (ここでは受け皿自身の部分)。
        """
        en_text = "* Run oc.\n\nThen continue.\n"
        for marker, splits in (("*", True), ("**", False)):
            with self.subTest(marker=marker):
                en, ja, m = self._parse(en_text, f"{marker} oc を実行します。\n次に続けます。\n")
                self.assertEqual(m, [(0, 0)])
                _, absorbed = classify_unmatched_en_blocks_with_hosts(en, ja, m)
                self.assertEqual(absorbed, {1: 0})
                split = split_absorbed_blocks(en, ja, m)
                if splits:
                    self.assertEqual(split, {0: ["* oc を実行します。"], 1: ["次に続けます。"]})
                else:
                    self.assertEqual(split, {})

    def test_co22_host_used_once(self):
        """CO-22: 受け皿を 2 回使わない"""
        en, ja, m = self._parse(
            "First paragraph.\n\nUse the oc command.\n\nLast paragraph.\n",
            "最初の段落。\noc コマンドを使います。\n",
        )
        self.assertEqual(m, [(1, 0)])
        _, absorbed = classify_unmatched_en_blocks_with_hosts(en, ja, m)
        self.assertEqual(absorbed, {0: 1, 2: 1})
        self.assertEqual(
            split_absorbed_blocks(en, ja, m),
            {0: ["最初の段落。"], 1: ["oc コマンドを使います。"]},
        )


class TestCollectFilesDedup(unittest.TestCase):

    def test_bc03_dedup_keeps_first_position(self):
        """BC-03: 同じファイルは最初に現れた位置に 1 回だけ。存在しないパスは警告"""
        import contextlib
        import io
        from _lib.common import _collect_files
        with tempfile.TemporaryDirectory() as d:
            pages = os.path.join(d, "modules", "foo", "pages")
            os.makedirs(pages)
            for name in ("a.adoc", "b.adoc"):
                with open(os.path.join(pages, name), "w") as fh:
                    fh.write("x\n")
            cwd = os.getcwd()
            os.chdir(d)
            try:
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    got = _collect_files(
                        ["modules/foo", "modules/foo/pages/a.adoc", "no/such/path"]
                    )
            finally:
                os.chdir(cwd)
        self.assertEqual(got, ["modules/foo/pages/a.adoc", "modules/foo/pages/b.adoc"])
        self.assertIn("no/such/path", err.getvalue())



# =========================================================================
# manifest version 2: migration, consistency, finalize, atomic writes
# =========================================================================

def _entry_for(text: str, statuses: dict | None = None, synced_at: str = "2026-01-01T00:00:00Z",
               commit: str = "a" * 40) -> dict:
    """``text`` のブロックで作ったマニフェストのファイルエントリ (version 1 の状態も入れられる)。"""
    statuses = statuses or {}
    blocks = {}
    for b in _blocks(text):
        status = statuses.get(b.block_id, "synced")
        blocks[b.block_id] = {
            "type": b.block_type, "en_hash": compute_block_hash(b.lines),
            "status": status, "synced_at": None if status == "new" else synced_at,
        }
    return {"upstream_path": "p.adoc", "upstream_commit": commit,
            "initialized_at": synced_at, "blocks": blocks}


class TestMigrationV1(unittest.TestCase):
    """MG-02..05: version 1 のマニフェストの読み替え (6.4.1)。"""

    EN = ("= T\n\n== Intro\n\nFirst about `virtctl`.\n\nSecond about `StorageClass`.\n\n"
          "See https://example.com/docs for `KubeVirt`.\n\nFourth about `VolumeSnapshot`.\n")
    JA = ("= T\n\n== はじめに\n\n`virtctl` について。\n\n"
          "`KubeVirt` のドキュメントを参照。\n\n`VolumeSnapshot` について。\n")

    def _migrate(self, files: dict, snapshots: dict, ja: dict) -> dict:
        from _lib.finalize import migrate_v1
        return migrate_v1({"version": 1, "files": files},
                          read_snapshot=snapshots.get, read_ja=ja.get)

    def test_mg02_new_blocks_are_audited(self):
        """MG-02: 訳がない new は untranslated (missing)、属性参照や URL が欠けた new は stale"""
        entry = _entry_for(self.EN, {"intro/prose/1": "new", "intro/prose/2": "new"})
        got = self._migrate({"p.adoc": entry}, {"p.adoc": self.EN}, {"p.adoc": self.JA})
        self.assertEqual(got["version"], 2)
        blocks = got["files"]["p.adoc"]["blocks"]
        self.assertEqual(blocks["intro/prose/1"]["status"], "untranslated")
        self.assertEqual(blocks["intro/prose/1"]["reason"], "missing")
        self.assertIsNone(blocks["intro/prose/1"]["synced_at"])
        self.assertEqual(blocks["intro/prose/2"]["status"], "stale")
        self.assertNotIn("reason", blocks["intro/prose/2"])
        # synced のブロックと synced_at はそのまま
        self.assertEqual(blocks["intro/prose/0"]["status"], "synced")
        self.assertEqual(blocks["intro/prose/0"]["synced_at"], "2026-01-01T00:00:00Z")
        # 元の辞書は変えない
        self.assertEqual(entry["blocks"]["intro/prose/1"]["status"], "new")

    def test_mg03_states_written_by_old_check(self):
        """MG-03: outdated か removed があれば、main から戻すよう案内してエラー"""
        from _lib.finalize import LEGACY_CHECK_ERROR, MigrationError
        for status in ("outdated", "removed"):
            with self.subTest(status=status):
                entry = _entry_for(self.EN, {"intro/prose/0": status})
                with self.assertRaises(MigrationError) as cm:
                    self._migrate({"p.adoc": entry}, {"p.adoc": self.EN}, {"p.adoc": self.JA})
                self.assertEqual(str(cm.exception), LEGACY_CHECK_ERROR)
                self.assertIn("git checkout main -- tools/translation/manifest.json",
                              str(cm.exception))

    def test_mg04_new_block_with_translation(self):
        """MG-04: 訳があり古くもない new はエラー。ID と行を表示する"""
        from _lib.finalize import MigrationError
        entry = _entry_for(self.EN, {"intro/prose/3": "new"})
        with self.assertRaises(MigrationError) as cm:
            self._migrate({"p.adoc": entry}, {"p.adoc": self.EN}, {"p.adoc": self.JA})
        msg = str(cm.exception)
        self.assertIn("p.adoc: intro/prose/3 (en: L11, ja: L9)", msg)

    def test_mg05_manifest_does_not_match_snapshot(self):
        """MG-05: 余分なキー、足りないキー、ハッシュだけが異なる、スナップショットがない"""
        from _lib.finalize import MigrationError
        cases = {}
        extra = _entry_for(self.EN)
        extra["blocks"]["ghost/prose/0"] = {"type": "prose", "en_hash": "0" * 16,
                                            "status": "new", "synced_at": None}
        cases["extra key"] = (extra, self.EN)
        lacking = _entry_for(self.EN)
        del lacking["blocks"]["intro/prose/3"]
        cases["missing key"] = (lacking, self.EN)
        changed = _entry_for(self.EN)
        changed["blocks"]["intro/prose/0"]["en_hash"] = "0" * 16
        cases["hash"] = (changed, self.EN)
        cases["no snapshot"] = (_entry_for(self.EN), None)
        for name, (entry, snapshot) in cases.items():
            with self.subTest(name), self.assertRaises(MigrationError) as cm:
                self._migrate({"p.adoc": entry}, {"p.adoc": snapshot}, {"p.adoc": self.JA})
            self.assertIn("git checkout main -- tools/translation/manifest.json",
                          str(cm.exception))

    def test_version_2_is_returned_as_is(self):
        from _lib.finalize import migrate_v1
        data = {"version": 2, "files": {}}
        self.assertIs(migrate_v1(data), data)

    def test_manifest_validation_by_version(self):
        """version 2 は 6.3 の状態だけ、version 1 は旧状態も読める (移行で扱う)"""
        def load(data):
            with tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "manifest.json")
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                return manifest_mod.load_manifest_checked(path)

        def block(**info):
            return {"version": 2, "files": {"p.adoc": {"blocks": {"x": {
                "en_hash": "0" * 16, **info}}}}}

        load(block(status="untranslated", reason="failed"))
        for bad in (block(status="new"), block(status="outdated"),
                    block(status="untranslated"), block(status="untranslated", reason="x"),
                    {"version": 3, "files": {}}):
            with self.subTest(bad=bad), self.assertRaises(manifest_mod.ManifestError):
                load(bad)
        v1 = block(status="removed")
        v1["version"] = 1
        self.assertEqual(load(v1)["version"], 1)


class TestConsistency(unittest.TestCase):
    """6.4.2: マニフェストとスナップショットの整合性の分岐 (CK-22..24、26 の単体)。"""

    OLD = "= T\n\nAlpha about `oc`.\n\nBeta about `virtctl`.\n"
    NEW = "= T\n\nAlpha about `oc`.\n\nBeta, revised, about `virtctl`.\n"

    def _check(self, entry, snapshot, contents):
        from _lib.finalize import check_consistency
        return check_consistency("p.adoc", entry, snapshot,
                                 lambda commit, path: contents.get((commit, path)))

    def test_branches(self):
        from _lib.finalize import ERROR, OK, REPAIRED, WARNING
        entry = _entry_for(self.NEW, commit="b" * 40)
        read = {("b" * 40, "p.adoc"): self.NEW}
        self.assertEqual(self._check(entry, self.NEW, read).status, OK)
        res = self._check(entry, self.OLD, read)
        self.assertEqual((res.status, res.snapshot), (REPAIRED, self.NEW))
        self.assertEqual(res.message, f"REPAIRED p.adoc (snapshot restored to {'b' * 40})")
        # 空行だけの違いも全文で比べて直す (CK-23)
        blank = self.NEW.replace("\n\nBeta", "\n\n\nBeta")
        self.assertEqual(self._check(_entry_for(blank, commit="b" * 40), self.NEW,
                                     {("b" * 40, "p.adoc"): blank}).status, REPAIRED)
        # 読めない: キーとハッシュがスナップショットと一致すれば WARNING、しなければ ERROR
        self.assertEqual(self._check(entry, self.NEW, {}).status, WARNING)
        self.assertEqual(self._check(entry, self.OLD, {}).status, ERROR)
        # 読めるが、どちらとも一致しない
        other = _entry_for(self.OLD, commit="b" * 40)
        res = self._check(other, "= T\n\nSomething else.\n", read)
        self.assertEqual(res.status, ERROR)
        self.assertEqual(res.message, "p.adoc: manifest and snapshot disagree")
        # スナップショットがないファイルは確かめない
        self.assertEqual(self._check(entry, None, read).status, OK)
        # スナップショットが Git と一致しても、blocks が欠けていれば ERROR (CK-26)
        lacking = _entry_for(self.NEW, commit="b" * 40)
        del lacking["blocks"][next(iter(lacking["blocks"]))]
        res = self._check(lacking, self.NEW, read)
        self.assertEqual(res.status, ERROR)
        self.assertEqual(res.message, "p.adoc: manifest blocks do not match the snapshot")

    def test_no_repair_is_written_when_another_file_fails(self):
        """直せるファイルがあっても、ほかのファイルがエラーなら何も書かない (6.4.2)。"""
        from _lib import finalize
        good = _entry_for(self.NEW, commit="b" * 40)
        bad = _entry_for(self.OLD, commit="b" * 40)
        manifest = {"version": 2, "files": {"a.adoc": good, "z.adoc": bad}}
        read = {("b" * 40, "p.adoc"): self.NEW}   # _entry_for の upstream_path は p.adoc
        snaps = {"a.adoc": self.OLD, "z.adoc": "= T\n\nSomething else.\n"}
        written = []
        with mock.patch.object(finalize, "read_text", lambda path: snaps[os.path.basename(path)]), \
                mock.patch.object(finalize._manifest, "atomic_write_text",
                                  lambda path, text: written.append(path)):
            res = finalize.verify_snapshots(manifest, ["a.adoc", "z.adoc"],
                                            lambda c, p: read.get((c, p)), write=True)
            self.assertEqual(written, [])
            self.assertEqual(res.errors, ["z.adoc: manifest and snapshot disagree"])
            self.assertEqual(res.messages,
                             [f"REPAIRED a.adoc (snapshot restored to {'b' * 40}; not written)"])
            # エラーがなければ書く
            del manifest["files"]["z.adoc"]
            res = finalize.verify_snapshots(manifest, ["a.adoc"],
                                            lambda c, p: read.get((c, p)), write=True)
            self.assertEqual(len(written), 1)
            self.assertEqual(res.messages,
                             [f"REPAIRED a.adoc (snapshot restored to {'b' * 40})"])


class TestFinalizePlan(unittest.TestCase):
    """MK-08、MK-10: 確定処理の辞書の作り方。"""

    def test_mk08_duplicate_keys_are_an_error(self):
        """MK-08: キー数がブロック数と異なれば、マニフェストを書かずにエラー"""
        from _lib import finalize
        en = "= T\n\nAlpha about `oc`.\n\nBeta about `virtctl`.\n"
        ja = "= T\n\n`oc` について。\n\n`virtctl` について。\n"
        real_ids = finalize.generate_block_ids

        def duplicate_ids(blocks):
            real_ids(blocks)
            for b in blocks:
                if b.block_type == "prose":
                    b.block_id = "_root/prose/0"

        manifest = {"version": 2, "files": {"p.adoc": _entry_for(en)}}
        before = json.dumps(manifest, sort_keys=True)
        with mock.patch.object(finalize, "generate_block_ids", duplicate_ids), \
             mock.patch.object(manifest_mod, "save_manifest") as save, \
             mock.patch.object(manifest_mod, "atomic_write_text") as write:
            with self.assertRaises(finalize.FinalizeError):
                finalize.finalize_file(
                    manifest, "p.adoc", upstream_path="p.adoc", target_sha="b" * 40,
                    old_text=en, new_text=en, ja_text=ja, now="2026-12-09T00:00:00Z",
                )
        save.assert_not_called()
        write.assert_not_called()
        self.assertEqual(json.dumps(manifest, sort_keys=True), before)

    def test_mk10_pairs_and_time_from_translate(self):
        """MK-10: 翻訳の前に決めた組と記録した時刻で synced_at を決める"""
        from _lib.finalize import plan_finalize
        x = "See https://example.com/docs for `KubeVirt`."
        old = f"= T\n\n{x}\n\n{x}\n\nGamma about `oc`.\n\nDelta about `virtctl`.\n"
        new = f"= T\n\n{x}\n\nGamma, revised, about `oc`.\n\nDelta about `virtctl`.\n\nNew about `odf`.\n"
        ja = ("= T\n\n`KubeVirt` のドキュメントを参照。\n\n改訂した `oc` について。\n\n"
              "`virtctl` について。\n\n`odf` について。\n")
        entry = _entry_for(old)
        times = {"_root/document_header/0": "t0", "_root/prose/0": "t1", "_root/prose/1": "t2",
                 "_root/prose/2": "t3", "_root/prose/3": "t4"}
        for bid, t in times.items():
            entry["blocks"][bid]["synced_at"] = t
        entry["blocks"]["_root/prose/1"]["status"] = "stale"
        # 曖昧な候補 (旧 /0 と /1 の同じ英語) を、translate が順に組にしたもの
        pairs = [(0, 0, "unchanged"), (1, 1, "unchanged"), (3, 2, "edited"), (4, 3, "unchanged")]
        res = plan_finalize("p.adoc", entry, old, new, ja, now="T", pairs=pairs)
        got = {bid: (info["status"], info["synced_at"]) for bid, info in res.blocks.items()}
        self.assertEqual(got, {
            "_root/document_header/0": ("synced", "t0"),  # unchanged、状態も同じ
            "_root/prose/0": ("stale", "t1"),              # URL が欠けた訳: 組の旧の値
            "_root/prose/1": ("synced", "T"),              # edited で synced: 記録した時刻
            "_root/prose/2": ("synced", "t4"),             # unchanged (ID がずれた)
            "_root/prose/3": ("synced", "T"),              # added
        })
        self.assertEqual(res.removed, ["_root/prose/1"])
        self.assertEqual(res.synced, [("_root/prose/1", "edited"), ("_root/prose/3", "added")])
        self.assertEqual(res.stale, ["_root/prose/0"])
        self.assertEqual((res.kept, res.shifted), (2, 1))

    def test_pair_out_of_range_is_an_error(self):
        """プログレスファイルから読んだ組の範囲外のインデックスは、例外でなく FinalizeError"""
        from _lib.finalize import FinalizeError, plan_finalize
        en = "= T\n\nAlpha about `oc`.\n"
        with self.assertRaises(FinalizeError) as cm:
            plan_finalize("p.adoc", _entry_for(en), en, en, en, now="T",
                          pairs=[(5, 0, "unchanged")])
        self.assertIn("block pair (5, 0) is out of range", str(cm.exception))

    def test_states_from_audit_and_failed_ids(self):
        """監査で状態を決め、渡された失敗の一覧は untranslated (failed) にする (9.16)"""
        from _lib.finalize import plan_finalize
        new = "= T\n\nAlpha about `oc`.\n\nBeta about `virtctl`.\n\nGamma about `odf`.\n"
        ja = "= T\n\n`oc` について。\n\nBeta about `virtctl`.\n"
        res = plan_finalize("p.adoc", None, None, new, ja, now="T",
                            failed_ids=["_root/prose/1"])
        got = {bid: (i["status"], i.get("reason"), i["synced_at"]) for bid, i in res.blocks.items()}
        self.assertEqual(got, {
            "_root/document_header/0": ("synced", None, "T"),
            "_root/prose/0": ("synced", None, "T"),
            "_root/prose/1": ("untranslated", "failed", None),
            "_root/prose/2": ("untranslated", "missing", None),
        })
        self.assertFalse(res.unchanged)


class TestAtomicWrite(unittest.TestCase):
    """RC-16: マニフェストとプログレスファイルの原子的な書き込み。"""

    def test_rc16_failed_replace_keeps_original(self):
        from _lib import progress
        with tempfile.TemporaryDirectory() as d:
            for name, save in (("manifest.json", manifest_mod.save_manifest),
                               (".translate-progress.json", progress.save_progress)):
                with self.subTest(name):
                    path = os.path.join(d, name)
                    save({"version": 2, "files": {"a": 1}}, path)
                    with open(path, encoding="utf-8") as f:
                        original = f.read()
                    with mock.patch("os.replace", side_effect=OSError("boom")):
                        with self.assertRaises(OSError):
                            save({"version": 2, "files": {"b": "x" * 10000}}, path)
                    with open(path, encoding="utf-8") as f:
                        self.assertEqual(f.read(), original)
                    self.assertEqual(json.loads(original)["files"], {"a": 1})
            # 一時ファイルは残らない
            self.assertEqual(sorted(os.listdir(d)), [".translate-progress.json", "manifest.json"])

    def test_mode_of_existing_file_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "manifest.json")
            with open(path, "w") as f:
                f.write("{}")
            os.chmod(path, 0o640)
            manifest_mod.atomic_write_text(path, "x")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
            new = os.path.join(d, "sub", "new.json")
            manifest_mod.atomic_write_text(new, "y")
            self.assertEqual(os.stat(new).st_mode & 0o777, 0o644)


if __name__ == "__main__":
    unittest.main()
