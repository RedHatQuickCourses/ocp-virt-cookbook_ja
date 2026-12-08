# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

This file is committed to a public repository. Keep it to project-wide guidance; never put personal or machine-specific details here (local paths, account names, API keys, tokens). Those belong in user-level settings or Claude Code memory.

## Project Overview

Japanese translation/localization of the OpenShift Virtualization Cookbook — a practical field guide built with **Antora** (AsciiDoc-based static site generator). Content is written in AsciiDoc (`.adoc`) and organized into Antora modules under `modules/`. The site is published to GitHub Pages.

## Build & Preview

```bash
npm ci                  # install dependencies (first time)
npm run build           # generate site → build/site/
npm run serve           # serve locally at http://localhost:8080
npm run watch:adoc      # rebuild on .adoc changes under modules/
npm run generate-pdf    # PDF via asciidoctor-pdf (requires Ruby gems: bundle install)
```

The build pipeline runs `scripts/generate-duration-manifest.js` before Antora to compute per-page reading-time estimates and write them to `supplemental-ui/data/course-durations.json`.

## Content Architecture

All content lives under `modules/`. Each module follows the Antora standard layout:

```
modules/<module-name>/
  nav.adoc              # navigation tree (xref list)
  pages/                # .adoc lesson pages
  attachments/          # YAML manifests, scripts referenced by pages
  images/               # screenshots, diagrams
```

The `nav:` list in `antora.yml` is the source of truth for which modules are active and in what order they appear in the sidebar.

`modules/ROOT/pages/index.adoc` is the site landing page (start_page in `antora-playbook.yml`).

## Key Configuration Files

- **`antora.yml`** — component descriptor: module name, version, and nav file ordering. Add new modules here.
- **`antora-playbook.yml`** — site-level config: title, start page, UI bundle path, supplemental UI.
- **`antora-assembler.yml`** — PDF generation config (uses `asciidoctor-pdf` via Ruby).

## Git Workflow

- Every change — adding, editing, or deleting any file (content, translation tools, config) — is made on a working branch, never directly on `main`. Before the first edit, check the current branch; if it is `main`, create a branch from it first (e.g. `fix/...`, `feat/...`, `docs/...`, `chore/...`). This applies even to small or one-line edits. Reason: every push to `main` publishes the site and commits a regenerated PDF (see CI/CD), and `sync-translate.py` refuses to run with uncommitted changes and creates its own `translate/YYYY-MM-DD` branch from the current branch.
- Commit, push, and open PRs only when asked. Always pass `--repo RedHatQuickCourses/ocp-virt-cookbook_ja` to `gh pr` commands: unless `gh repo set-default` has been run in the clone, `gh` can resolve to the `upstream` remote, which is the English repository.
- Never push to `upstream`; it is the English source repository and is only fetched from.
- Write commit messages and PR / issue titles, descriptions, and comments in English. Put any Japanese term you need to quote in backticks (e.g. ``fix: keep `bond` instead of `ボンド` ``), and longer Japanese excerpts in a fenced code block. Replies in the conversation can be in any language; this rule covers only text that goes into Git and GitHub.
- Project hooks in `.claude/settings.json` back these rules up: they block file edits while on `main`, block `git push upstream`, `gh pr create` without `--repo`, and commit / merge / tag messages and `gh pr` / `gh issue` titles, bodies, and comments that contain kana or kanji outside backticks (paths, branch names, and other heredocs in the same command are not checked), and run the Japanese formatters (see Content Conventions) after each edit to `modules/**/*.adoc`.

## CI/CD

- **`.github/workflows/main.yml`** — on push to `main`: generates PDF, builds site, publishes to GitHub Pages, commits PDF back to repo with `[skip ci]`.
- **`.github/workflows/pr.yml`** — on PR events: builds site and deploys a PR preview to GitHub Pages.

## Content Conventions

- All prose is in Japanese. Technical terms (CLI commands, YAML keys, API names) remain in English.
- Japanese text uses a half-width space between Japanese and Latin characters or digits, and half-width parentheses. No space goes before 。 or 、. `tools/translation/_lib/formatting.py` applies these rules (it runs `convert-fullwidth-parens.py`, then `add-jp-lat-spaces.py`; the order matters) and leaves code blocks untouched. It then runs `add-link-macro.py`, which adds `link:` to a URL that directly follows Japanese punctuation such as 「、」: Asciidoctor does not turn such a URL into a link.
- Pages use AsciiDoc syntax: `= Title`, `== Section`, `xref:page.adoc[]` for cross-references, `image::file.png[]` for images.
- Each module's `nav.adoc` defines its page order in the sidebar — update it when adding/removing pages.
- YAML/manifest examples go in `attachments/` subdirectories and are referenced from pages.
- Use `[%collapsible]` example blocks for optional deep-dive content; use `NOTE:` / `WARNING:` for short callouts.
- Estimated reading time is auto-calculated; no author markup needed for local media. For external media, set duration with `role=media-seconds-NNN`.

## Translation Sync

`tools/translation/` keeps the Japanese pages in sync with the English upstream repository (the `upstream` remote). Read `tools/translation/README.md` first; `tools/translation/SYNC-SPEC.md` has the detailed behavior. Use the `translate-sync` skill to run and verify a sync, and the `ja-translation-reviewer` agent to review translated pages.

- `sync-translate.py` calls the paid Gemini API, and so does `--dry-run`. Run it only when explicitly asked.
- Pass the API key through the `GEMINI_API_KEY` environment variable at run time (the README covers storing it in the macOS keychain). Never print the key or write it into commands, files, or settings.
- Keep each Japanese page block-for-block with its English source: one paragraph, list item, or code block for each English one, in the same order, separated by blank lines the same way. When hand-editing Japanese, don't merge paragraphs or drop blank lines. Reason: the sync tools match blocks by position and invariant anchors, so merged blocks make later syncs duplicate or drop content.
- The glossary lives only in `_TERM_GLOSSARY` and `_KATAKANA_STYLE` in `sync-translate.py`; they are injected into every translation prompt. Follow them when hand-editing, and change a term there rather than elsewhere.
- `_TERM_FIXES` (applied automatically after translation) and `_TERM_CHECKS` (reported only), next to the glossary, turn it into rules. When you change the glossary, update them too. Run `python3 tools/translation/check-terms.py <paths>` after hand-editing Japanese pages (`--fix` applies the fixable ones).
- In code blocks, translate only the title and `#` comments; keep every other line identical to the English source. The sync rebuilds a code block from English only when that block changed upstream, so a broken line otherwise stays. Run `python3 tools/translation/check-code.py <paths>` to find code blocks that drifted from English (`--fix` restores them, keeping translated titles and comments). A `[source,text]` line that only the Japanese page has, right after a short paragraph line such as `出力例:`, is intentional: without it, Asciidoctor reads that line as a section title (a short line directly above `----` becomes a setext heading). Keep it.
- `tools/translation/manifest.json` and `tools/translation/originals/` are generated by the tools; don't edit them by hand.
- After changing the tools, run `python3 -m pytest tools/translation/tests -q`. After changing content, run `npm run build`.
