# 翻訳同期管理ツール 仕様書

## 1. 目的と前提条件

### 1.1 目的

upstream リポジトリ (`RedHatQuickCourses/ocp-virt-cookbook`) の英語コンテンツが更新された際に、日本語翻訳リポジトリ側で **どのファイルのどのブロック (段落) を更新すべきか** を自動検知し、翻訳の反映漏れを防止する。

### 1.2 方式概要

- upstream を第2 git remote として追加し、英語コンテンツの最新状態を常にローカルに保持する
- 翻訳時点の英語原文を **スナップショット** として `tools/translation/originals/` に保存する
- スナップショットと upstream の英語を **ブロック単位** で比較し、変更を検知する。ブロックどうしは ID ではなく内容で対応づける (**版間の対応づけ**、5.5)。セクションの途中にブロックが挿入・削除されて後ろのブロックの ID がずれても、内容が同じブロックは変更として扱わない
- スナップショットのブロックを **不変アンカー照合** (5.3) で日本語ファイル内の該当行にマッピングする。版間の対応づけと組み合わせて、upstream の各ブロックに対応する日本語を求める
- 翻訳状況は **マニフェスト JSON** でブロック単位に管理する。マニフェストに記録するのは、スナップショットの各ブロックに対する日本語の状態 (訳があるか) だけで、upstream での英語の変化は記録しない (毎回スナップショットと upstream から計算する)
- 比較する upstream の版は、実行の最初に完全なコミット SHA に固定し、同じ実行の中 (`--resume` での再開を含む) では同じ SHA を使う (7.2, 7.4)

### 1.3 運用ルール

翻訳者は以下のルールを遵守する:

1. **段落の統合禁止** — 英語の2段落を日本語の1段落にまとめない
2. **段落の分割禁止** — 英語の1段落を日本語の複数段落に分けない
3. **セクション・段落の並べ替え禁止** — 英語と同じ順序を維持する
4. **全ブロック一括反映** — `sync-check.py` で変更が検知されたファイルは、全ての変更 (`OUTDATED` / `NEW` / `REMOVED`) を翻訳に反映してから `sync-mark.py` でマークする。マークはファイル単位でだけ行う (ブロック単位のマークはない)

ルール 1-3 により、英語スナップショットと日本語ファイルのブロック構造が 1:1 で対応し、不変アンカー照合 (5.3) が確実に機能する。ルール 4 により、スナップショットとマニフェストの整合性が常に保たれる。

旧実装は、スナップショットと upstream のブロックを ID (セクション/種別/出現順) で比べていた。セクションの途中に 1 ブロック挿入されると、後ろの同種ブロックの ID が 1 つずつずれ、内容が同じでも「変更」と判定して、別のブロックの旧訳を参考に訳し直していた (2026-12-02 の同期では 13 ページで 36 ブロック)。現在は版間の対応づけ (5.5) で内容から対応を決める。

### 1.4 前提条件

- Python 3.9 以上 (標準ライブラリのみ使用)
- upstream remote が設定されていること:
  ```bash
  git remote add upstream https://github.com/RedHatQuickCourses/ocp-virt-cookbook.git
  git fetch upstream
  ```

---

## 2. ブロック解析アルゴリズム

### 2.1 ブロックの定義

**ブロック** とは、AsciiDoc ファイル内の意味的に独立した最小単位である。ファイルはブロックの線形シーケンスとして解析される。空行はブロック区切りとして扱い、ブロック自体には含めない。

### 2.2 ブロック種別

| ブロック種別 | 開始パターン | 終了条件 | 翻訳対象 |
|---|---|---|---|
| `document_header` | 1行目の `= タイトル` | 連続する `:attr:` 行の末尾まで | タイトルと一部属性値 |
| `section_header` | `^={2,5}\s` | 単一行 | 見出しテキスト (用語集に一致すれば用語集を優先) |
| `prose` | 他の種別に該当しない非空行 | 空行または他の種別の開始 | 全文 |
| `code_block` | `[source,...]\n----` または単独の `----` | 対応する `----` 閉じデリミタ | コメント行のみ翻訳 (コード本体は不変) |
| `literal_block` | `....` | 対応する `....` 閉じデリミタ | 翻訳しない (`synced` なら JA を残す。9.33) |
| `admonition_inline` | `^(NOTE\|WARNING\|IMPORTANT\|CAUTION\|TIP): ` | 空行 | 本文 (キーワードは不変) |
| `example_block` | `[NOTE]\n====` 等、または単独の `====` | 対応する `====` 閉じデリミタ | 内容 (アドモニションキーワードは不変) |
| `table` | `\|===` | 対応する `\|===` 閉じデリミタ | セル内容 |
| `list_item` | `^(\*+\|\.+)\s` または `^.+::` | 空行または同レベル以上の次リスト項目 | テキスト部分 |
| `block_title` | `^\.[A-Za-z　-鿿]` (`.` + 非空白、`....` ではない) | 単一行 | 全文 |
| `block_attribute` | `^\[.*\]$` (source/cols 等の属性行) | 単一行 | 不変 |
| `attribute_entry` | `^:[a-zA-Z].*:` | 単一行 | 値のみ (キーは不変) |

### 2.3 グルーピングルール

- **block_attribute 行** (`[source,yaml]`, `[cols="1,2"]`, `[NOTE]`, `[IMPORTANT]` 等) は、直後のデリミタブロック (code_block, table, example_block 等) と **一体のブロック** として扱う。単独ブロックにはしない。
- **block_title 行** (`.出力例` 等) も同様に、直後のブロックの一部として扱う。
- **リスト継続** (`+` 単独行) は、前のリスト項目ブロックに含める。`+` に続くコードブロック、リテラルブロック、テーブル (`|===`) 等のデリミタブロックも同じリスト項目ブロックの一部とする。

### 2.4 解析ステートマシン

```
状態: NORMAL
  行を読む:
    空行               → 現在のブロックを確定、NORMAL のまま
    ^={1,5} テキスト   → 現在のブロックを確定、section_header を確定
    ^[source,...]      → block_attribute を蓄積、EXPECT_DELIMITED へ
    ^[NOTE] 等         → block_attribute を蓄積、EXPECT_DELIMITED へ
    ^----\s*$          → IN_CODE_BLOCK へ (block_attribute があれば付与)
    ^....\s*$          → IN_LITERAL_BLOCK へ
    ^====\s*$          → IN_EXAMPLE_BLOCK へ (block_attribute があれば付与)
    ^|===\s*$          → IN_TABLE へ (block_attribute があれば付与)
    ^[cols=...]        → block_attribute を蓄積、EXPECT_DELIMITED へ
    ^\[.*\]$ (上記以外)→ block_attribute を蓄積、EXPECT_DELIMITED へ
    ^NOTE: 等          → admonition_inline ブロック開始、NORMAL のまま
    ^.テキスト         → block_title を蓄積、EXPECT_TITLED_BLOCK へ
    その他             → prose または list_item ブロックに蓄積

状態: IN_CODE_BLOCK
  ^----\s*$ (対応する閉じ) → ブロック確定、NORMAL へ
  その他                   → code_block に蓄積

状態: IN_LITERAL_BLOCK
  ^....\s*$ (対応する閉じ) → ブロック確定、NORMAL へ
  その他                   → literal_block に蓄積

状態: IN_EXAMPLE_BLOCK
  ^====\s*$ (対応する閉じ) → ブロック確定、NORMAL へ
  その他                   → example_block に蓄積

状態: IN_TABLE
  ^|===\s*$ (閉じ)        → ブロック確定、NORMAL へ
  その他                   → table に蓄積

状態: EXPECT_DELIMITED
  ^----\s*$            → IN_CODE_BLOCK へ (蓄積済み block_attribute を付与)
  ^....\s*$            → IN_LITERAL_BLOCK へ (蓄積済み block_attribute を付与)
  ^====\s*$            → IN_EXAMPLE_BLOCK へ (蓄積済み block_attribute を付与)
  ^|===\s*$            → IN_TABLE へ (蓄積済み block_attribute を付与)
  ^.テキスト            → block_title も蓄積、EXPECT_DELIMITED のまま
  その他                → block_attribute を単独ブロックとして確定、行を再処理

状態: EXPECT_TITLED_BLOCK
  ^----\s*$            → IN_CODE_BLOCK へ (蓄積済み block_title を付与)
  ^====\s*$            → IN_EXAMPLE_BLOCK へ (蓄積済み block_title を付与)
  ^....\s*$            → IN_LITERAL_BLOCK へ (蓄積済み block_title を付与)
  ^|===\s*$            → IN_TABLE へ (蓄積済み block_title を付与)
  ^[source,...] 等     → block_attribute も蓄積、EXPECT_DELIMITED へ
  ^[NOTE] 等           → block_attribute も蓄積、EXPECT_DELIMITED へ
  ^\[.*\]$ (上記以外)  → block_attribute も蓄積、EXPECT_DELIMITED へ
  その他                → block_title を単独ブロックとして確定、行を再処理
```

**注意**: 仕様上の `EXPECT_TABLE` 状態 (`[cols=...]` が起点) は `EXPECT_DELIMITED` に統合されている。`[cols=...]` は block_attribute として蓄積され、EXPECT_DELIMITED が `|===` を処理するため、独立した状態は不要である。

**注意**: デリミタ行 (`----`, `....`, `====`, `|===`) は末尾に空白文字が付いていても有効なデリミタとして扱う (`\s*$`)。upstream のファイルに末尾空白付きデリミタが存在するケースが確認されている (例: `creating-managing-storage-class.adoc` L82)。

**リスト継続中のデリミタブロック**: `+` (リスト継続) の後に出現する `----`, `....`, `|===` はそれぞれ対応する閉じデリミタまでを list_item ブロック内に含める。テーブル (`|===`) も同様に、開き・閉じデリミタとその間の全行を list_item ブロックの一部として蓄積する。

**EOF でのブロック確定**: ファイル末尾に到達した時点で IN_CODE_BLOCK, IN_LITERAL_BLOCK, IN_EXAMPLE_BLOCK, IN_TABLE の各状態にある場合は、蓄積中の内容を対応するブロック種別 (code_block, literal_block, example_block, table) として確定する。内容をサイレントに破棄してはならない。

### 2.5 このリポジトリで確認されたパターンへの対応

| パターン | 出現例 | 処理 |
|---|---|---|
| ラベルなし `----` ブロック | `cpu-pinning.adoc` L85-88 | `code_block` として扱う (block_attribute なし) |
| `<<EOF` ヒアドキュメント内の YAML | `cpu-pinning.adoc` L59-74 | `----` 内部は解析しない。全体が1つの code_block |
| `.出力例` ブロックタイトル | `static-ip-configuration.adoc` L276 | block_title として直後のブロックに付与 |
| 定義リスト (`xref:...[]::`) | `getting-started/pages/index.adoc` L28-47 | `list_item` として処理 |
| `[cols=...,options="header"]` テーブル | `cpu-pinning.adoc` L29-40 | block_attribute + table を一体ブロック化 |
| 番号付きリスト (`. テキスト`) | `performance/pages/index.adoc` L42-45 | `list_item` (`.` の後に空白で判定) |
| `[IMPORTANT]` / `[NOTE]` + `====` ブロック | `linux-bridges.adoc` L49-54, `api-component-overview.adoc` L533-537 | block_attribute + example_block を一体ブロック化。`====` は `^====\s*$` で判定 (テキスト付きの `==== 見出し` はセクションヘッダー) |
| block_attribute + block_title + `====` ブロック | `layer2-secondary.adoc` L184-202 | block_attribute (`[NOTE]`) + block_title + example_block を一体ブロック化 |
| `[#anchor-id]` ショートハンドアンカー | `installing-qemu-guest-agent.adoc` (14箇所), `hotplug-volumes-interfaces.adoc` (2箇所) 等 | block_attribute として蓄積。直後がデリミタブロックでなければ単独ブロックとして確定 |
| `[[anchor-id]]` スタンドアロンアンカー | `lvm-operator.adoc` L287, `dual-stack-vms.adoc` L391 | 同上。`^\[.*\]$` にマッチするため block_attribute として処理 |
| `[start=N]` リスト継続属性 | `install-openshift-virtualization.adoc` L146 | 同上。直後のリスト項目に対する属性 |

---

## 3. ブロック ID 体系

### 3.1 設計方針

ブロック ID は **行番号に依存せず**、ファイル内容から決定論的に生成する。軽微な編集 (誤字修正等) で ID が変化しないようにする。

### 3.2 ID 構成

```
<section_path>/<block_type>/<ordinal>
```

- **section_path**: ブロックを囲むセクション見出しの階層パス。アンカー ID (`[[anchor_id]]`) があればそれを使用し、なければ見出しテキストの slug 化した文字列を使用する。最初のセクション見出し以前のブロックは `_root` とする。
- **block_type**: 2.2 で定義した種別名
- **ordinal**: 同一セクション内で同一種別のブロックの出現順序 (0始まり)

### 3.3 具体例

`modules/performance/pages/cpu-pinning.adoc` の場合:

```
_root/document_header/0           ← L1-2: "= 仮想マシン向けの専用 CPU 配置" + ":navtitle:"
概要/prose/0                      ← L6-8: 概要の第1-2段落
前提条件/list_item/0              ← L12: "* OpenShift Virtualization..."
前提条件/list_item/1              ← L13: "* クラスター管理者..."
...
専用-cpu-配置の理解/prose/0        ← L20-22: 説明段落
専用-cpu-配置の理解/prose/1        ← L24-27: 要件リスト前の段落
専用-cpu-配置の理解/table/0        ← L29-40: 比較テーブル
ステップ-1-cpu-manager.../code_block/0  ← L48-51: 最初のコマンド
ステップ-1-cpu-manager.../admonition_inline/0  ← L53: NOTE:
```

### 3.4 slug 化ルール

セクション見出しテキスト (英語または日本語) を ID に変換する際のルール:

1. `[[anchor_id]]` がある場合はそれをそのまま使用 (最優先)
2. ない場合、見出しテキストから:
   - 先頭の `=` 記号とスペースを除去
   - 全角英数字を半角に変換
   - 小文字化
   - 空白を `-` に置換
   - `[a-z0-9぀-鿿-]` 以外の文字を除去
   - 50文字で切り詰め
3. 同じページで、同じセクションパスが 2 回目以降に現れた場合 (同じ親の下の同名の見出し、slug の衝突) は、その階層の slug の末尾に `~2`、`~3` ... を付ける (例: 2 つ目の `== Setup` は `setup~2`)。付けた結果が、ページ内の明示アンカーやそれまでに使ったパスと同じになる場合は、衝突しない最小の番号を使う。ブロック ID の重複は解析の時点で検査し、それでも重複があれば (想定外の入力)、書き込みの前にそのファイルを保留 (`HOLD`) にして、重複した行を報告する。配下のセクションパスもこれを引き継ぐ。旧実装は付けなかったため、見出しのたびに出現順を数え直すと、2 つの `setup/prose/0` ができ、マニフェストの辞書で後のブロックが前のブロックを上書きした。2026-12-09 時点の 103 ファイルには衝突がないため、既存の ID は変わらない

### 3.5 安定性の特性

| 変更内容 | ID への影響 |
|---|---|
| ブロック内の文章修正 | 影響なし (ID はブロックの位置と種別で決まる) |
| 同一種別のブロック追加 | 追加位置以降の ordinal がずれる |
| セクション見出し変更 | そのセクション内の全 ID が変わる |
| 異なる種別のブロック追加 | 影響なし (ordinal は種別ごと) |

このため、ブロック ID は **1 つの版の中でだけ** ブロックを指す。スナップショットの ID と upstream の ID は、文字列が同じでも同じブロックとは限らない (例: セクションの先頭の段落 A が削除された `A B → B` では、スナップショットの `/prose/0` は削除された A、upstream の `/prose/0` は残った B)。版をまたぐ対応は ID ではなく版間の対応づけ (5.5) で決め、旧 ID と新 ID を別々に持つ。

マニフェストのキーはスナップショットの ID であり、`sync-mark.py` がスナップショットを upstream に進めるときに、upstream の ID で辞書を作り直す (7.3)。

---

## 4. ハッシュ計算

### 4.1 対象

各ブロックの **全行の生テキスト** をハッシュ対象とする。block_attribute や block_title がグルーピングされている場合は、それらの行も含める。

### 4.2 正規化

```python
def compute_block_hash(lines: list[str]) -> str:
    normalized = "\n".join(line.rstrip() for line in lines)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
```

- 各行の末尾空白を除去
- 改行 (`\n`) で結合
- SHA-256 の先頭16文字 (64bit) を使用
- 約10,000ブロック規模での衝突確率は無視できる水準 (~1/10^14)

### 4.3 ハッシュ対象外

- ブロック間の空行 (構造的区切りであり内容ではない)
- ブロック ID そのもの
- ファイルパスや行番号などのメタ情報

---

## 5. ブロックの照合アルゴリズム

### 5.1 目的

英語スナップショットのブロックと日本語ファイルのブロックを対応づけ、変更があった英語ブロックに対応する **日本語側の行番号** を特定する (不変アンカー照合、5.2-5.4)。スナップショットと upstream の英語ブロックの対応は、版間の対応づけ (5.5) で求め、二つを合成して使う (5.6)。

### 5.2 不変アンカーの定義

英語と日本語の間で **内容が同一または構造的に同一** な要素:

| 要素 | 不変部分 | フィンガープリント |
|---|---|---|
| セクション見出し | `=` レベル + `[[anchor_id]]` (あれば) | `("section", level, anchor_id_or_None)` |
| コードブロック | コード本体 (コメント行を除くコード行) | `("code", content_hash[:16])` |
| block_attribute | `[source,yaml]` 等の全文 | `("attr", raw_text)` |
| admonition キーワード | `NOTE:`, `WARNING:` 等 | `("admonition", keyword)` |
| テーブル構造 | `[cols=...]` 属性 + `\|===` デリミタ | `("table", cols_attr)` |

### 5.3 照合アルゴリズム

#### パス1: アンカーベースの対応づけ

1. 英語スナップショットと日本語ファイルをそれぞれブロック列に解析する
2. 各ブロックから不変フィンガープリントを抽出する (不変要素を持たないブロックは `None`)
3. 両ファイルのフィンガープリント列に対して **最長共通部分列 (LCS)** を計算する (`difflib.SequenceMatcher` を使用)
4. LCS で一致したペアが、英語ブロックインデックスと日本語ブロックインデックスの対応を確立する

#### パス2: ギャップ内の位置照合

一致したアンカーペア間の「ギャップ」(= アンカーでないブロック群) を、順序を保って対応づける。対応づけるのは同じブロック種別どうし (インライン/ブロック形式のアドモニションは同一視) に限り、スコア合計が最大になる組み合わせを動的計画法で求める。スコアは 1 + 2 × (JA 側の英数字語のうち EN にも現れる割合)。同点の場合は前の位置どうしを対応づける (従来の位置照合と同じ結果)。

種別を見ずに位置だけで対応づけると、JA で欠落したブロックが別種別のブロックと対応づいて欠落を見逃し、upstream で段落が追加された位置以降の対応がずれて、訳が存在するブロックを欠落と誤判定する。英数字語 (製品名・リソース名・コマンド・数値) は訳文にもそのまま残るため、位置の補正に使える。

なお、xref 先・URL・画像・include 先を含む prose / list_item は、それらの参照 (ソート済み) をフィンガープリント `("refs", block_type, refs)` としてパス 1 のアンカーに使う。

```
EN: [anchor_A] [prose_1] [prose_2] [anchor_B]
JA: [anchor_A] [prose_1'] [prose_2'] [anchor_B]
                ↓            ↓
           位置で対応     位置で対応
```

ギャップ内の英語ブロック数と日本語ブロック数が異なる場合は **構造不一致** としてフラグを立てる (→ `validate-structure.py` の守備範囲)。

### 5.4 アンカー密度

このリポジトリのチュートリアルページでは、コードブロックとセクション見出しが平均 5-15 行ごとに出現する。アンカー間のギャップには通常 1-3 個の散文ブロックしか含まれないため、位置照合の信頼性は非常に高い。

インデックスページはコードブロックが少ないが、定義リストの xref パスやセクション見出しがアンカーとして機能する。

### 5.5 版間の対応づけ (スナップショット ↔ upstream)

#### 目的

スナップショット (旧) と upstream の対象版 (新) の英語ブロックを、ID ではなく内容で対応づける。`sync-check.py`、`sync-status.py`、`sync-translate.py`、`sync-mark.py` は同じ関数 (`_lib/en_alignment.py`) を使う。この関数は副作用を持たない (ファイルやマニフェストを読み書きしない)。英語どうしの比較なので、英日の照合 (5.3) とは別に行う。

#### 結果

旧ブロックと新ブロックを、ページ内の出現インデックスの **1 対 1 の組** で対応づける。旧・新のどのインデックスも、組に使われるのは最大 1 回。旧 ID と新 ID は別々に持つ (3.5)。

| 分類 | 意味 |
|---|---|
| `unchanged` | 種別が同じで、全行の内容が一致する (4.2 の正規化後。属性行やタイトル行も含む)。ID (出現順) がずれただけのものもここに入る |
| `edited` | 根拠 (後述) をもって旧ブロックと組にしたが、内容が異なる |
| `added` | 新にだけあるブロック |
| `deleted` | 旧にだけあるブロック |

あわせて次の情報を返す:

- `moved`: 本当に並べ替えられた組 (後述)。挿入・削除で ID がずれただけのものは含めない
- セクションの対応: 旧セクションと新セクションの 1 対 1 の組 (見出しの変更を含む)
- 曖昧な候補: 同じ内容のブロックが複数あり、英語だけでは組み合わせを決められなかった旧・新ブロックの集合 (手順 5)。どう扱うかは日本語を見て決める (5.6)

#### ブロックの所属

各ブロックは 1 つのセクションに属する。見出しブロックは、その見出しが始めるセクションではなく、**親セクション** に属するものとして扱う (パーサの `section_path` とは異なる。3.2)。最初の見出しより前のブロックと最上位の見出しは、仮想のルートセクションに属する。旧と新のルートセクションは常に対応する。セクションの **子** は、そのセクションに直接属するブロック (本文と、直下の見出し) をいう。

#### 手順

1. **完全一致のキー**: 各ブロックのキーを (種別, 正規化した全行) とする。ハッシュ (4.2) は索引に使うが、一致の判定は本文の比較で行う。ブロック間の空行は比較しない (9.27 のレイアウトとして別に扱う)
2. **骨格**: 旧・新のそれぞれでページ内に 1 回だけ現れるキーを組にする (一意な完全一致、`unchanged`)。これらの組を旧インデックスの順に並べ、新インデックスの列の **最長増加部分列** を **骨格** とする。同じ長さの候補が複数あるときは、新インデックスの列が辞書順で最も小さいものを選ぶ。骨格に入らなかった一意な組には `moved` を付ける (セクションをまたぐ移動も含む)。骨格の前後に番兵 (先頭の前と末尾の後) を置き、骨格の隣り合う 2 組 (番兵を含む) に挟まれた旧・新の範囲を **区間** とする。骨格が空なら、ページ全体が 1 つの区間になる
3. **ページ全体で一意な識別子**: 手順 2 で組にならなかったブロックのうち、種別が同じで、次の識別子のどれかが一致し、その識別子がページ全体の未対応の同じ種別の旧ブロックの中でも新ブロックの中でも 1 つだけのものを、組の候補とする (1 つだけかどうかは種別ごとに数える)。全ての識別子について候補を先に列挙し、旧・新の双方で候補の相手が 1 つだけの組を採用する (`edited`)。相手が複数ある (例: 旧のコード例のアンカーは新の A を、コード本体は新の B を指す) ブロックは組にせず、手順 5-6 の対象からも外す (`deleted` / `added`)。識別子は、参照 (xref の参照先、URL、画像、include 先) の集合 (空の集合は識別子にしない)、明示アンカー (`[[id]]`、`[#id]`。見出しの直前の行にあるアンカーは、パーサでは別の `block_attribute` ブロックになるが、ID の生成 (3.4) と同じく、その見出しの明示アンカーとしても扱う)、コードブロックのコード本体全体 (区切り行の間の全行。`#` のコメント行も含む。タイトルや属性の変更は `edited` になる)。5.3 のコードのフィンガープリントはコメント行を除くため、ここでは使わない。旧と新の両方が明示アンカーを持ち、それが異なる場合は組にしない。旧と新が同じ区間にない組には `moved` を付ける
4. **セクションの対応**: 旧セクションと新セクションを、次の根拠で 1 対 1 に対応づける。
   a. 明示アンカーが同じ
   b. 見出しブロックが手順 2 か 3 で組になった
   c. 子のまとまり: 旧セクションの子のうち手順 2-3 で組になったものの相手がすべて新セクションの子で、新セクションの側も同じ。その組が 2 件以上か、手順 3 の識別子による組を 1 件以上含む。定型の段落 1 つが移動しただけでは対応とみなさない

   根拠が別々の相手を示すセクションや、条件を満たす相手が複数あるセクションは、対応づけない。旧と新の見出しの両方が明示アンカーを持ち、それが異なる場合も対応づけない (子のまとまりの根拠があっても)。対応したセクションの見出しブロックは組にする (テキストが同じなら `unchanged`、異なれば `edited` で、これが見出しの変更 `RENAMED`)。位置だけでは見出しの変更とみなさない (無関係なセクションの削除と追加を見出しの変更と取り違えないため)。子がすべて編集されて根拠がないセクションは対応づけず、旧の見出しを `deleted`、新の見出しを `added` とする。手順 2-3 で組になった見出しブロックでも、そのセクションが対応しなかった場合は組から外し、`deleted` / `added` とする (見出しの組は、セクションの対応と必ず一致させる。区間は手順 2 で決めたものを変えない。外した組の `moved` も消える)。この手順で初めて組にした見出しは、旧と新が同じ区間にない場合に `moved` を付ける
5. **重複する完全一致**: ページ内に 2 回以上現れるキー (例: `vm-export-import.adoc` の 9 個の `Expected output:`) は、手順 2 では組にしない。順序 diff で先に誤った組を作ると、残りが見かけ上「一意」になるため。見出しブロックは対象にしない (見出しの組は手順 4 だけで決める)。区間ごとに、対応するセクションどうし (旧ブロックのセクションと新ブロックのセクションが対応している) の中で次のように組にする:
   - 直前か直後のブロックどうしが手順 2-4 で組になっている候補を **根拠のある候補** とする (この手順で作った組は根拠にしない)。旧・新の双方で根拠のある相手が 1 つだけの組を採用する (例: `X A X B → X B′ X A′` で `A↔A′`、`B↔B′` が確定していれば、各 `X` は直後の項目に合わせて組になる)
   - 残りは、旧と新が同数で、どのブロックにも手順 2-4 で組になった隣 (直前・直後) がない場合に限り、順に組にする
   - それ以外は **曖昧な候補** として、旧と新の集合ごとに返す。曖昧な候補は手順 6 の対象にしない (予約する)。ただし、その区間で旧か新の一方にしか残っていないキーは、決めるべき組み合わせがないため曖昧な候補にせず、手順 6 に渡す
6. **変更されたブロックの組**: 残った見出し以外のブロック (予約したものを除く) を、区間ごとに、対応するセクションどうしの中で組にする (`edited`)。テキストの類似度は使わない (似ていても別の手順であることがあり、判定の確かさを保証できないため)。組にする根拠は次のどちらか:
   a. **識別子の一致**: 種別が同じで、手順 3 の識別子のどれかが一致し、その識別子が、この範囲の未対応の同じ種別の旧ブロックの中でも新ブロックの中でも 1 つだけ (例: `ai-skill-chaining.adoc` で、同じ xref を持つ「前提条件」と「関連資料」の項目は、ページ全体では一意でないが、それぞれのセクションの中では一意)。手順 3 と同じく、全ての識別子について候補を先に列挙し、旧・新の双方で相手が 1 つだけの組を採用する。相手が複数あるブロックは b の対象からも外す
   b. **1 対 1 の位置**: a の後、この範囲に未対応の旧ブロックと新ブロックが、ある種別について 1 つずつだけ残っている (種別ごとに判定する。例: 段落 1 つとリスト項目 1 つが旧・新の双方に残っていれば、段落どうし、リスト項目どうしを組にする)

   旧と新の両方が明示アンカーまたは参照を持ち、それが異なる場合は、a・b に当てはまっても組にしない。複数ブロックの置き換えを先頭から順に組にすることはしない。このため、参照を持たない段落が連続して複数編集された場合は、旧訳を参考にせず新規に訳す
7. **残り**: 組にならなかった旧ブロックを `deleted`、新ブロックを `added` とする

手順 5-6 の組は 1 つの区間の中で作るため、`moved` にはならない。

#### 例

`modules/vm-configuration/pages/index.adoc` で、upstream が `topics` の 8 番目の項目 (`instancetype-preference.adoc` への xref) の文を変え、その直後に `change-vm-instancetype.adoc` の項目を挿入した場合:

| 旧 | 新 | 分類 |
|---|---|---|
| `topics/list_item/0`-`/6` | `topics/list_item/0`-`/6` | `unchanged` |
| `topics/list_item/7` | `topics/list_item/7` | `edited` (手順 3。`instancetype-preference.adoc` の xref がページ全体で一意) |
| — | `topics/list_item/8` | `added` |
| `topics/list_item/8`-`/14` | `topics/list_item/9`-`/15` | `unchanged` (ID がずれただけ。`moved` ではない) |

旧実装は ID で比べたため、`/8`-`/14` の 7 項目も変更と判定し、ずれた旧訳を参考に訳し直していた。

### 5.6 二つの対応の合成

upstream の各ブロックに対応する日本語は、版間の対応 (5.5、新 → 旧) と英日の照合 (5.3、旧 → JA) をつないで求める。`sync-check.py`、`sync-status.py`、`sync-translate.py` は、同じ関数 (`_lib`) でこの合成と、以下の保留・曖昧な候補の判断を行う。

- 英日の照合は、これまでどおりスナップショットと日本語の間で行う (日本語側の欠落や統合済み段落を扱うため。9.26)。版間の対応づけで置き換えない
- JA の余剰 (どの旧ブロックにも対応しない JA ブロック) は出力しない。ただし JA にだけあるアンカー (9.29) は、合成した対応で直後のブロックと一緒に移動する
- 統合済みのブロック (9.26) は、統合先の JA ブロックを分割できれば分割した部分を使う。分割できない場合は、統合先の JA ブロックと、そこに統合された全ての旧ブロックを 1 つのまとまりとして扱う (現行の `classify_unmatched_en_blocks` は統合済みのインデックスだけを返すため、統合先も返すようにする)。まとまりの全員が `unchanged` で、状態が `synced` で、新でも同じ順序で連続している場合に限り、統合先の JA を 1 回だけ出力する (まとまりごと移動した場合も含む。例: `a b c d → c d a b` で `a`、`b` が統合されていれば、`a`、`b` はどちらも `moved` だが、連続して同じ順序なので出力できる)。それ以外 (構成員の 1 つでも削除・編集された、ほかの構成員と離れた、順序が変わった、状態が `synced` でない) は、どう出力しても内容が重複するか欠けるか順序が狂うため、ファイルを **保留** (`HOLD`) にする。保留したファイルは日本語を書き換えず、マークしない。JA の段落を EN に合わせて分けてから再実行する
- 曖昧な候補 (5.5 手順 5) は、候補の旧ブロックについて、JA の本文、付いている JA にだけあるアンカー、統合 (統合先の JA ブロックと、そこに統合された旧ブロックの集合)、翻訳状態 (6.3) を比べる。翻訳状態は、その実行の監査 (MISSING / STALE) を反映した状態を使う (保存の前後で判断が変わらないようにするため)。すべて同じなら、どの組み合わせでも出力は同じなので、順序を保って組にする (多い側の残りは `deleted` / `added`)。1 つでも異なれば組にせず、旧の候補をすべて `deleted`、新の候補をすべて `added` (英語から訳す) とし、新の候補ごとに `REVIEW` の警告を出す (どの手直し済みの訳を動かしたかを英語だけでは復元できないため)

保留と曖昧な候補の判断は、翻訳の前に、スナップショットと現在の日本語から行う。確定処理 (7.3) では判断し直さない (その時点の日本語は既に対象版に合わせて書き換わっているため)。`sync-translate.py` は、翻訳の前に保留と判断したファイルを処理しない。翻訳の前に決めた旧・新の組 (曖昧な候補の解決を含む) は、内部の確定処理に渡し (`synced_at` の引き継ぎに使う)、中断に備えて `writing` の記録にも保存する (9.16)。

check と status での順序は、合成 → 監査 → 曖昧な候補の解決 → 表示 → (check の非 dry-run のみ) 監査の結果の保存。

---

## 6. マニフェスト JSON スキーマ

### 6.1 ファイル位置

```
tools/translation/manifest.json
```

リポジトリ全体で単一のマニフェストファイルを使用する。Git で追跡する。

### 6.2 スキーマ

```json
{
  "version": 2,
  "upstream_remote": "upstream",
  "upstream_branch": "main",
  "files": {
    "<relative_path>": {
      "upstream_path": "<upstream側の相対パス>",
      "upstream_commit": "<スナップショットの英語を取得した upstream のコミット SHA (完全な 40 文字)。sync-init.py と sync-mark.py だけが書く>",
      "initialized_at": "<ISO 8601 タイムスタンプ>",
      "blocks": {
        "<スナップショットのブロック ID>": {
          "type": "<ブロック種別>",
          "en_hash": "<スナップショットの英語のハッシュ (16文字)>",
          "status": "synced | untranslated | stale",
          "reason": "<status が untranslated のときだけ: missing | failed>",
          "synced_at": "<ISO 8601 タイムスタンプ。一度も synced になっていない untranslated のブロックは null>"
        }
      }
    }
  }
}
```

`blocks` のキーと `en_hash` は、常にスナップショット (`originals/<path>`) のブロックと一致する。`sync-check.py` は ID やハッシュを書き換えない。

### 6.3 ステータス値

ステータスは、スナップショットの各ブロックに対する **日本語の状態** を表す。upstream での英語の変化は保存しない。

| ステータス | 意味 |
|---|---|
| `synced` | 日本語にこのブロックの訳がある |
| `untranslated` | 日本語にこのブロックの訳がない。`reason` は `missing` (登録時または監査で欠落を検出。9.26) か `failed` (新規ページの翻訳で API が失敗し、英語のまま書き出した。9.16) |
| `stale` | 日本語に訳はあるが、英語にある属性参照や URL が欠けている古い訳 (9.28) |

`sync-check.py` が報告する英語の変化 (`OUTDATED` = 内容が変わった、`NEW` = 追加された、`REMOVED` = 削除された、`MOVED` = 並べ替えられた) は、毎回スナップショットと upstream から版間の対応づけ (5.5) で計算する。本仕様書で「`outdated` のブロック」「`new` のブロック」と書くときは、この計算結果 (`edited` / `added`) を指す。

旧実装 (version 1) は英語の変化も `outdated` / `new` / `removed` としてマニフェストに保存していた。check の時点でスナップショットの ID のまま状態を書くため、`A B → B` のように削除と ID のずれが重なると、同じ ID に「削除」と「残った別のブロック」の 2 つの意味が生じて記録できなかった。また `new` は「upstream で追加された」と「スナップショットにあるが訳がない」の両方に使われていた。

### 6.4 設計上の決定事項

- **日本語のハッシュは保存しない**: 本システムは「upstream の英語変更を検知する」ことが目的であり、日本語側の変更追跡は git で行う。
- **ブロック ID が辞書キー**: O(1) ルックアップを実現する。キーはスナップショットの ID であり、版をまたぐ対応には使わない (3.5)。
- **英語の変化は保存しない**: check と translate は、固定した対象 SHA (7.2) から同じ対応表を何度でも計算できるため、保存しなくてよい。翻訳の途中経過は進捗ファイル (9.16) に記録する。
- **JSON のキーはソート順で出力**: `json.dump(data, sort_keys=True, indent=2)` により、git diff でのノイズを最小化する。
- **書き込みは原子的に行う**: 一時ファイルに書いてから置き換える (`os.replace`)。中断してもマニフェストが壊れない。
- **キーの数はブロックの数と一致する**: ID の重複は 3.4 の規則 3 で防ぎ、解析の時点で検査する (重複があれば、書き込みの前にそのファイルを保留にする)。確定処理でも、辞書を作る前にブロック数とキー数を比べ、異なればエラーにする。

### 6.4.1 version 1 からの移行

各スクリプトは version 1 のマニフェストを読むと、次の条件をすべて満たす場合に限り version 2 として読み替え、次に書き出すときに `version: 2` で保存する。

- 全ブロックの状態が `synced` または `new`
- 各ファイルの `blocks` のキーと `en_hash` が、スナップショットを現在のパーサで解析した結果と一致する

`new` のブロックは、スナップショットと日本語を監査し直して読み替える (旧実装の check は `MISSING` と `STALE` の両方を `new` にしていたため): 訳がなければ `untranslated` (`reason: missing`)、属性参照や URL が欠けていれば `stale`。どちらでもない `new` (英語のまま残った失敗ブロックか、後から人が直した訳かを区別できない) があれば、移行せずにエラー終了し、そのブロックの ID と行を表示する (手で確かめ、訳があれば旧実装の `sync-mark.py` でマークしてから移行する)。`synced_at` はそのまま引き継ぐ。条件を満たさない場合 (旧実装の `sync-check.py` を実行した後のマニフェストには、`outdated` / `removed` や、upstream の ID で追加された `new` が入っている) はエラー終了し、main のマニフェストに戻すよう案内する: `Error: manifest.json has states written by the old sync-check (outdated/removed). Restore it from main: git checkout main -- tools/translation/manifest.json`。旧実装で部分的に翻訳したブランチは、旧実装で完了させてから移行する。

2026-12-09 時点の main のマニフェスト (103 ファイル、13,739 ブロック、すべて `synced`) は条件を満たすため、スナップショットの再生成や `sync-init.py --force` は不要。

### 6.4.2 マニフェストとスナップショットの整合性の復旧

確定処理 (7.3) は、マニフェストを書いた後でスナップショットを書く。その間で中断すると、マニフェストのファイルの `upstream_commit` と `blocks` は対象版のものになり、スナップショットは前の版のまま残る。各スクリプトは、対象 SHA のツリーを読んだ後、ほかの処理 (監査を含む) の前に、範囲内の各ファイルについて次を確かめる。対象 SHA のツリーにないファイル (削除するもの。9.4) は確かめない。

- スナップショットの内容が `git show <upstream_commit>:<upstream_path>` と全文で一致する: 整合している (ブロック間の空行はハッシュに入らないため、キーとハッシュではなく全文で比べる)
- 一致せず、`blocks` のキーと `en_hash` がその内容の解析結果と一致する: スナップショットの書き込みの前に中断した。スナップショットをその内容で上書きし、`REPAIRED <file> (snapshot restored to <upstream_commit>)` と表示する。`--dry-run` と `sync-status.py` では書き込まず、その内容をメモリ上のスナップショットとして使う
- `upstream_commit` の内容を読めない (fetch していない、など): キーと `en_hash` がスナップショットの解析結果と一致すれば整合しているとみなし、`WARNING` を出す。一致しなければエラー終了する
- どれにも当てはまらない: `Error: <file>: manifest and snapshot disagree` でエラー終了する (手で直すか、main から戻す)

これにより、手動の `sync-mark.py` が中断した場合も、次の check が食い違った組み合わせを監査することはない。

### 6.5 具体例

```json
{
  "version": 2,
  "upstream_remote": "upstream",
  "upstream_branch": "main",
  "files": {
    "modules/performance/pages/cpu-pinning.adoc": {
      "upstream_path": "modules/performance/pages/cpu-pinning.adoc",
      "upstream_commit": "f764df28a1b2c3d4e5f67890abcdef1234567890",
      "initialized_at": "2026-08-12T10:30:00Z",
      "blocks": {
        "_root/document_header/0": {
          "type": "document_header",
          "en_hash": "a1b2c3d4e5f67890",
          "status": "synced",
          "synced_at": "2026-08-12T10:30:00Z"
        },
        "gaiyou/prose/0": {
          "type": "prose",
          "en_hash": "b2c3d4e5f6789012",
          "status": "untranslated",
          "reason": "missing",
          "synced_at": "2026-08-12T10:30:00Z"
        },
        "suteppu-1.../code_block/0": {
          "type": "code_block",
          "en_hash": "c3d4e5f678901234",
          "status": "synced",
          "synced_at": "2026-08-12T10:30:00Z"
        }
      }
    }
  }
}
```

---

## 7. スクリプト仕様

全スクリプトは以下の共通規約に従う:

- shebang: `#!/usr/bin/env python3`
- モジュール docstring を日本語で記述
- `argparse` + `RawDescriptionHelpFormatter` + `__doc__` を description に使用
- 位置引数 `paths` (`nargs="*"`, デフォルト `["modules"]`)
- `--dry-run` フラグ (`action="store_true"`)
- ファイル収集: `_collect_files()` (`glob.glob` + `**/*.adoc`)
- 標準ライブラリのみ使用
- 出力形式: `<ファイル>: <サマリー>` + 最終行にトータル集計

### 7.1 `sync-init.py` — スナップショット + マニフェスト初期化

#### 用途

日本語ファイルを翻訳同期管理の対象として登録する。upstream の英語原文を取得し、スナップショットとして保存し、ブロックハッシュを計算してマニフェストに登録する。

#### 使い方

```bash
# 特定ファイルの初期化
python3 tools/translation/sync-init.py modules/networking/pages/linux-bridges.adoc

# ディレクトリ内の全 .adoc を初期化
python3 tools/translation/sync-init.py modules/networking/

# 全モジュールを初期化 (デフォルト)
python3 tools/translation/sync-init.py

# プレビュー
python3 tools/translation/sync-init.py --dry-run
```

#### 引数

| 引数 | 説明 |
|---|---|
| `paths` (位置, `nargs="*"`) | 日本語ファイルまたはディレクトリ。デフォルト: `["modules"]` |
| `--dry-run` | 変更せずに結果を表示 |
| `--force` | 既にマニフェストに存在するファイルも再初期化 |
| `--upstream-ref` | upstream の git ref。デフォルト: `upstream/main` |

#### 処理フロー

1. 指定された日本語 `.adoc` ファイルを収集
2. 各ファイルについて:
   a. upstream パスを決定 (同一相対パス)
   b. `git show <ref>:<path>` で英語原文を取得
   c. upstream にファイルが存在しなければ警告してスキップ
   d. マニフェストに既存かつ `--force` なしなら警告してスキップ
   e. 英語原文を `tools/translation/originals/<相対パス>` にコピー
   f. 英語原文をブロック解析し、各ブロックのハッシュを計算
   g. 日本語ファイルを英語原文と照合し (9.26)、日本語に対応するブロックがあるものを `status: "synced"`、欠落しているものを `status: "untranslated"` (`reason: "missing"`) としてマニフェストにエントリを作成する (日本語ファイルがなければ全ブロック `untranslated`)
   h. `git rev-parse <ref>^{commit}` で upstream コミット SHA (完全な 40 文字) を記録。英語原文の取得 (b) もこの SHA で行う
3. マニフェストを書き出し

#### 出力例

```
modules/networking/pages/linux-bridges.adoc: initialized (47 blocks)
modules/networking/pages/index.adoc: initialized (23 blocks)

2 files initialized, 70 blocks tracked
```

#### エラー処理

- upstream remote が未設定の場合: `Error: remote 'upstream' not found. Run: git remote add upstream https://github.com/RedHatQuickCourses/ocp-virt-cookbook.git`
- upstream ref が解決できない場合: エラー終了
- `modules/` 配下でないパスが指定された場合: 警告してスキップ

### 7.2 `sync-check.py` — upstream 変更検知

#### 用途

スナップショットと upstream の英語を版間の対応づけ (5.5) で比較し、変更があったブロックを検知する。変更ブロックを不変アンカー照合で日本語ファイルの行番号にマッピングして報告する。あわせて、スナップショットと日本語を照合して訳漏れ (`MISSING`) と古い訳 (`STALE`) を監査する。

#### 使い方

```bash
# 全ファイルをチェック
python3 tools/translation/sync-check.py

# 特定のモジュールのみ
python3 tools/translation/sync-check.py modules/networking/

# upstream を先にフェッチしてからチェック
python3 tools/translation/sync-check.py --fetch

# ブロック単位の英語 diff を表示
python3 tools/translation/sync-check.py --verbose
```

#### 引数

| 引数 | 説明 |
|---|---|
| `paths` (位置, `nargs="*"`) | チェック範囲。デフォルト: `["modules"]` |
| `--fetch` | チェック前に `git fetch upstream` を実行 |
| `--verbose` | 変更ブロックの英語 diff を表示 |
| `--dry-run` | マニフェストを更新しない (レポートのみ) |
| `--upstream-ref` | 比較する upstream の版 (ref またはコミット SHA)。デフォルト: `upstream/main` |

#### 処理フロー

1. マニフェストを読み込む。version 1 なら 6.4.1 の移行
2. **対象版の固定**: `--fetch` があれば `git fetch upstream` を実行してから、`git rev-parse <ref>^{commit}` で完全なコミット SHA を求め、`TARGET` 行に表示する。以降の読み取り (ページの一覧、英語原文) はすべてこの SHA で行い、ref を読み直さない。表示した SHA は `sync-translate.py --upstream-ref` と `sync-mark.py --upstream-ref` にそのまま渡せる
3. **対象ページの列挙**: 対象 SHA のツリー (`git ls-tree -r -z`) の `.adoc` と、マニフェストの各ファイルの `upstream_path` の和集合を、指定パスで絞る。ツリーを読めない場合 (Git のエラー) はエラー終了する (空の一覧として扱うと、全ページが削除されたと誤判定するため)。続いて、マニフェストとスナップショットの整合性を確かめる (6.4.2)
4. 各管理対象ファイルについて:
   a. スナップショットを `tools/translation/originals/<path>` から読み込む
   b. 対象 SHA の英語を `git show <sha>:<path>` で取得する。存在しなければ `DELETED PAGE` として報告する
   c. 両方をブロック解析し、版間の対応づけ (5.5) を行う
   d. スナップショットと日本語を照合し (5.3)、合成する (5.6)
   e. 英語の変化を報告する: `edited` を `OUTDATED` (新 ID。旧 ID が異なれば併記)、`added` を `NEW`、`deleted` を `REMOVED` (旧 ID)、`moved` を `MOVED`、見出しが変わったセクションを `RENAMED` とする。日本語の行番号は旧インデックスから求める。`NEW` の位置は、新で最も近い前 (なければ後) の、日本語に対応のある組から `after ja: L<n>` (`before ja: L<n>`) と表示する。そのような組がない場合や、前後の組の日本語の行が逆順になっている場合 (例: `A B → B X A` の `X`。旧の日本語には「B の後かつ A の前」の位置がない) は `ja: mapping not available` と表示する。ID がずれただけのブロックは数だけ表示する (`7 blocks kept (IDs shifted)`)。ブロックの変化がなく空行だけが変わったページは `layout only` と表示する (9.27)
   f. 監査 (9.26、9.28): `synced` なのに日本語に訳がないブロックを `MISSING`、属性参照や URL が欠けているブロックを `STALE` として報告する。既に `untranslated` / `stale` のブロックも `UNTRANSLATED` / `STALE` として表示する
   g. 曖昧な組や保留 (5.6) があれば `REVIEW` / `HOLD` として表示する
5. 管理対象外の upstream ページ (対象 SHA のツリーにあり、マニフェストにない) を `NEW PAGE` として別セクションで報告する
6. `--dry-run` でなければ、監査の結果だけをマニフェストに書く: `MISSING` のブロックを `untranslated` (`reason: missing`)、`STALE` のブロックを `stale` にする。英語の変化、ID とハッシュ、スナップショット、`upstream_commit` は書き換えない (`sync-mark.py` だけが書く)。このため、check を何度実行しても英語の変化の報告は変わらない。監査の表示は、1 回目の `MISSING` が保存された後の 2 回目では `UNTRANSLATED` になる

非 dry-run の check で監査の結果を保存すると、作業ツリーが変わるため、そのままでは `sync-translate.py` (クリーンな作業ツリーが前提) を実行できない。translate の前に確認するだけなら `--dry-run` を使い、表示された SHA を translate に渡す (translate も同じ監査を行う)。監査の結果だけを残したい場合はコミットしてから translate を実行する

旧実装は ID でスナップショットと upstream を比べ、`outdated` / `new` / `removed` をマニフェストに書いていた (6.3)。また ref を処理の途中で何度も読み直していたため、check で確認した版と translate が翻訳する版が、知らないうちに異なることがあった。

#### 出力例 (デフォルト)

```
TARGET    upstream/main = 9070170b8d74a9f327fa7b90bdc7262254b7267b

modules/vm-configuration/pages/index.adoc: 1 outdated, 1 new
  OUTDATED  topics/list_item/7                 (ja: L52-53)
  NEW       topics/list_item/8                 (after ja: L53)
  7 blocks kept (IDs shifted)

modules/networking/pages/linux-bridges.adoc: 1 outdated, 1 removed, 1 missing
  OUTDATED  overview/prose/0                   (ja: L43-46)
  REMOVED   deprecated-section/prose/0         (ja: L210-212)
  MISSING   test-secondary-network/prose/3

modules/storage/pages/lvm-operator.adoc: synced

NEW PAGE  modules/vm-configuration/pages/change-vm-instancetype.adoc

2 files with changes, 1 file synced, 1 new page
2 blocks outdated, 1 block new, 1 block removed, 1 block missing
```

#### 出力例 (--verbose)

上記に加え、各 OUTDATED ブロックに組になった旧ブロックとの英語 diff を、各 NEW ブロックに英語の全文を追加:

```
  OUTDATED  overview/prose/0  (ja: L43-46)
    --- snapshot
    +++ upstream
    @@ -1,3 +1,4 @@
     The first step is to define a Linux bridge on the cluster nodes
    -using a `NodeNetworkConfigurationPolicy` (`nncp`).
    +using a `NodeNetworkConfigurationPolicy` (`nncp`). This resource
    +is cluster-scoped, meaning it does not reside in any namespace.
```

#### エラー処理

- マニフェスト未作成: `Error: manifest.json not found. Run sync-init.py first.`
- マニフェストにないファイル: "untracked" セクションに表示
- 対象 SHA のツリーを読めない: `Error: cannot list files at <sha>` でエラー終了
- version 1 のマニフェストに旧 check の状態がある: 6.4.1 のエラー

### 7.3 `sync-mark.py` — 翻訳反映済みマーク

#### 用途

翻訳者が日本語ファイルを upstream の対象版に合わせて更新した後、ファイルを「反映済み」としてマークする。スナップショットを対象版の英語に進め、マニフェストのブロックを対象版の ID で作り直す。マークはファイル単位で行う。

日本語の内容が対象版に合っているかは確認しない (監査で分かるのは、訳の有無と、属性参照・URL の欠けだけ)。日本語を更新してから実行する。

#### 使い方

```bash
# ファイルをマーク (sync-check.py が表示した SHA を渡すと、check と同じ版でマークする)
python3 tools/translation/sync-mark.py modules/networking/pages/linux-bridges.adoc \
  --upstream-ref 9070170b8d74a9f327fa7b90bdc7262254b7267b

# 全管理対象ファイルをマーク
python3 tools/translation/sync-mark.py --all

# プレビュー
python3 tools/translation/sync-mark.py --dry-run
```

#### 引数

| 引数 | 説明 |
|---|---|
| `paths` (位置, `nargs="*"`) | 対象ファイル。デフォルト: `["modules"]` |
| `--all` | 全管理対象ファイルを対象にする |
| `--dry-run` | 変更せずに結果を表示 |
| `--upstream-ref` | マークする upstream の版 (ref またはコミット SHA)。デフォルト: `upstream/main` |

旧実装にあった `--blocks` (ブロック単位のマーク) は廃止した。スナップショットを進めずにファイルの `upstream_commit` だけを進めるため、スナップショットとマニフェストが食い違った。

#### 処理フロー

1. マニフェストを読み込む。`--upstream-ref` を `git rev-parse <ref>^{commit}` で一度だけ完全な SHA に解決し、`TARGET` 行に表示する。以降はこの SHA だけを使う。対象ファイルについて、マニフェストとスナップショットの整合性を確かめる (6.4.2)
2. 各対象ファイルについて、**確定処理** (`finalize_file`) を行う。`sync-translate.py` の内部のマーク (既存ページ、新規ページ、nav.adoc) も同じ処理を使う (7.4 ステップ 8h):
   a. スナップショット、対象 SHA の英語、日本語を読み込む。新規ページ (マニフェストにもスナップショットにもない) は旧側を空として扱う
   b. 旧・新の組を決める (e の `synced_at` の引き継ぎにだけ使う)。`sync-translate.py` からは、翻訳の前に決めた組 (曖昧な候補の解決を含む。5.6) を受け取って使う。手動の mark では版間の対応づけ (5.5) を行い、曖昧な候補は組にしない (引き継がない)。保留と曖昧な候補の判断 (5.6) はしない。その判断は旧版の英語と日本語の組で行うもので、この時点の日本語は既に対象版に合わせて書き換わっているため
   c. 対象版の英語と日本語を監査する (9.26、9.28)。手動の mark では、手で直した日本語をそのまま監査する
   d. 対象版のブロック ID をキーとする新しい `blocks` を作る。各ブロックの状態は監査の結果で決める: 訳がなければ `untranslated` (`reason: missing`)、属性参照や URL が欠けていれば `stale`、それ以外は `synced`。`sync-translate.py` から翻訳に失敗したブロックの一覧を渡された場合 (新規ページのみ。9.16)、それらは `untranslated` (`reason: failed`) にする (英語のまま書き出した訳は、監査では訳があるように見えるため)
   e. `synced_at`: b の組で `unchanged` の組になり、状態が前と同じブロックは、旧ブロックの値を引き継ぐ。それ以外で `synced` になったブロックは確定の時刻 (`sync-translate.py` では `writing` に記録した時刻。中断して後日確定しても、中断しなかった場合と同じ値にするため。手動の mark では現在時刻)。それ以外の `untranslated` / `stale` のブロックは、組になった旧ブロックの値 (なければ `null`)
   f. ファイルの `blocks` を新しい辞書で置き換え (削除されたブロックの旧 ID は残らない)、`upstream_commit` を対象 SHA にして、マニフェストを書き出す (原子的に。6.4)。その後でスナップショットを対象版の英語で上書きする。並べ替えや空行の変更だけで、訳したブロックがないファイルも同じように進める
   g. 確定処理は途中で中断してもやり直せる。マニフェストを書いた後、スナップショットを書く前に中断した場合は、次にいずれかのスクリプトがマニフェストを読んだときに、整合性の復旧 (6.4.2) がスナップショットを書く (d-e は旧スナップショットを使うため、スナップショットより先にマニフェストを書く)
   h. 手動の mark で、プログレスファイル (9.16) にそのファイルの復旧エラーがある場合は、確定の後に `mark_confirmed` (対象 SHA と日本語のハッシュ) を記録する

旧実装は、既存のキーのうち `outdated` / `new` のものにだけ新しいハッシュを入れていた。ID がずれたブロックは旧キーと旧ハッシュのまま残るため、ID のずれを扱えなかった。

#### 出力例

```
TARGET    upstream/main = 9070170b8d74a9f327fa7b90bdc7262254b7267b
modules/vm-configuration/pages/index.adoc: marked (45 blocks)
  SYNCED    topics/list_item/7  (outdated)
  SYNCED    topics/list_item/8  (new)
  43 blocks kept (7 IDs shifted)

1 file updated, 2 blocks synced
```

### 7.4 `sync-translate.py` — AI による自動翻訳

#### 用途

upstream の対象版でのブロックの変化 (`OUTDATED` / `NEW` / `REMOVED`、7.2) と、未訳・古い訳 (`untranslated` / `stale`) を Gemini API で日本語ファイルに反映する。変わっていないブロックの訳はそのまま残す。翻訳作業は main ブランチから作成した新規ローカルブランチ上で行い、人間がレビューできる状態で停止する (`git add` / `git commit` / `git push` は行わない)。

#### 使い方

```bash
# 全管理対象ファイルを upstream/main に合わせて翻訳
python3 tools/translation/sync-translate.py

# sync-check.py が表示した版に合わせて翻訳 (check の後に upstream が進んでも、check と同じ版で翻訳する)
python3 tools/translation/sync-translate.py --upstream-ref 9070170b8d74a9f327fa7b90bdc7262254b7267b

# モデルを指定
python3 tools/translation/sync-translate.py --model gemini-2.5-pro

# dry-run (翻訳対象のブロックを API で翻訳するが、ファイルには書き込まず、ブランチも作成しない。訳文は表示されず、ブロック ID だけが表示される)
python3 tools/translation/sync-translate.py --dry-run

# ブランチ名を指定
python3 tools/translation/sync-translate.py --branch translate/2026-08-12

# 中断した翻訳を再開 (最初の実行と同じ版・同じ範囲で続ける)
python3 tools/translation/sync-translate.py --resume
```

#### 引数

| 引数 | 説明 |
|---|---|
| `paths` (位置, `nargs="*"`) | 翻訳対象のファイルまたはディレクトリ。省略時は全管理対象ファイルを処理 |
| `--upstream-ref` | 翻訳する upstream の版 (ref またはコミット SHA)。デフォルト: `upstream/main`。開始時に完全な SHA に固定する |
| `--dry-run` | 翻訳対象のブロックを API で翻訳するが、ファイルへの書き込み・ブランチ作成・マークを行わない。訳文は表示せず、処理したブロック ID だけを表示する (API の料金はかかる) |
| `--model` | Gemini モデル。デフォルト: `gemini-4-hydrogen` |
| `--thinking-level` | thinking level (`low` / `medium` / `high` / `none`)。デフォルト: `low`。`none` は thinkingConfig を送らない |
| `--branch` | 作成するブランチ名。デフォルト: `translate/<YYYY-MM-DD>` (実行日) |
| `--resume` | 中断した翻訳を再開する。既存の translate ブランチに切り替え、プログレスファイルに記録した版と範囲で続行する。`paths` と `--upstream-ref` は指定しない (記録と異なればエラー) |

#### 前提条件

- Python 3.9 以上 (標準ライブラリのみ使用、外部パッケージ不要)
- `GEMINI_API_KEY` 環境変数が設定されていること
- 作業ディレクトリがクリーンであること (`git status` で未コミットの変更がないこと)

##### Gemini API キーの設定

1. [Google AI Studio](https://aistudio.google.com/apikey) にアクセスし、API キーを発行する
2. 環境変数に設定する:
   ```bash
   export GEMINI_API_KEY="your-api-key-here"
   ```
3. 永続化する場合はシェルの設定ファイル (`~/.zshrc`, `~/.bashrc` 等) に追記する

#### 処理フロー

1. **起動**: `--resume` でない場合は、作業ディレクトリがクリーンであることを確認する (未コミットの変更があればエラー終了)。`--resume` の場合は、まずプログレスファイル (`tools/translation/.translate-progress.json`、9.16) を読み込み (Git 管理外のため、どのブランチにいても読める)、記録したブランチに切り替える。マニフェストはブランチの切り替え (新規ブランチの作成を含む) が済んでから読み込む (整合性の確認 6.4.2 は、ステップ 3 で対象 SHA のツリーを読んだ後に行う)。切り替え前に読むと、起動時のブランチ (例: main) の古いマニフェストで翻訳ブランチの記録を上書きしてしまう
2. `--resume` でない場合: 現在のブランチから新規ローカルブランチを作成し切り替え (`git switch -c <branch>`)。プログレスファイルを初期化し、ブランチ名、モデル、thinking level、範囲を指定したかどうかを記録する。`--resume` では記録したモデルと thinking level を使う (引数で別のものを指定した場合はそれを使い、`NOTE` を出す。キャッシュのキーにモデルが入るため、そのブロックは訳し直しになる)
3. **対象版の固定**: `--resume` でない場合は、`git fetch upstream` の後に `--upstream-ref` を完全なコミット SHA に解決し、正規化した `paths` (範囲) とともにプログレスファイルに記録する。`--resume` の場合は、記録した SHA と範囲を使う。以降のすべての処理 (ページの一覧、英語原文、nav、antora.yml、antora-playbook.yml、アセット、マーク) はこの SHA だけを読み、ref を読み直さない。`TARGET` 行に SHA を表示する。対象 SHA のツリーを読み (読めなければエラー終了)、マニフェストとスナップショットの整合性を確かめる (6.4.2)。再開時に upstream の ref が記録した SHA から進んでいれば、`NOTE upstream/main is now <sha>; this run continues with <記録した sha>` と表示する (新しい変更は、この実行を終えた後の次の実行で反映する)
3a. **中断した書き込みの復旧** (`--resume` のみ): インライン check や処理対象の特定より前に、プログレスファイルで `writing` のファイル (既存ページ、新規ページ、nav.adoc) と、前回の復旧エラーのファイルを、9.16 の規則で片付ける。先に監査すると、書き込みの途中の日本語を古いスナップショットと照合して、誤った状態を書くため
4. **インライン check**: `sync-check.py` と同じ処理 (7.2 の処理フロー 3-6) を、固定した SHA と範囲で行う。マニフェストに書くのは監査の結果 (`MISSING` / `STALE`) だけ。再開時も毎回行う (英語の変化を保存しないので、何度行っても結果は同じ。確定済みのファイルはスナップショットが対象版になっているため、変化なしになる)。旧実装の `sync_check_done` は廃止した
5. **upstream 新規ページ・モジュール**: 対象 SHA のツリーにあり、マニフェストにも日本語リポジトリにもない `.adoc` ページを、全ブロック翻訳して新規作成する (後述の「新規ファイル翻訳」)。マニフェストにないが日本語ファイルがあるページ (手で訳したものなど) は上書きせず、`UNTRACKED <file> (JA exists; register it with sync-init.py)` と報告して飛ばす (書き出した後、登録の前に中断した新規ページは、3a でプログレスファイルの記録から片付くため、ここには来ない)。新規モジュールでは、ディレクトリ構造を作成し、`antora.yml` に追加する (ステップ 10、9.15)。`nav.adoc` はステップ 9 で作る。新規ページは、日本語を書き出した後の確定処理 (7.3) で初めてスナップショットとマニフェストに登録する。翻訳に失敗したブロックは英語のまま書き出し、確定処理に失敗の一覧を渡して `untranslated` (`reason: failed`) で登録する (9.16)
6. **upstream で削除されたページ・モジュール**: 範囲内のマニフェストの `upstream_path` のうち、対象 SHA のツリーにないものについて、日本語ファイル (あれば)、スナップショットを削除し、最後にマニフェストのエントリを取り除く (9.4)。モジュール全体が削除された場合はディレクトリごと削除し `antora.yml` からも除去する (9.15)。upstream に一度も存在しなかった日本語独自ファイルも同様に削除する (9.12)。ツリーを読めない場合はエラー終了する (7.2)
7. **処理対象の特定**: 範囲内の管理対象ページ (`nav.adoc` を除く) のうち、次のどれかに当てはまるものを処理する。版間の対応づけで `edited` / `added` / `deleted` / `moved` か見出しの変更がある、対象版の英語がスナップショットと異なる (空行だけの変更を含む。9.27)、`untranslated` / `stale` のブロックがある。確定済みのファイルは、スナップショットが対象版になっているため、未訳・古い訳が残っている場合 (新規ページの失敗ブロックなど) だけが対象になる。ただし、この起動のステップ 3a・5 で登録・確定したファイルは対象にしない (失敗したブロックは次の起動で訳す。同じ起動で訳し直すと、結果が処理の順序に左右されるため)。英語の変化も未訳もなく、JA の余剰 (5.6) だけがあるページは処理しない (`validate-structure.py` が報告する)
8. **既存ページの更新**: 各ファイルについて:
   a. スナップショット (`originals/<path>`)、対象 SHA の英語 (`git show <sha>:<path>`)、日本語ファイルを読み込む。初回はスナップショットと日本語のファイルハッシュをプログレスファイルに記録する。再開時に記録と異なれば (再開前に手で直した場合など)、`NOTE` を出して対応を計算し直す
   b. 版間の対応づけ (5.5)、英日の照合 (5.3)、合成 (5.6) を行う。保留 (`HOLD`) になったファイルは書き換えず、マークしない
   c. 対象版の各ブロックの扱いを、版間の分類と旧ブロックの状態の組み合わせで決める:

      | 版間の分類 | 旧ブロックの状態 | 扱い |
      |---|---|---|
      | `unchanged` | `synced` | **保持**: 現在の日本語をそのまま使う。AI API は呼ばない。見出し、コードブロック (9.19)、リテラルブロック (9.33) も同じ。後から加えてよい変更は「保持したブロックへの変更」(後述) に限る |
      | `unchanged` | `stale` | **訳し直し**: 現在の訳をもとに英語に合わせて更新するプロンプト (`_build_refresh_prompt`、9.28) |
      | `unchanged` | `untranslated` | **新規翻訳**: `new` 用プロンプトで英語から訳す |
      | `edited` | `synced` | **更新**: `outdated` 用プロンプト。旧英語は組になった旧ブロック、現在の日本語訳はその旧ブロックの JA。JA が旧英語の訳として妥当でなければ (`_ja_reference_fits`、9.30)、参考にせず英語から訳す |
      | `edited` | `stale` | **更新**: `outdated` 用プロンプトに、属性参照と URL を英語と同じ表記で含める指示 (9.28) を加える |
      | `edited` | `untranslated` | **新規翻訳**: 英語から訳す (英語のまま残った失敗ブロックを「現在の日本語訳」として渡さない) |
      | `added` | — | **新規翻訳** |
      | `deleted` | — | 出力しない (AI API は呼ばない) |

   d. コードブロック: `code_block` は upstream 原文をベースに、タイトルとコメント行 (`#` で始まる行) のみ日本語にする (コード本体は不変。9.19)。`literal_block` および `block_attribute` は AI API を呼び出さず、upstream 原文を使用する (保持する `literal_block` は JA を残す。9.33)
   e. **AI の呼び出しとキャッシュ**: 訳すブロックをバッチにまとめて呼び出す (9.21.2)。成功した結果は、バッチごとにプログレスファイルのキャッシュに保存する (原子的に)。キーは、対象 SHA、ファイル、新ブロックの ID、種類 (本文 / タイトル / コメント / 重複の訳し直し)、入力のダイジェスト。ダイジェストは、そのブロックの入力 (組になった旧英語、新英語、参考にした JA、セクション名、前後の JA) と、プロンプトの指示部分 (用語集を含む)、モデル名、thinking level から計算する。呼び出す前にキャッシュを引き、キーが一致する結果があれば API を呼ばずに使う。入力が変われば (旧訳や前後の訳が変わった場合も) キーが変わるため、以前の結果は使わない。バッチの応答を解析できず、ブロックごとの呼び出し (9.21) で成功した場合は、成功として扱う
   f. **失敗の扱い**: API エラー、応答の解析の失敗 (ブロックごとの呼び出しでも失敗したもの)、コードブロックのタイトルの翻訳の失敗、重複の訳し直し (9.30) の失敗は、そのファイルの失敗として数える。1 つでも失敗したファイルは **日本語を書き換えず、マークもしない**。成功した結果はキャッシュに残り、`--resume` (または次回の実行) で再利用する。`INCOMPLETE <file> (<n> blocks failed; JA left unchanged)` と表示する。旧実装は失敗ブロックを英語のまま新しい順序で書き出し、スナップショットは古い順序のまま残したため、再開時に旧訳の取り違えが起きた
   g. **組み立て**: すべて成功したら、対象版の順にブロックを並べる (ブロック間の空行は EN に合わせる。9.27。JA の余剰は出さず、JA にだけあるアンカーは直後のブロックと一緒に移動する。5.6、9.29)。今回訳したブロックにだけ、用語の自動修正 (`_TERM_FIXES`、9.34)、書式整形 (`_lib/formatting.py`: `convert-fullwidth-parens.py` → `add-jp-lat-spaces.py` → `add-link-macro.py` の順。全角括弧の半角化を先にしないと、半角化した括弧の前後にスペースが入らない。`add-link-macro.py` は読点などの直後にあってリンクにならない URL に `link:` を付ける)、重複した訳の訳し直し (9.30) を行う。続いてファイル全体に構文の補修を、次の順に行う: アドモニションキーワードを英語に戻す (9.20)、見出しレベル (9.22 対策 1・9.25)、セクション重複の除去 (9.22)、ページ内参照の修復 (9.29)、最後に setext 見出しを防ぐ `[source,text]` (9.36。行の長さで決まるため、日本語を変える処理をすべて終えてから行う)
   h. **書き出しと確定**: 最終的な内容のハッシュ、翻訳の前に決めた旧・新の組、確定に使う時刻を `writing` としてプログレスファイルに記録してから、日本語ファイルを書き出し (原子的に)、確定処理 (7.3 の処理フロー 2) を対象 SHA で行う。確定したら `finalized` を記録する。確定の後に、このファイルを書き換える処理はない (ステップ 11 は対象外)
9. **nav.adoc の同期**: 範囲内の各モジュールの `nav.adoc` を対象 SHA と比較し、差分を反映する (9.13)。nav.adoc を書くのはこのステップだけ (新規モジュールの nav.adoc の作成を含む)。nav.adoc はステップ 7-8 のページの処理を通さない。xref の表示テキスト (`[]` 内) の翻訳に失敗したモジュールは、nav.adoc を書き換えずに失敗として数える。成功したら、ステップ 8h と同じく `writing` を記録してから書き出し、マニフェストで管理している nav.adoc を確定処理でマークする
9a. **アセットの同期**: 範囲内のモジュールの `attachments/` と `images/` を対象 SHA と比較し、追加・更新・削除を行う (9.11)。ページの処理の有無にかかわらず行う。日本語版で生成するファイル (`_JA_GENERATED_ASSETS`: `modules/appendix/attachments/ocp-virt-cookbook_ja.pdf`) は削除しない。モジュールの削除 (ステップ 6) でも残し、`WARNING <file> kept (generated by CI); check the PDF output path` を出す (CI の出力先を見直す必要があるため)。対象 SHA のツリーにあるパスの取得 (`git show`) に失敗した場合は、削除と区別してエラーにする (現行の `git_show` は失敗をすべて `None` で返すため、存在しないことと区別できるようにする)
10. **antora.yml の同期**: 対象 SHA の `antora.yml` と比較し、`nav` セクションに、範囲内のモジュールの追加・削除を反映する。`name` フィールドなどリポジトリ固有の値は変更しない
10a. **antora-playbook.yml の同期**: 範囲を指定しない実行でだけ (`--resume` では記録した「範囲を指定したかどうか」で決める)、対象 SHA の `antora-playbook.yml` をベースに、JA 固有フィールド (`site.start_page` のコンポーネント名、`asciidoc.attributes.build-date`) のみ上書き保持して同期する (9.14.1)
11. **既存翻訳の事後補正** (9.20): 範囲内のページのうち、今回処理しなかったページ (ステップ 5・8 で書いたページ、`INCOMPLETE`・`HOLD`・復旧エラーのページを除く) で、日本語になったアドモニションキーワードを英語に戻し、内容を失わないセクション重複を除く (構文の補修)。内容が変わったファイルには、書き出す前に最後に setext 見出しを防ぐ `[source,text]` の補完 (9.36) を行う。保持した見出しで用語集と異なるものは `TERMCHECK ... (heading)` として報告する。今回処理したファイルに残った用語の問題を `TERMCHECK` で表示する
12. 失敗 (`INCOMPLETE`)、保留 (`HOLD`)、復旧エラー (9.16) がなければ、プログレスファイルを削除する。あれば残し、`--resume` での再開を案内する
13. 完了メッセージを表示 (レビュー手順のガイドを含む)

処理するページがなくても、nav.adoc、antora.yml、antora-playbook.yml、アセットに差分があれば、ステップ 9-10a を行う。`No changes found. Nothing to translate.` を表示して終了するのは、これらのどれにも差分がない場合だけ。旧実装は、マニフェストで変化のあるファイルと新規・削除ページがなければ、アセットや antora.yml だけの変更でも早期に終了した。

`INCOMPLETE`・`HOLD`・復旧エラーのページは、どの処理 (ステップ 8-11) でも書き換えない。

##### 保持したブロックへの変更

保持したブロック (8c) の本文は、最終的なファイルまで変えない。加えてよい変更は次のものだけ:

- ブロック間の空行を EN に合わせる (9.27)
- 見出しレベルを EN に合わせる (9.22 対策 1、9.25)
- 内容を失わないセクション重複の除去 (9.22)
- 解決できないページ内参照の修復のためのアンカーの追加と参照の書き換え (9.29)
- setext 見出しを防ぐ `[source,text]` の追加 (9.36)
- 日本語になったアドモニションキーワードを英語に戻す (9.20)

用語の自動修正、書式整形、見出し用語集、重複した訳の訳し直し、コードを EN の行に戻す処理は、保持したブロックには当てない。用語の規則を変えた後で既存の訳に当てるときは `check-terms.py --fix` を使う (9.34)。旧実装はこれらをファイル全体 (書式整形は `modules/` 全体) に当てていたため、変わっていないブロックの訳も書き換わることがあった。

**注意**: ステップ 13 の後、`git add` / `git commit` / `git push` は一切行わない。翻訳結果はワーキングツリー上の未ステージ変更として残る。翻訳者が `git diff` でレビューした後、手動でコミット・プッシュする。

#### プロンプト設計

##### `outdated` ブロック用プロンプト

`edited` のブロック (8c の「更新」) に使う。旧英語は版間の対応づけ (5.5) で組になった旧ブロック、現在の日本語翻訳はその旧ブロックに対応する JA (5.6)。ID が同じブロックではない。

```
あなたは技術文書の翻訳者です。OpenShift Virtualization に関する英語ドキュメントの日本語翻訳を更新してください。

## ルール
- AsciiDoc の構文 (マークアップ、xref、コードブロック参照、リンク等) はそのまま維持すること
- 技術用語 (CLI コマンド、YAML キー、API 名、製品名) は英語のまま残すこと
- AsciiDoc のアドモニションキーワード (NOTE:, WARNING:, IMPORTANT:, TIP:, CAUTION:) は英語のまま維持すること。日本語に翻訳しないこと
- インラインアドモニション (NOTE: テキスト) とブロックアドモニション ([NOTE]\n====) の形式を相互に変換しないこと
- 既存の日本語翻訳のスタイルと文体を維持すること
- 翻訳文のみを出力し、説明や注記は付けないこと

## セクション: {section_title}

## 旧英語 (翻訳元):
{old_english_block}

## 新英語 (更新後):
{new_english_block}

## 現在の日本語翻訳:
{current_japanese_block}

## 指示:
旧英語から新英語への変更点を、現在の日本語翻訳に反映してください。変更がない部分はそのまま維持してください。
```

##### `new` ブロック用プロンプト

`added` のブロックと、`untranslated` のブロック (8c の「新規翻訳」) に使う。前後のブロックは、合成した対応 (5.6) で求めた、前後で最も近い保持ブロックの JA。未訳のブロックや曖昧な組のブロックは使わない。

```
あなたは技術文書の翻訳者です。OpenShift Virtualization に関する英語ドキュメントを日本語に翻訳してください。

## ルール
- AsciiDoc の構文 (マークアップ、xref、コードブロック参照、リンク等) はそのまま維持すること
- 技術用語 (CLI コマンド、YAML キー、API 名、製品名) は英語のまま残すこと
- AsciiDoc のアドモニションキーワード (NOTE:, WARNING:, IMPORTANT:, TIP:, CAUTION:) は英語のまま維持すること。日本語に翻訳しないこと
- インラインアドモニション (NOTE: テキスト) とブロックアドモニション ([NOTE]\n====) の形式を相互に変換しないこと
- 以下の前後のブロックの文体に合わせること
- 翻訳文のみを出力し、説明や注記は付けないこと

## セクション: {section_title}

## 前のブロック (文体参考):
{previous_japanese_block}

## 翻訳対象の英語:
{new_english_block}

## 後のブロック (文体参考):
{next_japanese_block}
```

##### コードブロックの扱い

コードブロック (`code_block`) のコメント行 (`#` で始まる行) は翻訳対象とし、コード本体は不変とする。`literal_block` および `block_attribute` は翻訳しない。以下のルールで処理する:

- **コードブロック (`code_block`)**: 保持するブロックは現在の日本語をそのまま使う (AI API は呼び出さず、EN の行にも戻さない)。更新・新規翻訳のブロックは、コード本体 (コマンド、YAML キー・値、変数、出力) に upstream の行を使い、タイトルとコメント行だけを日本語にする。コメントは AI API で翻訳する (既存の訳があれば参考にする)。詳細は 9.19。
- **リテラルブロック (`literal_block`)**: AI API は呼び出さない。保持するブロックは現在の日本語をそのまま使う (図で訳した本文や、JA で直した桁揃えを残す。9.33)。更新・新規翻訳のブロックは upstream の英語原文を使う (訳し直しは手で行う)。
- **block_attribute**: upstream の英語原文をそのまま使用する。
- **リスト項目の中のコードブロック** (`+` の後): リスト項目ごと AI API で翻訳した後、コードを upstream の行に戻す (9.32)。保持するリスト項目は、中のコードブロックも含めて現在の日本語をそのまま使う。

コードブロック翻訳用プロンプトでは、コメント (`#` で始まる行と、行末の `#` 以降) のみを翻訳し、それ以外の部分は一切変更しないことを明示的に指示する。

##### 新規ファイル翻訳 (処理フロー ステップ 5)

対象 SHA に存在するが日本語リポジトリに存在しないファイルは、ファイル全体を翻訳して新規作成する。処理手順:

1. 対象 SHA の英語ファイルをブロック解析
2. 各ブロックを種別に応じて処理 (AI の呼び出しはステップ 8e と同じくキャッシュを使う):
   - コードブロック (`code_block`): コメント行とタイトルのみ翻訳 (コード本体は不変。9.19 参照)
   - リテラルブロック / block_attribute: 英語原文をそのままコピー
   - セクション見出し / 散文 / リスト / テーブル等: AI API で翻訳
3. ステップ 8g と同じく組み立てる (用語の自動修正、書式整形、構文の補修。失敗したブロックは英語のまま)
4. 内容のハッシュ、新規ページであること、失敗したブロックの新 ID、確定に使う時刻を `writing` としてプログレスファイルに記録してから、日本語ファイルとして `modules/<module>/pages/` に書き出す
5. 確定処理 (7.3 の処理フロー 2。旧側は空) で、スナップショットとマニフェストに登録する。失敗したブロックは `untranslated` (`reason: failed`) になる
6. 対応する `attachments/` および `images/` 配下のファイルは、ステップ 9a でコピーする

既存ページと違い、新規ページは失敗したブロックがあっても書き出す。最初から対象版の順序で書くため、スナップショットとの食い違いが起きない。

```
あなたは技術文書の翻訳者です。OpenShift Virtualization に関する英語ドキュメントを日本語に翻訳してください。

## ルール
- AsciiDoc の構文 (マークアップ、xref、コードブロック参照、リンク等) はそのまま維持すること
- 技術用語 (CLI コマンド、YAML キー、API 名、製品名) は英語のまま残すこと
- AsciiDoc のアドモニションキーワード (NOTE:, WARNING:, IMPORTANT:, TIP:, CAUTION:) は英語のまま維持すること。日本語に翻訳しないこと
- インラインアドモニション (NOTE: テキスト) とブロックアドモニション ([NOTE]\n====) の形式を相互に変換しないこと
- 翻訳文のみを出力し、説明や注記は付けないこと
- 自然な日本語で、技術的に正確な翻訳を行うこと

## 翻訳対象の英語:
{english_block}
```

#### 出力例

```
BRANCH      Created branch 'translate/2026-08-13' from main
TARGET      upstream/main = 9070170b8d74a9f327fa7b90bdc7262254b7267b
CHECKED     2 files with changes, 24 new pages

NEW FILE    modules/agentic-vm-management/pages/index.adoc (32 blocks translated)
NEW FILE    modules/agentic-vm-management/pages/getting-started.adoc (48 blocks translated)
  ...
COPIED      modules/agentic-vm-management/attachments/getting-started/mcps.json
DELETED     modules/LABENV/pages/index.adoc (no upstream counterpart)

modules/networking/pages/linux-bridges.adoc:
  TRANSLATED  overview/prose/0  (outdated)
  TRANSLATED  create-net-attach-def/prose/2  (outdated)
  TRANSLATED  create-net-attach-def/code_block/1  (code block comments translated)
  TRANSLATED  test-secondary-network/prose/3  (new)
  REMOVED     deprecated-section/prose/0  (removed from upstream)
  KEPT        52 blocks (3 IDs shifted)
  FINALIZED   linux-bridges.adoc
modules/vm-configuration/pages/index.adoc:
  INCOMPLETE  1 block failed; JA left unchanged

IMAGE SYNC  modules/networking/images/layer2-secondary-topology.png: copied from upstream
IMAGE SYNC  modules/performance/images/performance-tuning-ladder.svg: copied from upstream
  ...
ASSET SYNC  modules/networking/attachments/linux-bridges/bridge-demo-vm.yaml: updated from upstream
ASSET SYNC  modules/networking/attachments/linux-bridges/linux-bridge-nad.yaml: updated from upstream
  ... (17 attachment files updated)
NAV SYNC    modules/getting-started/nav.adoc: +4 xref lines added
NAV SYNC    modules/networking/nav.adoc: +3 xref lines added
NAV SYNC    modules/agentic-vm-management/nav.adoc: created (new module)
ANTORA      antora.yml: +1 module added (agentic-vm-management)

24 new files translated, 1 file updated, 1 file incomplete, 3 blocks translated, 1 code block comments translated, 1 block removed, 52 blocks kept, 16 images copied, 17 attachments updated
1 file incomplete. Successful translations are saved; rerun with --resume to retry the failed blocks.

Review your changes:
  git diff
  git diff --stat
When satisfied, commit and push manually.
```

#### 出力例 (--resume)

```
RESUME      Resuming on branch 'translate/2026-08-13' (5 files already finalized)
TARGET      9070170b8d74a9f327fa7b90bdc7262254b7267b (recorded)
NOTE        upstream/main is now 1a2b3c4d5e6f; this run continues with 9070170b8d74
SKIP        modules/agentic-vm-management/pages/ai-skill-chaining.adoc (already finalized)
SKIP        modules/agentic-vm-management/pages/ai-vm-lifecycle.adoc (already finalized)
  ...
  TRANSLATING ai-vm-rebalance.adoc (134 blocks, 120 cached)..........
NEW FILE    modules/agentic-vm-management/pages/ai-vm-rebalance.adoc (134 blocks translated)
  ...
```

#### エラー処理

- 作業ディレクトリがクリーンでない: `Error: Working directory has uncommitted changes. Commit or stash them first.`
- ブランチが既に存在 (`--resume` なし): `Error: Branch 'translate/2026-08-12' already exists. Use --resume to continue, or --branch to specify a different name.`
- `--resume` 時にブランチが存在しない: `Error: Branch 'translate/2026-08-13' not found. Run without --resume to start a new translation.`
- `--resume` 時にプログレスファイルが存在しない: `Error: Progress file not found. The previous run may have completed successfully.`
- API キー未設定: `Error: GEMINI_API_KEY environment variable not set`
- API レート制限 (429): `Retry-After` ヘッダーまたは指数バックオフで待機。3 回連続時はバッチサイズを半減して再試行 (9.21.3 参照)
- API エラー: 既存ページは日本語を書き換えず、マークしない (8g)。新規ページは失敗したブロックを英語のまま書き出し、`untranslated` (`reason: failed`) で登録する。失敗したファイルとブロックの一覧を最後に表示し、プログレスファイルを残す
- `--resume` 時に `paths` や `--upstream-ref` が記録と異なる: `Error: --resume continues the recorded run (<sha>, <paths>). Do not pass different paths or --upstream-ref.`
- 対象 SHA のツリーを読めない: `Error: cannot list files at <sha>` でエラー終了 (削除の判定をしない)
- マニフェスト未作成: `Error: manifest.json not found. Run sync-init.py first.`
- 変更なし (ページ、nav.adoc、antora.yml、antora-playbook.yml、アセットのどれにも差分がない): `No changes found. Nothing to translate.`

### 7.5 `sync-status.py` — 翻訳カバレッジダッシュボード

#### 用途

翻訳状況の全体ダッシュボードを表示する。管理対象ファイルのステータスサマリー、未翻訳ファイルの一覧を出力する。

#### 使い方

```bash
# フルダッシュボード
python3 tools/translation/sync-status.py

# サマリーのみ
python3 tools/translation/sync-status.py --summary
```

#### 引数

| 引数 | 説明 |
|---|---|
| `paths` (位置, `nargs="*"`) | 範囲。デフォルト: `["modules"]` |
| `--summary` | ファイル単位の集計のみ表示 (ブロック詳細なし) |
| `--upstream-ref` | 比較する upstream の版 (ref またはコミット SHA)。デフォルト: `upstream/main` |

#### 処理フロー

1. マニフェストを読み込む
2. `--upstream-ref` を完全なコミット SHA に解決して表示する。以降はこの SHA だけを読む
3. 対象 SHA のツリーの `.adoc` ページと、マニフェストの `upstream_path` の和集合を列挙する (7.2 の処理フロー 3。ツリーを読めなければエラー終了)
4. 各ファイルを、`sync-check.py` と同じ版間の対応づけ (5.5) で分類する:
   - **同期済み**: 英語の変化がなく、全ブロックが `synced`
   - **要反映**: 英語の変化がある。訳すブロックの数 (`outdated` + `new`) と、削除・並べ替え・空行だけの変化を分けて表示する。並べ替えや空行だけの変化は「要反映、翻訳 0 件」になる
   - **未訳あり**: `untranslated` または `stale` のブロックがある (要反映と重なることがある)
   - **upstream で削除**: マニフェストにあるが、対象 SHA のツリーにない
   - **未管理**: 対象 SHA のツリーにあり、マニフェストに存在しない (未翻訳)
5. 集計を出力

旧実装は upstream に現存するパスだけを調べ、`outdated` と `new` が 0 なら同期済みとしていた。このため、upstream で削除されたページが表示されず、ブロックの削除だけがあったページも同期済みになっていた。

#### 出力例

```
=== Translation Status (upstream/main = 9070170b8d74) ===

管理対象ファイル:      103 / 104 upstream files (99.0%)
同期済み:             100
要反映:                 2
  modules/vm-configuration/pages/index.adoc            1 outdated, 1 new (2 to translate)
  modules/vm-configuration/nav.adoc                    1 new (0 to translate: xref without label)
未訳あり:               1
  modules/networking/pages/linux-bridges.adoc          1 untranslated (missing)
upstream で削除:        0

未翻訳 upstream ファイル:  1
  modules/vm-configuration/pages/change-vm-instancetype.adoc

Total blocks: 13,738 synced / 13,739 tracked (99.9%)
```

### 7.6 `validate-structure.py` — 構造一致バリデーション

#### 用途

英語スナップショットと日本語ファイルのブロック構造が 1:1 で対応していることを検証する。運用ルール (段落の統合・分割・並べ替え禁止) の違反を検出する。

#### 使い方

```bash
# 全管理対象ファイルを検証
python3 tools/translation/validate-structure.py

# 特定ファイルのみ
python3 tools/translation/validate-structure.py modules/networking/pages/linux-bridges.adoc

# CI用: 違反があれば非ゼロ終了
python3 tools/translation/validate-structure.py --strict
```

#### 引数

| 引数 | 説明 |
|---|---|
| `paths` (位置, `nargs="*"`) | 範囲。デフォルト: `["modules"]` |
| `--strict` | 違反があれば終了コード 1 で終了 (CI 用) |

#### 処理フロー

1. 各管理対象ファイルについて:
   a. スナップショット英語を `tools/translation/originals/<path>` から読み込み
   b. 日本語ファイルを `modules/` から読み込み
   c. 両方をブロック解析
   d. セクションごとにブロック種別の数を比較:
      - 一致すれば OK
      - 不一致なら WARNING (どのセクションで何が何個ずれているか)
   e. セクション見出しの順序と階層レベルが一致するか検証
   f. コードブロックのコード本体が同一か検証 (コメント行 `#` は翻訳対象のため比較から除外する)
2. 結果を出力

#### 出力例

```
modules/networking/pages/linux-bridges.adoc: OK (47 blocks)

modules/storage/pages/lvm-operator.adoc: 2 violations
  WARNING  section "prerequisites": EN has 3 prose, JA has 4
           (ja: L15-28 -- paragraph may have been split)
  WARNING  section "step-2": code_block/1 content differs
           (ja: L89 -- code block may have been modified)

1 file with violations, 1 file OK
```

---

## 8. ディレクトリ構成

```
tools/translation/
  README.md                          # 既存 — 同期ツールの使い方を追記
  SYNC-SPEC.md                       # 本仕様書
  add-jp-lat-spaces.py               # 既存
  convert-fullwidth-parens.py         # 既存
  add-link-macro.py                  # 読点などの直後の URL に link: を付ける
  sync-init.py                       # 新規
  sync-check.py                      # 新規
  sync-translate.py                  # 新規 (要 google-genai パッケージ)
  sync-mark.py                       # 新規
  sync-status.py                     # 新規
  validate-structure.py              # 新規
  manifest.json                      # 新規 (自動生成、Git 管理)
  .translate-progress.json           # 翻訳進捗 (対象 SHA、範囲、ファイルごとの段階、訳のキャッシュ。完了時に削除。9.16)
  _lib/                              # 新規 — 共有ライブラリ
    __init__.py
    block_parser.py                  # ブロック解析 (セクション2)
    manifest.py                      # マニフェスト読み書き (セクション6)
    anchor_matching.py               # 不変アンカー照合 (5.2-5.4)
    en_alignment.py                  # 版間の対応づけ (5.5)。副作用なし
    git_utils.py                     # Git 操作
    common.py                        # _collect_files(), 出力ヘルパー
  originals/                         # 新規 — スナップショットディレクトリ (Git 管理)
    modules/
      networking/pages/*.adoc        # 英語原文のコピー
      storage/pages/*.adoc
      performance/pages/*.adoc
      ...
```

### 8.1 Git 管理対象

| ファイル/ディレクトリ | Git 管理 | 理由 |
|---|---|---|
| `manifest.json` | 対象 | 翻訳状況の唯一の情報源。変更履歴が意味を持つ |
| `originals/` | 対象 | diff の基準。upstream remote なしでもツールが動作可能にする |
| `_lib/` | 対象 | 共有ライブラリ |
| 5つのスクリプト | 対象 | ツール本体 |
| `.translate-progress.json` | 対象外 | 実行中の一時ファイル。translate ブランチ上にのみ存在し、正常完了時に削除される |

---

## 9. エッジケース

### 9.1 upstream でセクションが追加された場合

- `sync-check.py` が版間の対応づけ (5.5) で新しいセクションのブロックを `NEW` (`added`) として報告する
- 翻訳者はセクションを翻訳して追加した後、`sync-mark.py` でマーク
- 既存セクション内のブロック ordinal には影響しない (セクションスコープで独立)。同じセクションの途中にブロックが挿入されて ordinal がずれた場合も、内容が同じブロックは `unchanged` になる

### 9.2 upstream でセクションが削除された場合

- `sync-check.py` が削除されたブロックを `REMOVED` (`deleted`) として報告する (マニフェストには書かない)
- `sync-translate.py` が日本語ファイルから該当ブロックを自動的に削除する
- 確定処理 (7.3) でマニフェストの `blocks` を対象版の ID で作り直すため、削除されたブロックの旧 ID は残らない

### 9.3 upstream でファイルが追加された場合

- `sync-translate.py` が自動的に検出し、以下を実行する:
  1. 全ブロックを AI API で翻訳し、日本語ファイルとして新規作成
  2. 確定処理 (7.3) でスナップショットとマニフェストに登録 (失敗したブロックは `untranslated`)
  3. 対応する `attachments/` および `images/` 配下のファイルを upstream からコピー (7.4 ステップ 9a)
  4. 該当モジュールの `nav.adoc` に xref 行を追加 (7.4 ステップ 9、9.13)
- 以降は既存ファイルと同様に管理対象として追跡される
- 新規モジュールの追加は 9.15 を参照

### 9.4 upstream でファイルが削除された場合

- `sync-translate.py` が自動的に検出し、以下を実行する:
  1. 日本語ファイルを削除 (既にない場合も 2-3 を行う)
  2. スナップショット (`originals/` 配下) の対応ファイルを削除
  3. マニフェストから該当ファイルのエントリを除去する。次の実行の削除対象はマニフェストの `upstream_path` から列挙するため、エントリは最後に取り除く (1-2 は何度行ってもよいので、3 の前に中断しても次の実行でやり直せる)
  4. 該当モジュールの `nav.adoc` から対応する xref 行を削除 (7.4 ステップ 9、9.13)
  5. 対応する `attachments/` および `images/` のうち、upstream にないファイルを削除 (7.4 ステップ 9a)
- 削除の判定は、対象 SHA のツリーとマニフェストの `upstream_path` を比べて行う。ツリーを読めない場合 (Git のエラー) は削除の判定をせずにエラー終了する。旧実装はエラーのときに空の一覧を返したため、全ページが削除されたと判定するおそれがあった
- モジュール全体の削除は 9.15 を参照

### 9.5 upstream でファイルがリネームされた場合

- ツールからは「旧ファイル削除 (9.4) + 新ファイル追加 (9.3)」として自動処理される
- 旧ファイルの翻訳は再利用されない (新ファイルとして全ブロックを新規翻訳する)

### 9.6 upstream でセクション見出しが変更された場合

- ブロック ID が変更される (セクションパスが変わるため)。版間の対応づけは ID を使わないため、影響を受けない
- 版間の対応づけ (5.5 手順 4) で旧セクションと新セクションを 1 対 1 に対応づける。根拠は、明示アンカー、見出しブロックの一意な一致、子のまとまり (手順 2-3 で組になった子がすべて相手のセクションにあり、2 件以上か識別子による組を含む)。定型の段落 1 つが移動しただけでは対応とみなさない。位置だけでは見出しの変更とみなさない
- 対応したセクションでは、見出しブロックを `edited` (`RENAMED`) として見出しだけ訳し直し、子は 1 つずつ比べる。変わっていない子は既存の訳を保持し、内容が変わった子は更新する
- 対応しなかった場合 (子がすべて編集されて根拠がない場合など): 旧の見出しを削除し、新の見出しを新規に翻訳する。子のうち、ページ内で一意な完全一致や識別子で組になったもの (5.5 手順 2-3) は、セクションをまたぐ移動として保持・更新する。それ以外の子は削除と新規翻訳になる

**具体例**: `getting-started/index.adoc` で `== What You'll Learn` → `== What You Will Learn` + `== Learning Path` が追加されたケース。`What You'll Learn` 配下の子が `What You Will Learn` 配下と一致すれば、見出しのみ翻訳し配下は保持する。配下の 1 項目だけ文が変わっていれば、その項目だけ更新する。`Learning Path` は新セクションとして新規翻訳する。

旧実装 (`_detect_section_renames`) は、コード・属性・テーブルのフィンガープリントの **集合** が一致する旧セクションを選び、配下を種別と出現順で旧訳からコピーしていた。見出しの変更と本文の修正が同時に起きると、修正された本文まで旧訳のまま `synced` になっていた。

### 9.7 コードブロックが upstream で変更された場合

- コードブロックのコード本体は不変だが、コメント行 (`#` で始まる行) は翻訳対象
- `sync-check.py` がハッシュ変更を検知し `outdated` として報告
- `sync-translate.py` が upstream のコードブロックをベースに、AI API でコメント行のみ翻訳する
- 日本語ファイル内に既にコメントが翻訳済みの場合は、現在の日本語訳を参考にして差分を更新する
- `validate-structure.py` もコードブロック内容の不一致を検出する (タイトルの訳も不一致として出る)。EN の行に戻したときの差分だけを見るには `check-code.py` を使う (9.35)

### 9.8 部分更新 (ファイル内の一部ブロックのみ翻訳反映)

- 運用ルール (セクション 1.3 ルール 4) により、部分更新は行わない
- `sync-check.py` で変更が検知されたファイルは、全ての変更を翻訳に反映した上で `sync-mark.py` を実行する
- `sync-mark.py` は常にファイル単位で、マニフェストの `blocks` を対象版の ID で作り直し、スナップショットを対象版に一括更新する (7.3)
- `sync-translate.py` も、既存ページは全ブロックの翻訳が成功するまで日本語を書き換えない (7.4 ステップ 8f)
- 旧実装の `sync-mark.py --blocks` (ブロック単位のマーク) は廃止した

### 9.9 マニフェスト未作成状態での各スクリプト実行

- `sync-init.py`: マニフェストを新規作成 (`version: 2`, `files: {}`)
- `sync-check.py`: エラー終了 (`manifest.json not found`)
- `sync-mark.py`: エラー終了 (`manifest.json not found`)
- `sync-status.py`: マニフェストなしでも動作し、全ファイルを "未翻訳" として表示
- `validate-structure.py`: マニフェストなしの場合はスナップショットも存在しないためエラー終了

### 9.10 `nav.adoc` ファイル

- ナビゲーションファイルはリスト項目 (xref) のみで構成される単純な構造
- マニフェストで管理対象にできる (スナップショットとブロックの状態を持つ)
- ブロック種別は `list_item` が主体
- `sync-translate.py` では、nav.adoc を書くのは nav の同期 (7.4 ステップ 9、9.13) だけ。ページの処理 (ステップ 7-8) は通さない。旧実装は、nav.adoc に未処理のブロックがあると、ページと同じ処理で AI を呼んで書き出した後、nav の同期でもう一度書き直していた

### 9.11 `attachments/` および `images/` 配下のファイル

これらのファイルは翻訳対象ではなく、upstream と同一であるべき。`sync-translate.py` が以下のタイミングで自動的に同期する:

- **アセットの同期 (ステップ 9a)**: 新規ページ・新規モジュールのアセットのコピーもここで行う。 範囲内のモジュールの `attachments/` および `images/` ファイルを対象 SHA と比較し、追加・更新・削除を行う (ページが参照する画像の追加・削除を含む)。変更ブロックの有無に関わらず、範囲内の全モジュールを対象とする。日本語版で生成するファイル (`_JA_GENERATED_ASSETS`。CI が生成する `ocp-virt-cookbook_ja.pdf`) は削除しない。対象 SHA のツリーにあるファイルの取得に失敗した場合は、削除せずにエラーにする
- **モジュール削除時 (ステップ 6)**: モジュールディレクトリごと削除する際に `attachments/` および `images/` も含めて削除

### 9.12 日本語リポジトリ独自ファイル

upstream に対応するファイルが存在しない日本語ファイルは、翻訳対象ではないため削除する。

- `sync-translate.py` 実行時 (処理フロー ステップ 6) に、日本語リポジトリの `modules/` 配下にある `.adoc` ファイルのうち、upstream に対応するファイルが存在しないものを検出する
- 該当ファイルを日本語リポジトリから削除する
- マニフェストにエントリがあれば除去する
- 該当ファイルを参照している `nav.adoc` の xref 行も削除する
- upstream に存在しないモジュール全体 (例: `modules/LABENV/`) は、`pages/`、`nav.adoc`、`images/`、`attachments/` を含むモジュールディレクトリごと削除し、`antora.yml` の `nav` セクションからも除去する
- 同一モジュール内に upstream に存在するファイルと存在しないファイルが混在する場合 (例: `modules/appendix/` — `glossary.adoc` は upstream に存在するが `appendix.adoc` は存在しない) は、独自ファイルのみ削除し、モジュール自体は残す
- 出力例: `DELETED  modules/LABENV/pages/index.adoc (no upstream counterpart)`

**注意**: 独自ファイルの削除はブランチ上で行われるため、レビュー時に確認できる。意図的に残したいファイルがある場合は、レビュー時に `git checkout` で復元する。

### 9.13 nav.adoc の同期

`nav.adoc` は upstream と日本語リポジトリ間で xref 行の構成を一致させる必要がある。

- `sync-translate.py` 実行時 (処理フロー ステップ 9) に、範囲内の各モジュールの `nav.adoc` を対象 SHA と比較する。nav.adoc を書くのはこの処理だけ (9.10)
- upstream で追加された xref 行は、日本語側の `nav.adoc` にも追加する。`[]` 内の表示テキストがある場合は AI API で翻訳する (キャッシュは 7.4 ステップ 8e と同じ)。表示テキストが空の xref は AI を呼ばない
- upstream で削除された xref 行は、日本語側からも削除する
- upstream で新規モジュールが追加された場合、そのモジュールの `nav.adoc` を upstream からコピーし、表示テキストを翻訳する (旧実装の新規モジュール用の別経路は廃止した)
- 表示テキストの翻訳に 1 つでも失敗したモジュールは、nav.adoc を書き換えず、失敗として数える (7.4 ステップ 8f と同じ)。旧実装は失敗した表示テキストを英語のまま書き出し、再開時には同じ xref が JA にあるだけでその表示テキストを訳として使っていた
- `nav.adoc` 自体もマニフェストで管理対象にできるが、xref 行の追加削除は構造変更に該当するため、ステータス管理ではなく upstream との直接比較で同期する。同期に成功したら、管理対象の nav.adoc を確定処理 (7.3) でマークする
- 行の順序と構成 (リスト記号の階層を含む) は upstream に合わせる。項目の追加や削除がなくても、内容が違えば書き直し、ログに `reordered to match upstream` を出す。旧実装は追加か削除があるときだけ書き込んでいたため、upstream で項目を並べ替えても JA に反映されなかった (例: `agentic-vm-management` の最後の 2 項目)
- xref の表示名は、スナップショットの nav.adoc (旧 EN) と対象版 (新 EN) で、同じ参照先の出現ごとに比べる。表示名が同じなら JA の表示名 (訳) を使い、変わった場合 (空から文字列、文字列から空、文字列の変更) は、新 EN の表示名を AI API で訳す (空になった場合は空にする)。スナップショットがない nav.adoc (管理対象外) では、旧来どおり JA の表示名を使う
- xref の行は、EN の行に、JA で同じ参照先を持つ行の表示名 (訳) を入れる。同じページを 2 か所から参照する nav がある (例: `storage` の `storage-profiles.adoc`) ため、参照先ごとに出現順で対応させる。upstream で同じ参照先の行が増えた場合、JA より多い分は新しい xref として表示名を AI API で訳す
- xref でない見出しの行 (`*` のリスト項目、`.` のタイトル) は、行頭の記号と、その後の最初の xref の参照先が同じ JA の行を使う。順番では対応させない。upstream でセクションを入れ替えると、見出しが別のセクションに付くため。この手がかりが EN か JA で重複している場合や、対応する JA の行がない場合は、EN の行を使い、`WARNING ... had no matching JA line and were left in EN` を出す
- それ以外の行 (`ifdef::` などの指示、コメント) は EN の行をそのまま使う

### 9.14 antora.yml の同期

`antora.yml` はサイト構成ファイルであり、upstream でモジュールが追加・削除された際に同期が必要。

- `sync-translate.py` 実行時 (処理フロー ステップ 10) に、対象 SHA の `antora.yml` の `nav` セクションと比較する
- upstream で追加されたモジュールの nav エントリを日本語側にも追加する (範囲内のモジュールだけ)
- upstream で削除されたモジュールの nav エントリを日本語側からも削除する (範囲内のモジュールだけ)
- `name` フィールドはリポジトリ固有の値 (`ocp-virt-cookbook_ja`) であり、upstream と異なる値を維持する
- `title`, `version` 等は upstream に合わせて更新する

### 9.14.1 antora-playbook.yml の同期

`antora-playbook.yml` はサイトレベルの構成ファイルであり、ブロック単位の翻訳管理 (マニフェスト) の範囲外とする。ただし、upstream で追加・変更された設定 (拡張機能、UI、AsciiDoc 属性等) を日本語リポジトリに反映するため、`sync-translate.py` 実行時 (処理フロー ステップ 10a。範囲を指定しない実行だけ) に同期を行う。

#### 同期方針

upstream の `antora-playbook.yml` をベースとし、**JA 固有フィールドのみ上書き保持** する。

#### JA 固有フィールド

| フィールド | JA での値 | 理由 |
|---|---|---|
| `site.start_page` | `ocp-virt-cookbook_ja::index.adoc` | `antora.yml` の `name` が `ocp-virt-cookbook_ja` であるため、コンポーネント名部分を一致させる必要がある |
| `asciidoc.attributes.build-date` | `'@'` | PDF 生成で使用する JA 独自属性 |

上記以外のフィールドは upstream の値をそのまま採用する。

#### 処理手順

1. 対象版の `antora-playbook.yml` を `git show <target_sha>:antora-playbook.yml` で取得 (7.4 ステップ 3 で固定した SHA)
2. YAML としてパースする (PyYAML は標準ライブラリではないため、行単位の文字列処理で対応する)
3. `site.start_page` のコンポーネント名部分を JA の `antora.yml` の `name` フィールド値に置換する
   - パターン: `<upstream_component_name>::<page>` → `<ja_component_name>::<page>`
   - 例: `ocp-virt-cookbook::index.adoc` → `ocp-virt-cookbook_ja::index.adoc`
4. JA 独自の `asciidoc.attributes` をマージする (upstream に存在しない属性を追加、upstream に存在する属性は upstream の値を優先)
5. 結果を `antora-playbook.yml` に書き出す

#### 具体例

upstream:
```yaml
site:
  title: OpenShift Virtualization cookbook
  start_page: ocp-virt-cookbook::index.adoc

antora:
  extensions:
    - require: '@antora/lunr-extension'
      index_latest_only: true

content:
  sources:
  - url: ./

asciidoc:
  attributes:
    page-pagination: true

ui:
  bundle:
    url: ./ui-bundle/ui-bundle.zip
  supplemental_files: ./supplemental-ui
```

同期後の JA:
```yaml
site:
  title: OpenShift Virtualization cookbook
  start_page: ocp-virt-cookbook_ja::index.adoc

antora:
  extensions:
    - require: '@antora/lunr-extension'
      index_latest_only: true

content:
  sources:
  - url: ./

asciidoc:
  attributes:
    page-pagination: true
    build-date: '@'

ui:
  bundle:
    url: ./ui-bundle/ui-bundle.zip
  supplemental_files: ./supplemental-ui
```

#### 変更検知

- upstream と JA の `antora-playbook.yml` を比較し、差分がある場合のみ書き出す
- 変更があった場合は `PLAYBOOK  antora-playbook.yml: updated from upstream` と出力する
- 変更がない場合は出力しない

### 9.15 モジュール (ディレクトリ) 単位の追加・削除・リネーム

ファイル単位の操作 (9.3-9.5) はモジュール内の個別ファイルを対象とするが、モジュールディレクトリ自体の追加・削除・リネームはより広い範囲に影響する。`sync-translate.py` は以下を自動処理する。

#### モジュール追加

upstream に存在するが日本語リポジトリに存在しないモジュールディレクトリを検出した場合:

1. モジュールディレクトリ構造を作成 (`pages/`, `attachments/`, `images/`)
2. 全ページファイルを 9.3 の手順で翻訳・作成 (7.4 ステップ 5)
3. `nav.adoc` を作成し、表示テキスト (`[]` 内) を AI API で翻訳 (7.4 ステップ 9。nav.adoc を書くのはこのステップだけ)
4. `attachments/` および `images/` 配下のファイルを upstream からコピー (7.4 ステップ 9a)
5. `antora.yml` の `nav` セクションに該当モジュールのエントリを追加 (7.4 ステップ 10、9.14 参照)

**具体例**: `modules/agentic-vm-management/` — upstream で新設されたモジュール。8つのページファイル、`nav.adoc`、`attachments/getting-started/mcps.json` をまとめて作成する。

#### モジュール削除

upstream から削除されたモジュール (日本語側に存在するが upstream に存在しないモジュール) を検出した場合:

1. モジュールディレクトリを `pages/`、`nav.adoc`、`attachments/`、`images/` を含めてまるごと削除
2. スナップショット (`originals/` 配下) の該当モジュールディレクトリを削除
3. マニフェストから該当モジュール内の全ファイルのエントリを除去 (9.4 と同じく、エントリは最後に取り除く)
4. `antora.yml` の `nav` セクションから該当モジュールのエントリを削除 (9.14 参照)

**注意**: 9.12 (日本語リポジトリ独自ファイル) との違い — 9.12 は「upstream に一度も存在しなかったファイル/モジュール」を対象とし、9.15 は「以前 upstream に存在したが削除されたモジュール」を対象とする。処理としては同一 (ディレクトリ削除 + antora.yml 更新) だが、起源が異なる。

#### モジュールリネーム

- ツールからは「旧モジュール削除 + 新モジュール追加」として見える
- 旧モジュールの翻訳は再利用されない (新モジュールとして全ファイルを新規翻訳する)

### 9.16 翻訳の中断と再開

翻訳実行中にプロセスが中断された場合 (API タイムアウト、手動 kill、Ctrl+C 等) や、API エラーで一部のブロックが失敗した場合は、`--resume` で再開する。

#### プログレスファイル

`tools/translation/.translate-progress.json` (Git 管理外。8.1) に次のものを記録する。書き込みは原子的に行う。Git 管理外なので、どのブランチにいても読める。

| 項目 | 内容 |
|---|---|
| `branch` | 翻訳ブランチの名前。`--resume` はこのブランチに切り替える (7.4 ステップ 1) |
| `model` / `thinking_level` | 実際に使ったモデルと thinking level。`--resume` はこれを使う |
| `target_sha` | 固定した対象版の完全な SHA (7.4 ステップ 3) |
| `paths` / `full_run` | 正規化した範囲 (引数なしの実行は `["modules"]`) と、範囲を指定しなかったかどうか (antora-playbook.yml の同期を行うかどうか。7.4 ステップ 10a) |
| `files.<path>.stage` | ファイルの段階: `pending` (処理中。訳はキャッシュにだけある) → `writing` (最終的な内容のハッシュを記録した。日本語を書いている途中かもしれない) → `finalized` (日本語を書き、マニフェストとスナップショットを確定した) |
| `files.<path>.snapshot_hash` / `ja_hash` | 最初に処理したときのスナップショットと日本語のファイルハッシュ (新規ページは、どちらも「ない」と記録する) |
| `files.<path>.output_hash` | `writing` のときの、書き出す内容のハッシュ |
| `files.<path>.new_page` / `failed_ids` | `writing` のときの、新規ページかどうかと、英語のまま書き出した失敗ブロックの新 ID |
| `files.<path>.pairs` / `finalize_time` | `writing` のときの、翻訳の前に決めた旧・新の組 (5.6) と、確定に使う時刻 (7.3 の 2e) |
| `files.<path>.error` | 復旧できなかった理由 (後述) |
| `files.<path>.mark_confirmed` | 復旧エラーのファイルを手動の `sync-mark.py` で確定したときの、対象 SHA と日本語のハッシュ (後述) |
| `cache` | 成功した AI の結果。キーは 7.4 ステップ 8e |

#### 再開の規則

- 再開時は、記録した `target_sha` と `paths` で続ける。引数で別の範囲や版を指定するとエラーにする。`translate modules/X` の後に引数なしの `--resume` を実行して、範囲が全体に広がる事故を防ぐため。範囲外のページのスナップショットと状態は変えない (次にそのページを処理するときの基準として残す)
- upstream の ref が記録した SHA から進んでいても、記録した SHA で続ける (`NOTE` を表示する)。開始後に upstream に追加されたページは、次の実行で扱う
- 復旧 (7.4 ステップ 3a) は、インライン check より前に行う。`writing` のファイルは、日本語ファイルのハッシュで判断する:
  - `output_hash` と一致し、確定も済んでいる (マニフェストの `upstream_commit` が対象 SHA で、スナップショットが対象版と全文で一致する): `finalized` を記録するだけ (確定処理をやり直すと、組の旧インデックスが既に置き換わったスナップショットと合わなくなるため)
  - `output_hash` と一致し、確定が済んでいない: 書き出しは終わっている。記録した `pairs` と `finalize_time` で確定処理だけを行う (訳し直さない)。新規ページは旧側を空として登録し、`failed_ids` を失敗の一覧として渡す
  - `ja_hash` (処理前。新規ページは「ファイルがない」) と一致する: 書き出す前に中断した。`pending` と同じく処理し直す (訳はキャッシュから)
  - どちらとも異なる: 書き出した後に手で変えたか、書き出しが途中で壊れた。そのファイルは処理せず、`error` に記録して報告し、手で確認するよう案内する (`ERROR <file> changed after it was written; check it and run sync-mark.py --upstream-ref <sha> <file>, or restore it and rerun --resume`)
- `error` のファイルを手動の `sync-mark.py` で確定すると、`sync-mark.py` はプログレスファイルのそのファイルに `mark_confirmed` (対象 SHA と、確定したときの日本語のハッシュ) を記録する。次の `--resume` では、`mark_confirmed` の SHA が対象 SHA で、日本語のハッシュが一致すれば `finalized` として扱う (マニフェストの `upstream_commit` だけでは判断しない。最初から対象版にあるページでは、手動の mark をしなくても一致してしまうため)。日本語が処理前のハッシュに戻っていれば (`git checkout` で戻した)、`pending` として処理し直す。どちらでもなければエラーのまま残す。エラーが残っている間は、プログレスファイルを削除しない
- 確定処理の途中 (マニフェストを書いた後、スナップショットを書く前) で中断した場合は、整合性の復旧 (6.4.2) がスナップショットを書く。スナップショットまで書いて `finalized` の記録の前に中断した場合は、ファイルに英語の変化がなくなっているため、処理対象から外れる (確定は済んでいる)
- 削除 (9.4) は記録しない。マニフェストのエントリを最後に取り除くため、途中で中断しても、次の実行の削除の判定でやり直せる
- `finalized` のファイルは、未訳・古い訳が残っている場合 (新規ページの失敗ブロックなど) だけ処理対象になる (7.4 ステップ 7)
- `pending` のファイルは、対応づけから計算し直す。AI の呼び出しはキャッシュを引き、キーが一致すれば API を呼ばない (費用を二重にかけない)。スナップショットか日本語のハッシュが記録と異なれば (再開前に手で直した場合など) `NOTE` を出す。キャッシュのキーには入力のダイジェストが入るため、手直しで参考の訳が変わったブロックだけが訳し直しになる
- 既存ページで失敗したブロックがあるファイルは、日本語を書き換えずに `pending` のまま残る (7.4 ステップ 8f)。再開で失敗したブロックだけ API を呼び直し、すべて成功したら書き出して確定する
- 新規ページで失敗したブロックは、英語のまま書き出され、`untranslated` (`reason: failed`) で登録される。再開 (または次回の実行) では、既存ページの未訳ブロックとして英語から訳す。英語のまま残った失敗ブロックは参考にしない
- 失敗、保留、エラーがなければ、プログレスファイルは正常完了時に自動削除される
- 完全にやり直したい場合は translate ブランチを削除してから `--resume` なしで実行する

旧実装は、翻訳済みファイルの一覧 (`completed_files`) だけを記録していた。失敗ブロックを含む既存ページは新しい順序で書き出す一方、スナップショットは古い順序のまま残ったため、再開時に旧訳を取り違えることがあった。また再開のたびに ref を読み直したため、途中で upstream の ref が進むと、別の版で続きを翻訳していた。

### 9.17 アドモニションキーワードの保護

AsciiDoc のインラインアドモニション (`NOTE:`, `WARNING:`, `IMPORTANT:`, `TIP:`, `CAUTION:`) のキーワード部分は英語でなければ正しく描画されない。AI 翻訳時にキーワードが日本語に変換される問題への対策:

#### プロンプトによる抑止

全翻訳プロンプト (outdated / new / new-file) に以下のルールを含める:

- 「AsciiDoc のアドモニションキーワード (NOTE:, WARNING:, IMPORTANT:, TIP:, CAUTION:) は英語のまま維持すること。日本語に翻訳しないこと」
- 「インラインアドモニション (NOTE: テキスト) とブロックアドモニション ([NOTE]\n====) の形式を相互に変換しないこと」

#### プレフィックス分離による保護

`admonition_inline` ブロックの翻訳時は、`list_item` と同様にプレフィックス分離方式を適用する:

1. 翻訳前: キーワードプレフィックス (`NOTE: ` 等) を分離し、本文のみを AI に送信
2. 翻訳後: 元のキーワードプレフィックスを再付与

#### ポストプロセス検証

全翻訳パス (outdated / new / structure-fix / new-file) で翻訳結果に対して以下を検証する:

- 翻訳結果の先頭が日本語のアドモニションキーワード (`注:`, `重要:`, `ヒント:`, `警告:`, `注意:`, `注記:`) で始まる場合、対応する英語キーワードに置換する
- キーワードが完全に欠落している場合、元のキーワードを再付与する

| 日本語 | 復元先 |
|--------|--------|
| `注:` / `注記:` | `NOTE:` |
| `重要:` | `IMPORTANT:` |
| `ヒント:` | `TIP:` |
| `警告:` | `WARNING:` |
| `注意:` | `CAUTION:` |

### 9.18 セクション見出しの用語集

ドキュメント全体で頻出するセクション見出しの翻訳を統一するため、用語集を設ける。見出しテキスト (レベルプレフィックス除去後) が用語集に一致する場合、AI 翻訳を呼び出さず用語集の訳語を使用する。

| 英語 | 日本語 |
|------|--------|
| See Also | 参照 |
| Additional Resources | 追加リソース |
| Summary | まとめ |
| Prerequisites | 前提条件 |
| Cleanup | クリーンアップ |
| Overview | 概要 |
| Troubleshooting | トラブルシューティング |
| Next Steps | 次のステップ |
| Best Practices | ベストプラクティス |

`[[anchor_id]]` 付きの見出し (例: `== See Also [[see_also]]`) も対応する。見出しテキスト部分のみを用語集で照合し、アンカーはそのまま保持する。

用語集に一致しない見出しは従来通り AI 翻訳する。用語集の拡張は `sync-translate.py` の `_HEADING_GLOSSARY` 辞書に追加する。

### 9.19 コードブロックの組み立て (EN が変わったブロックは、コードは EN、タイトルとコメントだけ JA)

#### 背景

旧実装は、AI の出力や既存の日本語のコードブロックをそのまま使っていたため、次の崩れが起きていた。

- Markdown のフェンス (```) が混入する。属性行 (`[source,yaml]`) やタイトル行 (`.Example`) があるとフェンスの分離 (旧 `_strip_code_fences`) が効かなかった
- YAML のインデントが詰まる、コマンドに余分な空白が入る
- `[source,text]` の出力例や言語指定のないブロックで、`#` で始まる行 (cyclictest の出力、root のプロンプト、エージェント出力の見出し) がコメントとして翻訳される
- 再処理のたびにタイトルの訳が英語に戻る

EN が前回の同期から変わっていない (`synced`) ブロックは組み立て直さず、JA をそのまま使う (下の「同期済みのブロック」)。

#### 方式: 行の対応づけによる結合 (`_merge_code_block`)

1. ブロックを `(header, body, footer)` に分ける (`_split_code_block`)。header は属性行・タイトル行・開始デリミタ、footer は終了デリミタ
2. header と footer は常に EN を使う。JA にタイトルの訳があれば、EN のタイトル行だけを置き換える (EN のタイトルが前回から変わっている場合は置き換えない)。EN に属性行がなく、JA に `[source,text]` があり、JA の直前の行が段落の行なら、`[source,text]` を残す (9.36)
3. body は EN と JA の行を `difflib` で対応づける。コメント行は互いに同じ行とみなし、コード行は空白を正規化して比べる (インデントが詰まった行も対応づく)
4. 対応づいた行のうち、行頭コメントは JA の訳を EN のインデントで使い、行末コメントはコード部分が同じ場合だけ JA の訳を使う (コールアウト `# <1>` は EN)。それ以外の行はすべて EN
5. EN のコード行のうち JA と一致するものが半分未満なら、別のブロックと取り違えているとみなして結合しない

コメントを訳すのは、言語が `#` をコメントとする言語 (`bash`、`yaml`、`python` など。`_COMMENT_LANGS`) のブロックだけ。行頭のコメントがなく行末のコメント (`enp1s0:  # Not eth0`) だけのブロックも対象にする (`_has_inline_comment`。コールアウト `# <1>` だけの行は数えない)。旧実装は行頭のコメントがあるブロックだけを対象にしていたため、行末のコメントだけのブロックでは、処理のたびに JA の訳が英語に戻っていた。`#cloud-config` やシバン (`#!`) はコメントとして扱わない。行末のコメントは、空白かタブの後にあり引用符の外にある `#` から始まるもの (`_split_inline_comment`。`_lib/terms.py` の `_comment_start` と同じ判定)。`echo "Ticket #1"` の `#1"` はコマンドの引数なので、訳した JA を取り込まない。旧実装は引用符を見ずに最初の ` #` で行を分けていたため、AI が引数を訳すと、その訳を取り込んでいた。引用符を閉じないまま終わる行 (YAML の `Don't` など) は引用符を当てにできないので、これまでどおり最初の ` #` で分ける。

#### 同期済みのブロック

旧実装は、`synced` のブロックも、ページを処理するたびにこの方式で組み立て直していた。さらに旧 step 10a の事後補正 (9.20、9.20.1) が、処理しないページも含めて全ページのコードブロックを EN と照らし合わせていた。

この処理で JA が変わるのは、JA のコードが EN と違うときだけである。この方式で組み立てたブロックは、すでに EN の行になっている。違いが残るのは、この方式より前の翻訳や、manifest を作り直したとき (sync-init) に内容を比べずに `synced` にしたブロックだけで、一度直せば以後は変わらない。一方で、組み立て直しには次の問題があった。

- EN が変わっていないのに、ページの中の別のブロックが変わっただけで、コードブロックが書き換わる
- 日本語版で意図して変えたもの (出力例や図で訳した本文、9.33) まで EN に戻る。戻さないための例外が増えていた

そのため、`synced` のブロックは JA をそのまま使う。JA がコードブロックとして分けられない場合 (デリミタがない、照合の取り違え) だけ、従来どおり結合する。EN とのずれは `check-code.py` で調べ、必要なら `--fix` で直す (9.35)。

#### 処理

- `synced`: 現在の日本語をそのまま使う (AI API は呼び出さない)
- `outdated` / `new`: コメントがあれば AI API でコメントを翻訳し、その出力を EN と結合する。結合できない場合 (AI がコードを書き換えた) は `WARNING` を出してコメントを英語のまま残す
- タイトルが英語のまま残っているブロックは、ファイルごとにまとめて翻訳する。空白を含まないタイトル (ファイル名など) は翻訳しない (`_title_needs_translation`)

### 9.20 既存翻訳の事後補正 (アドモニション・見出し用語集)

9.17 (アドモニションキーワード保護) と 9.18 (見出し用語集) は翻訳実行時に適用されるが、upstream で変更がなく再翻訳されなかったブロックには効かない。これらの保護機能が追加される前に翻訳されたブロックに残る不整合を修正するため、翻訳実行時に全ファイルを対象とした事後補正パスを実行する。

#### 処理内容

`sync-translate.py` の処理フローの **ステップ 11** (各ファイルの確定の後) で行う。今回処理したページ (書き出したページ) には、書き出す前に同じ補修を行ってある (7.4 ステップ 8g)。`INCOMPLETE`・`HOLD`・復旧エラーのページは、日本語を書き換えないため対象にしない:

1. 範囲内の `modules/*/pages/*.adoc` のうち、今回処理しなかったファイルを走査する
2. 各ファイルをブロックパーサで解析し、`originals/` のスナップショットと比べる
3. 各ブロックに対して以下を適用する:
   - `admonition_inline` ブロック: `_ensure_admonition_prefix` を適用し、日本語に翻訳されたアドモニションキーワードを英語に復元する
   - `prose` ブロック: 先頭行が日本語アドモニションキーワード (`重要:`, `ヒント:`, `注:`, `警告:`, `注意:`, `注記:`) で始まる場合、対応する英語キーワードに復元し、ブロック種別を `admonition_inline` に変更する。ブロックパーサは日本語キーワードを認識しないため `prose` として解析されるが、本来は `admonition_inline` であるべきブロック
   - `admonition_inline` / `prose` ブロックのキーワードの大文字・小文字: 9.23 対策 2 の方式で、英語の同じ位置のキーワードに合わせる
   - `section_header` ブロック: 今回訳した見出しは、訳したときに用語集を当ててある (9.18)。それ以外の見出し (保持した見出し、今回処理していないファイルの見出し) は書き換えない。英語見出しが用語集に一致するのに JA が用語集の訳語と異なるものは `TERMCHECK ... (heading)` として報告する。見出しを書き換えると自動 ID が変わり、ページ内参照が切れることがあるため (旧実装は全ファイルの見出しに用語集の訳語を当てていた)
   - `code_block` ブロック: 変更しない。EN が変わったブロックは step 8 で 9.19 の方式で組み立ててある。旧実装はここでコードを EN に戻していた (9.20.1)
4. いずれかのブロックが変更された場合のみファイルを書き出す。ブロック間の空行は JA ファイルのものをそのまま使う (旧実装は固定の規則で空行を入れ直していたため、修正のたびにレイアウトが崩れた)

#### 冪等性

この処理は冪等である。既に正しいキーワード/見出しを持つブロックには変更を加えない。

#### 出力

修正が行われた場合:

```
POSTFIX     modules/networking/pages/static-ip-configuration.adoc (2 blocks corrected)
```

修正なしの場合は出力しない。

### 9.20.1 コードブロック内容の事後検証 (廃止)

旧実装は、旧 step 10a で全ページのコードブロックを EN と照らし合わせていた。今回処理したファイルでは 9.19 の方式で結合し、それ以外のファイルでは `originals/` の EN と行ごとに比べて、差分がコード行の 30% 以下なら EN の行に戻していた (`_verify_code_block_content`)。新規ファイル翻訳でコード本体が訳されたもの (`CRITICAL: This restore is permanent.` → `重要: このリストアは元に戻せません。`) を直すためだった。

EN が変わっていないコードブロックを EN に戻さない方針 (9.19 の「同期済みのブロック」) にしたため、廃止した。新規ファイル翻訳 (`_translate_new_file`) は、訳したコードブロックを自分で 9.19 の方式で組み立てる。処理していないページのずれは `check-code.py` で調べる (9.35)。

### 9.21 Gemini API 呼び出しの効率化

#### 背景

現行の実装は 1 ブロック = 1 API コールの逐次処理であり、大量のブロックを翻訳する場合にレート制限 (RPM: Requests Per Minute、TPM: Tokens Per Minute) がボトルネックとなる。本セクションでは、API 呼び出しを効率化するための変更を規定する。

#### 9.21.1 REST API 直接呼び出しへの移行

`google-genai` SDK を廃止し、標準ライブラリ (`urllib.request`) のみで Gemini REST API を直接呼び出す。これにより外部パッケージ依存が完全になくなり、`.venv` や `pip install` なしで実行可能となる。

##### エンドポイント

```
POST https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}
```

##### リクエストボディ

```json
{
  "contents": [
    {
      "parts": [
        {"text": "{prompt}"}
      ]
    }
  ]
}
```

##### レスポンス

```json
{
  "candidates": [
    {
      "content": {
        "parts": [
          {"text": "{translated_text}"}
        ]
      }
    }
  ]
}
```

翻訳テキストは `response["candidates"][0]["content"]["parts"][0]["text"]` から取得する。

##### レート制限ヘッダー

レスポンスの HTTP ヘッダーから以下の情報を取得する:

| ヘッダー | 型 | 内容 |
|---|---|---|
| `x-ratelimit-limit-requests` | int | RPM 上限 |
| `x-ratelimit-limit-tokens` | int | TPM 上限 |
| `x-ratelimit-remaining-requests` | int | 残り RPM |
| `x-ratelimit-remaining-tokens` | int | 残り TPM |
| `x-ratelimit-reset-requests` | duration | RPM リセットまでの時間 |
| `x-ratelimit-reset-tokens` | duration | TPM リセットまでの時間 |

初回リクエストのレスポンスで RPM/TPM 上限を取得し、以降のバッチサイズと並列度の計算に使用する。

##### エラー処理

| HTTP ステータス | 対処 |
|---|---|
| 200 | 正常。レスポンスボディからテキストを取得 |
| 429 | レート制限超過。`Retry-After` ヘッダーまたは指数バックオフで待機してリトライ |
| 500, 503 | サーバーエラー。指数バックオフでリトライ (最大 3 回) |
| その他 4xx | 致命的エラー。該当ブロックをスキップ |

#### 9.21.2 ブロックバッチ化

複数の翻訳対象ブロックを 1 回の API コールにまとめることで、RPM 消費を削減する。

##### バッチサイズの決定

初回 API レスポンスから取得した RPM/TPM 上限に基づき、バッチサイズを自動計算する:

```python
batch_size = max(1, min(
    rpm_limit // 2,       # RPM の半分をバッチ削減の余裕に
    tpm_limit // 4000,    # 1ブロック平均 ~4000 トークンと仮定
    15,                   # レスポンスパース信頼性の上限
))
```

RPM/TPM が取得できない場合 (ヘッダーが存在しない場合) は、デフォルト `batch_size = 5` を使用する。

##### バッチプロンプト形式

```
あなたは技術文書の翻訳者です。OpenShift Virtualization に関する英語ドキュメントを日本語に翻訳してください。

## ルール
- (既存のルールと同一)
- 各ブロックは ===BLOCK_N=== で区切られています
- 翻訳結果も同じ ===BLOCK_N=== 区切りで出力してください
- ブロック数を変えないでください

===BLOCK_1===
{english_block_1}

===BLOCK_2===
{english_block_2}

===BLOCK_3===
{english_block_3}
```

##### レスポンスのパース

1. `===BLOCK_N===` デリミタで分割する
2. 入力ブロック数と出力ブロック数が一致することを検証する
3. 不一致の場合は **フォールバック**: バッチ内の各ブロックを個別に再翻訳する (1 ブロック 1 コール)
4. 空のブロックが返された場合も個別再翻訳にフォールバックする

##### バッチ化の適用範囲

| 翻訳パス | バッチ化 | 理由 |
|---|---|---|
| 新規ファイル翻訳 (`_translate_new_file`) | 適用 | 同一ファイル内の連続ブロックをバッチ化 |
| outdated/new ブロック翻訳 (`_translate_file`) | 適用 | 同一ファイル内の翻訳対象ブロックをバッチ化 |
| コードブロックコメント翻訳 | 適用しない | 出力を EN と結合する処理 (9.19) をブロックごとに行うため。タイトルはファイルごとにまとめて翻訳する |
| nav.adoc の xref 翻訳 | 適用しない | 通常は少数 |
| 見出し翻訳 (用語集不一致時) | バッチに含める | prose 等と同じバッチに混在可 |

##### バッチ化と既存保護機能の統合

- `admonition_inline`: バッチ化前にキーワードを strip し、レスポンスパース後に restore する (ブロック単位で strip/restore を適用)
- `list_item`: バッチ化前にプレフィックスを strip し、レスポンスパース後に restore する
- `section_header`: 用語集に一致するものはバッチに含めない (AI 呼び出し不要)
- `code_block`: バッチに含めない (個別処理を維持)

#### 9.21.3 適応的レート制御

レスポンスヘッダーの残りクォータに基づき、リクエスト間隔を動的に制御する。

##### アルゴリズム

```python
def _adaptive_wait(remaining_rpm: int, remaining_tpm: int, rpm_limit: int):
    """残りクォータに基づいて待機時間を計算する。"""
    if remaining_rpm <= 0 or remaining_tpm <= 0:
        return 60.0  # リセットまで最大 60 秒待機
    if remaining_rpm < rpm_limit * 0.2:
        # 残り 20% 以下: リクエスト間隔を長くする
        return 60.0 / remaining_rpm
    return 0.0  # クォータに余裕がある場合は待機しない
```

##### 429 エラー時の処理

1. `Retry-After` ヘッダーがあればその秒数だけ待機する
2. ヘッダーがなければ指数バックオフ: 4 秒、8 秒、16 秒
3. 3 回連続で 429 の場合、**バッチサイズを半減** して再試行する (TPM 超過の可能性)

##### 進捗表示

```
RATE LIMIT  RPM: 45/1000, TPM: 850000/4000000 (batch_size=10)
```

レート制限情報を 10 リクエストごと (またはバッチごと) に表示する。

#### 9.21.4 並列ファイル処理 (将来拡張)

本バージョンではファイル単位の並列化は実装しない。ブロックバッチ化とレート制御の効果を確認した後、必要に応じて `concurrent.futures.ThreadPoolExecutor` による並列化を検討する。並列化する場合、レート制御はスレッド間で共有する必要がある (`threading.Lock` で保護)。

#### 9.21.5 前提条件の変更

REST API 直接呼び出しへの移行に伴い、以下が変更される:

| 項目 | 変更前 | 変更後 |
|---|---|---|
| 外部パッケージ | `google-genai` 必須 | 不要 (標準ライブラリのみ) |
| セットアップ | `pip install google-genai` | 不要 |
| 仮想環境 | `.venv` 推奨 | 不要 |
| 環境変数 | `GEMINI_API_KEY` | `GEMINI_API_KEY` (変更なし) |
| Python バージョン | 3.9+ | 3.9+ (変更なし) |

### 9.22 既存ファイル更新時のセクション重複防止

#### 背景

`_process_file` は upstream のブロック順にイテレートし、各ブロックについて:
- 旧スナップショットに存在する (synced/outdated) → 旧 JA の対応ブロックを使用
- 旧スナップショットに存在しない (new) → AI で翻訳

しかし upstream でセクションの追加・削除・並べ替えが発生した場合、以下の問題が発生する:

1. **セクション重複**: `match_blocks` (旧スナップショット ↔ JA) のギャップ内位置照合が不正確になり、synced ブロックの JA 取得先がずれる。結果として同一見出しのセクションがファイル内に複数回出現する
2. **見出しレベル不一致**: 新規ブロックの翻訳時に見出しレベル (`===` vs `==`) が保持されない場合がある
3. **見出し内容ズレ**: synced の section_header で旧 JA の別セクション見出しが使用される

#### 対策 1: 見出しレベルの強制保持

`section_header` ブロックの翻訳結果に対して、元の EN 見出しのレベルプレフィックス (`==`, `===` 等) を強制的に復元する:

```python
def _ensure_heading_level(en_lines: list[str], ja_lines: list[str]) -> list[str]:
    """翻訳結果の見出しレベルを EN と一致させる。"""
    if not en_lines or not ja_lines:
        return ja_lines
    en_line = en_lines[0]
    ja_line = ja_lines[0]
    en_prefix = re.match(r'^(={1,5})\s', en_line)
    ja_prefix = re.match(r'^(={1,5})\s', ja_line)
    if en_prefix and ja_prefix and en_prefix.group(1) != ja_prefix.group(1):
        ja_line = en_prefix.group(1) + ja_line[len(ja_prefix.group(1)):]
        return [ja_line] + ja_lines[1:]
    return ja_lines
```

適用箇所: `_process_file` 内の全 section_header 翻訳パス (new, outdated, structure-fix)。用語集適用時にも EN 見出しレベルを使用する。

#### 対策 2: 再構築結果のセクション重複検出・除去

`_process_file` の `new_contents` 構築後、ファイル書き出し前に重複セクションを検出・除去する:

1. EN (upstream) と JA (`new_contents`) のセクション見出し総数を比較する
2. JA のセクション数が EN 以下の場合は何もしない。異なる EN 見出しが同一の JA テキストに翻訳されたケースであり、重複ではない
3. JA のセクション数が EN を超える場合、全見出しレベル (>= 2) を対象に、同一レベル・同一テキスト (`{level}:{text}`) の見出しのうち、**内容を失わないものだけ** を除去する:
   - 本文を持たない見出し (直後が同じか上のレベルの見出し、または末尾) — 見出し行のみ除去。本文のある出現を残す。直後が下位の見出しなら子セクションを持つ見出しなので本文ありとみなす (旧実装は本文なしとみなし、子セクションの親見出しを削除していた)
   - 先に出現した同じ見出しのセクションと本文まで完全に一致するもの — セクション全体を除去
4. 本文が異なる同名セクションは除去せず、`WARNING ... (review needed)` を出力する。異なる EN 見出しが同じ訳語になった正当なセクション (例: Overview と Summary がどちらも「概要」) や、EN でも繰り返す見出し (例: 各手法の「=== 仕組み」) を本文ごと削除しないため (旧実装は 2 回目以降をすべて削除していた)
5. 除去する見出し数は超過数 (JA − EN) を上限とする。除去が行われた場合、ログに `DEDUP` を出力する

#### 対策 3: 事後補正パスでの重複除去

事後補正パス (9.20) にもセクション重複検出を追加する。これにより、過去の翻訳で発生した重複セクションも修正できる:

1. 各 `.adoc` ファイルについて、JA と EN (9.20 と同じく `originals/` のスナップショット) のセクション見出し総数を比較する
2. JA のセクション数が EN 以下の場合はスキップする
3. JA のセクション数が EN を超える場合、対策 2 と同じ規則 (`_dedup_section_indices`) で、内容を失わない重複だけを除去する
4. 重複除去が行われた場合、ログに出力する

### 9.23 アドモニション形式・ケースの保持

#### 背景

AI 翻訳時に以下の意図しない変換が発生する:

1. **インライン → ブロック変換**: `NOTE: text` が `[NOTE]\n====\n...\n====` に変換される
2. **ケース昇格**: EN の `Note:` (通常テキスト、非 AsciiDoc アドモニション) が JA で `NOTE:` (AsciiDoc アドモニション) に変換される

#### 対策 1: プロンプト強化 (9.17 の補強)

既存の翻訳プロンプトに以下のルールを追加する:

- 「`Note:` (小文字 n) は通常テキストであり、AsciiDoc のアドモニションキーワード `NOTE:` (大文字) に変換しないこと」
- 「同様に `Tip:`, `Important:`, `Warning:`, `Caution:` も小文字始まりの場合は大文字に変換しないこと」

#### 対策 2: ケース保持のポストプロセス

翻訳結果の先頭が `NOTE: ` / `TIP: ` 等で始まり、EN 原文の先頭が `Note: ` / `Tip: ` 等 (小文字) で始まる場合、翻訳結果を元のケースに復元する。

適用箇所: `_process_file` と `_translate_new_file` の翻訳結果処理。

事後補正パス (9.20) では、EN と JA のアドモニション候補 (大文字・小文字・日本語に訳されたキーワード) を出現順に対応づけ、JA の各キーワードを EN の同じ位置の表記にする (`_admonition_case_plan`)。候補の数か種類の並びが一致しない場合は位置を特定できないため、大文字・小文字は変更しない (日本語に訳されたキーワードの英語への復元は行う)。旧実装は「EN に `Note:` がある」ことだけを見て JA の最初の `NOTE:` を小文字にしていたため、別の位置のアドモニションが通常の段落になることがあった。

### 9.24 document_header の属性保持

#### 背景

`document_header` ブロック (ファイル先頭の `= Title` と `:attr:` 行) の翻訳時に、`:navtitle:` 等の属性行が欠落するケースがある。

#### 対策

`document_header` の翻訳結果を処理する際、EN 原文の `:attr:` 行で翻訳結果に存在しないものを復元する。ただし `:navtitle:` は翻訳対象の属性であるため、JA 側の値を保持し EN の値で上書きしない。その他の属性 (`:experimental:`, `:source-highlighter:` 等) は EN の値で上書きする。

### 9.25 synced パスのセクションヘッダー検証と見出し構造強制

#### 背景

`_process_file` の「synced」パス (EN 未変更 → 旧 JA をそのまま保持) に以下の欠陥がある:

1. **見出しレベル未強制**: `_ensure_heading_level` が適用されないため、旧 JA の見出しレベルが EN と異なっていてもそのまま出力される
2. **誤訳内容の保持**: 旧 JA の section_header に誤った翻訳 (例: `== Cloning vs Golden Images` → `== 前提条件`) が含まれていても、EN 側が変更されていなければ「synced」として保持される
3. **連鎖的レベル不一致**: 誤訳保持により `_dedup_sections` が正しい方の重複を除去し、後続の見出しレベルが全てカスケード的にズレる

実測では 10 ファイル / 73 箇所の見出しレベル不一致と 9 ファイルのセクション欠落・重複が発生した。

#### 対策 1: synced パスの section_header 検証

`_process_file` の synced パスで section_header ブロックを保持する際、以下の検証を行う:

1. `_ensure_heading_level` を適用し、JA 見出しレベルを EN と一致させる
2. JA 見出しテキスト (レベルプレフィックス除去後) が用語集 `_HEADING_GLOSSARY` の値 (他の EN 見出しの翻訳) と一致し、かつ対応する EN 見出しテキストがその用語集エントリのキーと異なる場合、**取り違えの疑いとして報告する** (`WARNING ... heading may belong to another section (review needed)`)。旧実装はここで AI に訳し直させていたが、正当な訳 (例: Requirements を「前提条件」) でも毎回 AI を呼ぶことになり、保持したブロックを変えない規則 (7.4「保持したブロックへの変更」) にも反するため、報告だけにする。取り違えの原因だった ID による照合は、版間の対応づけ (5.5) で置き換えた

```python
# synced パスの section_header 処理
kept_lines = list(ja_blocks[ja_idx].lines)
kept_lines = _ensure_heading_level(list(up_block.lines), kept_lines)

# 取り違えの疑い: JA テキストが別の EN 見出しの用語集翻訳と重複
ja_text = _heading_text(kept_lines)
en_text = _heading_text(list(up_block.lines))
expected_ja = _HEADING_GLOSSARY.get(en_text)
if expected_ja is None and ja_text in _HEADING_GLOSSARY.values():
    # 用語集にない EN 見出しなのに JA が用語集翻訳と一致 → 報告だけ (訳し直さない)
```

#### 対策 2: ポスト再構築の見出し構造検証

`_process_file` で `new_contents` を構築した後、`_dedup_sections` の後に見出し構造を EN と比較検証する:

1. EN と JA の見出しレベルシーケンスを位置順に取得
2. 見出し数が一致し、レベルシーケンスも一致すれば何もしない (高速パス)
3. 見出し数は一致するがレベルが異なる場合: 位置ベースで EN のレベルを強制適用

```python
def _enforce_heading_structure(new_contents, up_blocks):
    en_headers = [(i, b) for i, b in enumerate(up_blocks)
                  if b.block_type == "section_header"]
    ja_headers = [(i, lines) for i, (bt, lines) in enumerate(new_contents)
                  if bt == "section_header"]
    if len(en_headers) != len(ja_headers):
        return new_contents  # 数不一致は _dedup_sections で対応
    for (_, en_b), (ja_i, ja_lines) in zip(en_headers, ja_headers):
        en_level = _heading_level(list(en_b.lines))
        ja_level = _heading_level(ja_lines)
        if en_level != ja_level:
            ja_lines[0] = re.sub(r'^=+', '=' * en_level, ja_lines[0])
            new_contents[ja_i] = ("section_header", ja_lines)
    return new_contents
```

`_translate_new_file` でも同様に構築後に呼び出す。

#### 適用順序

`_process_file` 内:
1. `new_contents` 構築 (全ブロックイテレーション)
2. `_dedup_sections(new_contents, up_blocks)` — テキスト重複除去
3. `_enforce_heading_structure(new_contents, up_blocks)` — レベル強制 (**新規**)
4. `_reconstruct_file(new_contents)` — ファイル書き出し

---

### 9.26 訳漏れの検出 (翻訳カバレッジ)

マニフェストの `synced` は「日本語ファイルに訳が存在する」ことを意味しなければならない。日本語を確認せずに `synced` で登録すると、訳漏れを sync-check で検出できなくなる (2026-09 に 16 ファイル・46 セクションの訳漏れが発生した原因)。

- 判定: 英語 (スナップショット) と日本語のブロックを `match_blocks` (5.3) で照合し、対応のない英語ブロックを候補とする。候補のうち、隣の英語ブロックに対応する日本語ブロックへ内容が統合されているもの (空行を消して結合したため、行数が「隣の英語ブロック + 候補」の行数以上になっている。文字数の比率では判定しない。JA の段落が長いのは統合のせいとは限らず、比率で判定すると本当の訳漏れを隠すため) は「統合済み」として除外し、残りを「欠落」とする (`_lib/anchor_matching.classify_unmatched_en_blocks`)
- 登録時 (`sync-init.py`、確定処理 7.3): 欠落ブロックを `untranslated` (`reason: missing`) で登録する。新規ファイルは翻訳に失敗したブロックを `untranslated` (`reason: failed`) にする (英語のまま書き出したブロックは、照合では訳があるように見えるため、失敗の一覧で指定する)
- 検知時 (`sync-check.py`、`sync-translate.py` のインライン sync-check): `synced` なのに欠落しているブロックを `MISSING` として報告し `untranslated` (`reason: missing`) にする。`untranslated` のブロックは、upstream で内容が変わっても (`edited`) 更新のプロンプトは使わず、英語から訳す (更新は既存の訳を直す処理であり、訳がないと英語のまま残るため)
- 更新時 (`_process_file`): 「統合済み」のブロックは、統合先の JA ブロックを行の境界で分割できる場合 (行数が統合された EN ブロックの合計と一致し、各部分の先頭のリスト記号も一致する) は分割して EN と同じブロック構成に戻し、ログに `SPLIT` を出す (`_lib/anchor_matching.split_absorbed_blocks`)。例: 説明文の直後に空行なしで `- ` の箇条書きが続き、1 つの段落として表示されていたもの。分割できないものは出力しない (翻訳して挿入すると内容が重複するため)

既知の限界: 手がかり (アンカー・英数字語) のない段落が、日本語側で順序を入れ替えられている場合や、`<<...>>` 形式のページ内リンクの書き方が翻訳で変わっている目次では、対応づけを誤ることがある。翻訳後のレビューで確認する。

### 9.27 ブロック間の空行 (レイアウト)

ブロック間の空行の数は EN に合わせる (`_block_gaps` で EN の各ブロックの直前の空行数を求め、`_reconstruct_file` に渡す)。EN で空行なしに続くブロック (見出しの直後の段落、`Expected output:` の直後の `[source,text]` など) は JA でも空行なしにし、EN で空行が 2 行ある箇所は 2 行にする。空行なしで続けると 1 つのブロックとして解析されてしまう組み合わせ (段落と段落など) に限り、空行を 1 行入れる。旧実装は固定の規則 (ブロック間に 1 行、リスト項目の間は 0 行) で空行を入れ直していたため、EN の空行が日本語では増減していた。

あわせて次の場合も処理する:

- AI の訳に、EN のブロックにはない空行が入った場合は除く (`_strip_inner_blank_lines`)。空行が入ると、`+` によるリストの継続が切れるなど、1 つのブロックが 2 つに分かれるため
- `- ` で始まる行だけの段落 (`- ` の箇条書きはブロック解析では段落として扱う) の訳で、リスト記号が落ちたり `・` に置き換わったりした場合は補う (`_ensure_dash_list`)
- upstream で空行だけが変わった場合、ブロックのハッシュは変わらないためブロックの状態は `synced` のままになる。処理フローのステップ 7 で、upstream がスナップショットと異なるページも処理対象にし、JA の空行を EN に合わせてスナップショットを更新する。AI API は呼び出さない

### 9.28 古い訳の検出 (STALE)

upstream でバージョンなどを属性参照 (`{ocp-min-version}`) に置き換えた変更は、英語の内容が変わるため `outdated` として訳が更新されるはずだが、スナップショットの更新だけが先に行われた場合などに、日本語にだけ古い値 (`4.18`) が残ることがある。マニフェストの状態は `synced` のままになるため、旧実装では検出できなかった。

- 判定: スナップショットの英語と日本語のブロックを照合し、英語にある属性参照 (`{nbsp}` などの組み込み属性を除く) と URL が日本語にないブロックを「古い訳」とする (`_lib/coverage.find_stale_block_ids`)。コード スパンやアンカーは、見出しへの参照などで正当に訳されることがあるため判定に使わない
- 検知時 (`sync-check.py`、`sync-translate.py` のインライン sync-check): `synced` のブロックを `STALE` として報告し `stale` にする (`audit_stale_blocks`)。旧実装は `new` に戻していたため、訳がないブロックと区別できなかった
- 更新時 (`_process_file`): 現在の訳をもとに、英語に合わせて更新する専用のプロンプト (`_build_refresh_prompt`) で訳し直す。属性参照と URL は英語と同じ表記で含めるよう指示する。upstream で内容も変わったブロック (`edited`) は、更新のプロンプトで同じ指示を加える
- 訳し直しても欠けている場合は `WARNING ... still stale (review needed)` を出す。確定処理の監査 (7.3) で再び `stale` と判定されるため、マニフェストには `stale` のまま残り、次の check でも報告される。旧実装は警告だけで `synced` にしていた

### 9.29 JA にだけあるアンカーとページ内参照の修復

日本語の見出しは Asciidoctor の自動 ID (`_storage_profile_parameters` など) が英語と異なるため、英語の見出しテキスト (`<<Quick Health Checks>>`) や自動 ID で参照している箇所は、日本語では参照先が見つからない。日本語では見出しにアンカーを付けて参照しているが、旧実装は英語のブロックだけを出力していたため、そのアンカーが消えていた。

- 見出しの直前の行にあるアンカー (`[[quick-health-check]]`) で、英語に対応するブロックがないものは、直後のブロックと一緒に引き継ぐ (`_ja_only_anchor_blocks`)。直後のブロックが upstream で移動した場合は、合成した対応 (5.6) で移動先に付ける
- 見出しを訳し直したときは、日本語の見出しの末尾にだけあったアンカー (`== 日本語の見出し [[id]]`) を付け直す (`_keep_ja_heading_anchor`)
- ファイルを書き出す前に、解決できないページ内参照 (`<<id>>`) を探す。見出しの数が英語と同じ場合に限り、同じ位置の日本語の見出しにアンカーを付け、英語の見出しテキストによる参照は ID による参照に書き換える (`_repair_xref_anchors`)。表示テキストのない参照は ID だけにし、日本語の見出しが表示されるようにする。修復できない参照は `WARNING unresolved reference` として報告する

### 9.30 照合の取り違えによる重複の防止

手がかり (アンカー・英数字語) のない箇条書きでは、照合を取り違えて、隣の項目の訳を更新の参考として渡すことがある。その結果、同じ訳が 2 回現れ、本来の項目の訳が欠ける。

- `outdated` のブロックの現在の訳 (版間の対応づけで組になった旧ブロックの JA) が、旧英語の訳として妥当か確かめる。日本語に残っている英数字語の半分以上が英語にも現れなければ、参考にせず英語から訳す (`_ja_reference_fits`)。ログに `REFSKIP` を出す
- ファイルを組み立てた後、英語の内容が異なるのに日本語が同じになったブロック (12 文字を超えるもの) を英語から訳し直す (`_find_conflicting_duplicates`)。訳し直すのは今回訳したブロックだけで、保持したブロックは対象にしない (今回訳したブロックが保持したブロックと同じ訳になった場合は、今回訳した方を訳し直す)。ログに `RETRANSLATE` を出す。英語が言い回しだけ異なる場合 (文字の一致率 0.7 以上。例: `Verify the filesystem reflects ...` と `Confirm the filesystem now reflects ...`) は同じ訳で正しいため対象外

### 9.31 日本語や空白を含むパス

Git のファイル一覧は NUL 区切り (`-z`) で読む。改行区切りの出力では、`core.quotePath` が既定の true のとき日本語などを含むパスが引用・エスケープされ (`"modules/x/\346\247\213.png"`)、実際のパスと一致しない。旧実装ではアセット同期 (9.11) がこのパスを upstream にないものとみなし、日本語名の画像を削除していた。`find-duplicates.py` も同じ方法でファイル一覧を読み、未追跡の新規ページも対象にする。

### 9.32 リスト項目の中のコードブロック

リスト継続 (`+`) の後のコードブロックは、リスト項目のブロックの一部になる (2.3)。旧実装はリスト項目全体を AI に渡し、訳文をそのまま使っていたため、9.19 と同じ崩れ (表の空白が詰まって罫線図の枠がずれる、YAML のインデントが崩れる、コードが訳される) がリスト項目の中で起きていた。例: `natural-language-vm-create` のパラメーター表、`ai-vm-rebalance` の結果表。

- 翻訳後 (`_finalize_translation`): 訳文の中のコードブロックを、EN のリスト項目の中の同じ順番のコードブロックと 9.19 の方式で結合する (`_restore_embedded_code`)。コードは EN、タイトルとコメントの訳は JA。コードブロックの範囲は、デリミタと、その直前の属性行・タイトル行 (`_embedded_code_ranges`)
- 見出しが変わったセクションの子も、ほかのブロックと同じく 1 つずつ比べる (5.5)。変わっていない子は保持し (コードも JA のまま)、変わった子は更新する。旧実装にあった、見出しのリネームで旧セクションの訳を使うブロックのコードを EN に戻す処理 (`_restore_kept_code`、ログの `CODEFIX`) は廃止した。旧実装は配下を旧訳のままコピーしたため、EN の変化を取り込む代わりにコードだけを戻していた
- `synced` のブロック: 中のコードブロックも含めて JA をそのまま使う (9.19 の「同期済みのブロック」)
- EN と JA でコードブロックの数が異なり対応づけられない場合 (AI がデリミタを Markdown のフェンスに変えた、など) は、訳文をそのまま使い、`WARNING ... code inside the block did not match EN` を出す。EN にはコードブロックがなく JA にだけある場合 (EN で消えたコードが訳に残った、AI がコードを足した) も、数が異なるものとして同じ警告を出す。旧実装は EN にコードブロックがなければ照合せずに訳文を通していた

以前の翻訳で崩れたコードは、EN が変わるまでそのまま残る。`check-code.py` で調べる (9.35)。

### 9.33 出力例や図で訳した本文の保持

判断ツリーの説明 (`vm-lifecycle-states`) やエージェントの出力の見出し (`agentic-vm-management` の `getting-started`、`vm-clone`) のように、出力例や図の本文の一部を日本語に訳したものがある。旧実装は 9.19 の方式でコードブロックの本文に常に EN の行を使っていたため、これらがページを処理するたびに EN に戻っていた。

`synced` のブロックを組み立て直さないようにした (9.19 の「同期済みのブロック」) ため、EN が変わらない限り訳は残る。

リテラルブロック (`....`) も同じく、`synced` なら JA をそのまま使う (`_is_literal_block_lines` で JA がリテラルブロックであることを確かめる)。旧実装は `literal_block` を常に upstream の行にしていたため、同じページの別のブロックが変わっただけで、訳した図 (`custom-golden-images`、`cloning-vms`) や、JA で直した桁揃え (`live-migration`、`vm-export-import`) が警告なしで EN に戻っていた。EN が変わったリテラルブロック (`outdated`) は、警告を出さずに EN の行にする。

`check-code.py` (9.35) は、次の条件をすべて満たすコードブロックを、意図して訳したものとみなしてずれとして報告しない (`_keep_ja_text_code`)。

- 言語が `_TEXT_LANGS` (`text`、`txt`、`plaintext`、`markdown`、`md`、言語の指定なし) のもの
- JA の本文に日本語がある
- JA の本文のうち、日本語を含まない行がすべて EN の本文にある (空白の違いは無視)。訳していない行が崩れていないことの確認。訳に含めて省いた行はあってもよい。Markdown のフェンス (```) は、EN の本文にあれば例の一部として比べる (EN にないものは、AI が混ぜたものとして外す)

EN が変わったブロック (`outdated`) では、古い訳を残さずに EN の本文を使い、`WARNING ... was replaced with EN` を出す (単独のコードブロックは `Japanese text in the code block was replaced with EN`、ブロックの中のコードブロックは `Japanese text in a code block inside the block was replaced with EN`)。必要なら手で訳し直す。

### 9.34 用語の自動修正と検査

用語集 (`_TERM_GLOSSARY`) はプロンプトに入れているが、AI が従わないことがある (例: control plane を「コントロールプレーン」、namespace を「名前空間」と訳す)。用語集のうち機械的に判定できるものは、規則にして翻訳の後に当てる。

- 規則は `sync-translate.py` の用語集の隣に置く。`_TERM_FIXES` は機械的に直せるもの (`(正規表現, 置換)`。例: 「ワーカーノード」→ `Worker Node`、「レイヤー 2」→ `Layer 2`、長音符の有無)。`_TERM_CHECKS` は、原文や文脈によって直し方が変わるため報告だけするもの (例: 「ストレージクラス」は原文のスペースの有無で `StorageClass` か `Storage Class` に、「ネットワークポリシー」は原文の表記どおりに)。用語集を変えたら、この 2 つも合わせて変える
- 規則を当てる範囲は `_lib/terms.py` が決める。日本語を含む行だけを対象にし、コードブロック (コメントを訳す言語 `_COMMENT_LANGS` の、日本語のコメントは対象)、バッククォートの中 (二重バッククォートを含む)、URL、xref / link / image の参照先、`<<id`、`[[id]]`、属性参照、日本語を含まない引用は除く。行末のコメントは、空白の後にあり引用符の外にある `#` から始まるものだけを認める (`echo "a # b"` の `#` はコマンドの一部)
- 規則は、変化がなくなるまで繰り返し当てる (最大 5 回)。規則の順序によっては 1 回で直りきらないものがあるため (例: 「仮想化オペレーター」)。置き換えた英語と日本語の間にはスペースを入れる。コードのコメントは書式整形 (step 8g) の対象外のため
- 見出しは自動では直さない。直すと自動 ID が変わり、ページ内参照が切れることがあるため。`TERMCHECK ... (heading)` として報告する
- 7.4 ステップ 8g (新規ページはステップ 5) で、今回訳したブロックにだけ `_TERM_FIXES` を当て、置き換えたファイルを `TERMFIX` で表示する。保持したブロックには当てない (7.4「保持したブロックへの変更」)。置き換えた英語の前後のスペースは、続く書式整形で入る。ステップ 11 で、今回処理したファイルに残った問題 (見出しの中のものと `_TERM_CHECKS` に当たるもの) を `TERMCHECK` で表示する
- `check-terms.py` は、同じ規則を任意のファイルに当てる (`--fix` で直す。`--changed main` で main から変えたページだけ)。手で直した後や、翻訳後の確認に使う
- コードブロックの中の日本語は、翻訳で EN のコメントを訳したものに限られる (EN に日本語はなく、コメント以外の行は、EN が変わったブロックを組み立てるときに EN の行になる。9.19)。そのため、コメントの中の用語を直しても、EN のコードは変わらない。以前の翻訳でコメント以外の行に日本語が残っているものは、`check-code.py` が報告する (9.35)

既知の限界: 「調整」(reconcile の誤訳) のように、通常の語と区別できないものは規則にできない。翻訳後のレビューで確認する。

### 9.35 コードブロックのずれの検出 (`check-code.py`)

`synced` のコードブロックは JA をそのまま使う (9.19) ため、以前の翻訳で崩れたコード (空白が詰まった表、訳されたコマンド、古い版のコード) は、EN が変わるまで残る。`check-code.py` はこれを見つける。

```bash
python3 tools/translation/check-code.py                  # modules/ 全体
python3 tools/translation/check-code.py modules/storage  # 一部だけ
python3 tools/translation/check-code.py --changed main   # main から変えたページだけ
python3 tools/translation/check-code.py --diff           # 差分も表示する
python3 tools/translation/check-code.py --fix-whitespace # 空白だけ違うものを EN の行に戻す
python3 tools/translation/check-code.py --fix            # 直せるものをすべて EN の行に戻す
```

- 比べる EN は `originals/` のスナップショット (JA が対応している原文)。パスはリポジトリのルートからの相対パスにして探す (絶対パスでもよい)。スナップショットがないページは比べられないものとして報告する
- ページの中のコードブロック (リスト項目の中のものを含む。範囲は `_embedded_code_ranges`) を順に対応づける。数が EN と違うページは比べずに報告する (EN にない古いブロックが JA に残っている、など。手で確認する)
- 各ブロックを 9.19 の方式で EN の行に戻し、元の JA と違えばずれとして報告する。タイトルとコメントの訳はずれにならない。出力例や図で訳した本文 (9.33) は、本文を JA のまま、属性行とデリミタだけを EN と比べる
- 開始デリミタより前の行は、属性行、タイトル行の順に並べてから比べる。ブロックパーサ (`parse_blocks`) がこの順でブロックを組み立てるため、同期で書き出した JA は、EN の原文が `.Title` を先に書いていてもこの順になる
- EN に属性行がなく、JA の直前の行が段落の行なら、JA にだけある `[source,text]` はずれとみなさず、`--fix` でも外さない。直前の行が見出しになるのに `[source,text]` がないものは「見出しとして読まれる」と報告し、`--fix` で補う (9.36)
- ずれは 3 種類に分ける: 空白だけ違う / 内容が違う / 自動では直せない (ほかに、9.36 の「見出しとして読まれる」がある)。最後のものは次のどれか
  - EN とほとんど対応しない: コード行を空白を正規化して比べ、似ている割合が 0.5 未満 (取り違えの可能性)。`#` をコメントとする言語 (`_COMMENT_LANGS`) ではコメントの行と行末のコメントを除く。それ以外の言語 (`console` など) の `#` で始まる行はプロンプトや出力なので残す
  - 戻すと日本語のコメントが消える: JA のコードが EN と対応しない、コメントのある行のコードが EN と違う、EN にないコメントが JA にある (EN にコメントが 1 つもない場合を含む)、など
  - コメントに見える行がデータかもしれない: JA から取り込んだコメントに日本語がなく、同じ位置の EN の行と違う (Python の三重引用符の中の `#` の行、ヒアドキュメントなど)。訳ではないため、値が変わった可能性がある。同じ値の行がほかにあっても見逃さないよう、ブロック全体ではなく同じ位置の行と比べる
  - 行末の `#` 以降がコメントか判断できない: 9.19 の結合は、引用符を閉じないまま終わる行 (YAML の `Don't` など) では最初の ` #` で行を分ける。その行で引用符の中の `#` 以降を JA から取り込むと、コマンドの違いを見逃す。結合した結果と EN を、引用符を見てコメントを外した部分 (`_lib/terms.py` の `_comment_start`) で比べ、違えばこちらに分ける。こうした行は、行末のコメントを訳していると誤ってこちらに入ることがある
- `--fix` は前の 2 種類 (と「見出しとして読まれる」もの) を EN の行に戻し、`--fix-whitespace` は空白だけ違うものだけを戻す。内容が違うものは、EN が更新されたのに訳が古いままのこともあるため、前後の本文も原文と比べてから、そのページを指定して `--fix` で直す
- 直したブロックの行は、元のブロックの同じ位置の行の改行コードにする (LF と CRLF が混ざったページでも、ほかの行を変えない)
- 報告するものが残れば終了コード 1

既知の限界: ヒアドキュメント、YAML のブロックスカラー、Python の三重引用符の中にある `#` の行は、データであってもコメントとして扱う。日本語に訳されていれば、訳したコメントとみなしてずれにしない (日本語がなく EN と違うものは報告する)。翻訳 (9.19) もこれらの行をコメントとして訳すため、区別するには言語ごとの構文解析が必要になる。日本語版でこうした行が訳されていないかは、レビューで確認する。

使う場面:

- 翻訳の実行後 (`--changed main`)
- manifest を作り直した (sync-init) 後。sync-init は内容を比べずにブロックを `synced` にするため、古い版のコードが `synced` として残る

### 9.36 setext 形式の見出しを防ぐ `[source,text]`

#### 背景

Asciidoctor は、段落の 1 行目の直後に下線の行があると、2 行を setext 形式 (2 行) の見出しとして読む。コードブロックの開始デリミタ `----` も下線になる。条件は Asciidoctor の `setext_section_title?` と同じで、次のすべてを満たすもの (`_is_setext_title`)。

- 下線の行が `=`、`-`、`~`、`^`、`+` のどれか 1 文字の繰り返し
- 上の行が `.` で始まらず、英数字 (漢字とかなを含む) を含む
- 2 行の長さの差が 2 未満。サイトをビルドする Asciidoctor.js は UTF-16 の単位で数える (絵文字は 2)

英語の「Example output:」(15 文字) は `----` (4 文字) と長さが違うため見出しにならないが、日本語の「出力例:」(4 文字) や「事象:」(3 文字) は見出しになる。見出しの後はデリミタの対応がずれ、コードの `# ...` の行がレベル 0 の見出しとして読まれてビルドがエラーになる (lvm-operator と lvm-troubleshooting で 53 件)。行がずれない場合は、エラーなしでページに余分な節ができる。

見出しになるのは、ブロックの始まり (空行、見出し、アンカー、属性行、タイトル行、コメント、閉じたブロックの後) にある段落の 1 行目だけ。段落の 2 行目以降の直後のデリミタは段落を閉じるだけで、見出しにはならない。リスト継続 (`+`) の後と、デリミタ付きブロック (`====`) の中でも見出しにならない。

デリミタの前に属性行があれば見出しにならない。以前の日本語版はこのために `[source,text]` を入れていたが、EN にない行のため、`check-code.py --fix` と、EN の行での組み立て直し (9.19) が外していた。

#### 処理

- 組み立て直し (step 8): EN のコードブロックに属性行がなく、JA に `[source,text]` があり、JA の直前の行が段落の行 (`_is_text_line`) なら、`[source,text]` を残す (`_keeps_ja_attrs`)。ほかの属性行は残さない。EN で消えた古い属性行 (`[source,bash,role=execute]` を出力例から外したもの、など) を残さないため。外したことで見出しになる行には、step 8g の補完が `[source,text]` を補う。直前の行はページのブロックをすべて訳し終えるまで決まらないため、書き出す前に当てる。`synced` のブロックは JA をそのまま使うため、属性行も残る
- 補完 (step 8g。新規ページは step 5): 今回処理したファイルで、見出しになる行 (`_setext_title_delims`) の直後のコードブロックに `[source,text]` を補い、`SETEXT` と表示する。CRLF の行に補うときは CRLF にし、ほかの行の改行コードは変えない。行の長さで決まるため、書式整形の後、書き出す直前に行う (訳文「例1」は、整形で「例 1」になってから見出しになる長さになる)。リスト継続の後とデリミタ付きブロックの中は区別せずに補う (補っても害はない)。EN でも同じ位置のコードブロックの直前の行が見出しになるものは補わない。`----` を下線にした本物の見出しが 2 つあると、2 つの下線をコードブロックの開始と終了と取り違えるため。EN と JA でコードブロックの数が違い、位置を対応づけられないときは、EN に見出しになる形が 1 つもなければすべて補い (JA のものはどれも偶然できたもの)、あれば補わずに `WARNING` (`may be read as a heading`) で報告する
- `check-code.py` (9.35): 組み立て直しと同じ条件で、JA の `[source,text]` をずれとみなさない。EN の行に戻すと直前の行が見出しになるブロック (JA の別の属性行を外すとき、JA に属性行がないとき) は、戻した結果に `[source,text]` を入れる。JA に属性行がなく、ほかは EN と同じものは「見出しとして読まれる」と報告する。`--fix` が見出しを作らないため。EN でも直前の行が見出しになるもの (本物の見出し) には入れない

`[source,text]` は、日本語版のほかの出力例でも使っている形で、ハイライトはされない。

既知の限界: `----` を下線にした本物の見出し (setext 形式) を使うページは扱えない。ブロックパーサ (`parse_blocks`)、`_embedded_code_ranges`、`check-code.py` は `----` を常にコードブロックのデリミタとして扱うため、下線と開始デリミタを組にしてしまう。このプロジェクトの原文は `==` の見出しだけを使う。

見出しになる形は、コードブロックの直前の行についてだけ調べる。`====` などほかのデリミタの直前の行は調べない (今のページで段落の行の直後にある `====` は、どれも見出しになる長さではない)。

## 10. 既存翻訳の初期化手順

本リポジトリには、ツール導入前に翻訳済みのファイルが 53 件 (他に JA 独自ファイル 5 件) 存在する。これらを正しく管理対象に登録するには、**翻訳元となった時点の upstream コンテンツ** を基準にスナップショットを取る必要がある。

### 10.1 背景

本リポジトリは upstream コミット `70218468` (2026-06-09) 時点の英語コンテンツを元に、2026-06-12 に AI (RCB/Gemini) で一括翻訳された。`sync-init.py` のデフォルト (`--upstream-ref upstream/main`) で初期化すると最新の upstream を基準にしてしまい、fork 以降に upstream で追加・変更されたコンテンツも `synced` 扱いになる。

### 10.2 初期化手順

```bash
# 1. upstream remote を追加・フェッチ
git remote add upstream https://github.com/RedHatQuickCourses/ocp-virt-cookbook.git
git fetch upstream

# 2. fork 時点の upstream コミットを基準にスナップショットを取得
python3 tools/translation/sync-init.py --upstream-ref 70218468

# 3. (参考) 構造一致バリデーションで AI 翻訳時の欠損・余剰を確認
python3 tools/translation/validate-structure.py

# 4. AI で差分を一括翻訳し、日本語ファイルに適用 + sync-mark.py 自動実行
#    構造不一致 (欠損セクション・余剰ブロック) も自動修正される
python3 tools/translation/sync-translate.py

# 5. synced として登録したコードブロックが EN からずれていないか調べ、直す
python3 tools/translation/check-code.py
python3 tools/translation/check-code.py --fix
```

### 10.3 各ステップの説明

**ステップ 2** により、fork 時点の英語原文がスナップショットとして保存される。日本語ファイルと照合し (9.26)、対応する訳があるブロックは `synced`、欠落しているブロックは `untranslated` として登録される。

**ステップ 3 (参考)** により、AI 翻訳時に欠落したセクション (例: `vm-lifecycle-states.adoc` の `== See Also`) や余剰ブロック (例: `vm-templates.adoc` の余分な NOTE ブロック)、コードブロック内コメントの誤翻訳を事前に確認できる。ステップ 4 で自動修正されるのは、英語の変化か未訳・古い訳のあるページ (7.4 ステップ 7)。JA の余剰だけがあるページは処理しないため、このステップの報告を見て手で直す。

**ステップ 4** (`sync-translate.py`) により、以下が自動的に処理される:
- **構造不一致の自動修正** (当時の処理フロー 7d2。現在は 7.4 ステップ 8g の組み立てと 5.6 の JA の余剰の扱い): 欠損ブロック (スナップショットに存在するが JA にない) は翻訳して挿入、余剰ブロック (JA にあるがスナップショットにない) は削除。これにより 1:1 のブロック対応が確立される
- **upstream 差分の翻訳**: fork 以降の `outdated` / `new` ブロックが AI で翻訳される
- **コードブロック修正**: `outdated` / `new` のコードブロックは、コードを英語原文の行で組み立てる (9.19)。`synced` のブロックは日本語のまま残すため、ステップ 5 で調べる
- **attachments/images の同期**: 変更された YAML マニフェストや画像が upstream で上書きされる
- 書式整形ツールの自動実行と `sync-mark.py` によるマニフェスト更新も行われる

**ステップ 5** (`check-code.py`) により、`synced` として登録したコードブロックのうち、英語原文からずれているもの (コードの誤翻訳、空白の崩れ、古い版のコード) を見つける (9.35)。`sync-init.py` はブロックの内容を比べずに `synced` にするため、ステップ 4 では直らない。内容が違うものは、前後の本文も原文と比べてから `--fix` で直す。

### 10.4 初期化後の状態

```
=== 初期化直後の想定状態 ===

sync-init.py 実行後:
  管理対象ファイル:      53 / 77 upstream page files
  全同期済み (fork時点):  53  ← sync-init.py で登録済み (JA独自5件はスキップ)
  構造不一致:             数件  ← AI 翻訳時の欠損・余剰 (sync-translate.py で自動修正)

sync-translate.py 実行後:
  構造不一致:             0件  ← 欠損ブロック挿入、余剰ブロック削除済み
  outdated/new ブロック:  0件  ← fork 以降の変更を全て翻訳済み
  新規ファイル:           24件翻訳済み  ← fork 以降に upstream で追加されたページファイル
  新規 attachments:       55件コピー  ← 新規ページに対応する YAML/スクリプト等
  新規 images:            24件コピー  ← 新規ページおよび既存ページ向けの画像
  attachments 更新:       17件  ← fork 以降に upstream で変更された既存ファイル
```

### 10.5 注意事項

- `--upstream-ref 70218468` は **初回の初期化時のみ** 使用する。以降の `sync-check.py` / `sync-mark.py` は `upstream/main` (デフォルト) を使用する。
- fork 後にこのリポジトリ側でレビュー・修正を加えたファイル (例: `first_review` ブランチでの変更) は、日本語テキストが更新されているが、スナップショットの基準は fork 時点の英語のままとなる。これは正しい動作であり、upstream 側の変更のみを追跡する設計に合致する。
- AI 翻訳時の構造不一致 (欠損セクション、余剰ブロック) は `sync-translate.py` が自動修正する。`synced` のコードブロックのずれは `check-code.py` で調べて直す (ステップ 5)。

---

## 11. 受け入れ条件と回帰テスト (版間の対応づけ)

版間の対応づけ (5.5、5.6) と、それに合わせた check・translate・mark・再開の変更は、次の条件を満たすことを `tests/` で確かめる。各条件をテストケースに分けたもの (入力、期待する結果、入れる PR) は `SYNC-TEST-SPEC.md` にある。AI は既存の `_FakeAI` (呼び出しを記録する偽物) に置き換える。

### 11.1 受け入れ条件

1. **挿入と編集が隣り合う場合** (`vm-configuration/pages/index.adoc` を縮小した E2E): スナップショットに 15 項目、upstream で 8 番目の項目の文を変え、その直後に 1 項目を挿入する。
   - check: `OUTDATED topics/list_item/7`、`NEW topics/list_item/8` だけを報告し、後ろの 7 項目は `kept (IDs shifted)` に数える。`--verbose` の diff は旧 `/7` と新 `/7` の組、日本語の行番号は旧 `/7` のもの
   - translate: AI の呼び出しは 2 ブロックだけ。更新のプロンプトに渡す旧英語と JA は旧 `/7` のもの。旧 `/8`-`/14` の JA に入れておいた手直しが、新 `/9`-`/15` に行単位でそのまま残る
   - mark 後: マニフェストの全 ID とハッシュが新しいスナップショットと一致し、`synced_at` は保持した項目で前の値のまま
   - 同じ版でもう一度 translate を実行すると、AI の呼び出しは 0 件
2. **途中で失敗した後に upstream が進む場合**: 挿入と並べ替えのあるページで API を 1 ブロックだけ失敗させる。
   - 日本語ファイルは書き換わらず、マニフェストとスナップショットも前のまま
   - upstream の ref を新しいコミットに進めてから `--resume` すると、記録した SHA で続け、成功していたブロックは API を呼ばずにキャッシュから使う。失敗したブロックだけを呼び直し、書き出しと確定は記録した SHA で行う

### 11.2 回帰テスト

- **対応表の単体テスト**: 先頭・中央・末尾への挿入と削除、末尾のブロック 1 つだけの編集 (右側は番兵が境界になる)、骨格が空のページ、隣り合うブロックの入れ替え、`A B C D → B D C A` (骨格は最長増加部分列で決まり、同じ長さなら辞書順で最小)、セクションをまたぐ移動、種別の変更、見出しの変更と本文の編集の同時発生、子がすべて編集された見出しの変更 (対応づけない)、明示アンカーと子のまとまりが別の相手を示すセクション (対応づけない)、同じ内容のブロック (`Expected output:` など) に異なる手訳や異なる状態がある場合。旧・新の各インデックスが最大 1 回しか組に使われないこと、根拠のない旧ブロックを組にしないこと、`A B → B` で旧 `/0` (削除) と新 `/0` (旧 `/1` と同じ内容) を区別すること、旧 `X X` (手訳が異なる) と新 `X Y` で、曖昧な候補の旧 `X` を `Y` と組にしないことを確かめる
- **ID の重複**: 同じ親の下に同名の見出しが 2 つあるページで、2 つ目のセクションの ID が `~2` 付きになり、マニフェストのキー数がブロック数と一致すること。明示アンカー `[[setup~2]]` のセクションがあるページでは、生成する番号がそれを避けること
- **識別子の競合**: 旧のブロックのアンカーとコード本体が、新の別々のブロックを指す場合に、どちらとも組にせず、後の手順でも組にしないこと。同名の見出しが 2 つあり配下がすべて編集された場合に、見出しを重複の手順で組にしないこと
- **英日の照合との合成**: 移動したブロックに JA にだけあるアンカー、統合済み段落、訳したコード例が付いている場合。分割できない統合段落の構成員が、新で順序を変えた場合 (`B A`) と、片方だけ移動・削除された場合に、内容を二重に出力したり一緒に削除したりせず `HOLD` になること。曖昧な候補の片方にだけ JA にだけあるアンカーが付いている場合に `REVIEW` になること
- **状態と再実行**: check を 2 回実行したとき、英語の変化の報告は同じで (曖昧な候補の保存前の状態が `synced` と `stale` に分かれていても同じ)、1 回目の `MISSING` が 2 回目は `UNTRANSLATED` になり、2 回目はマニフェストを変えないこと。`NEW` の位置で、前後の組の日本語の行が逆順になる場合に `mapping not available` になること。移動する `untranslated` / `stale` のブロック、`edited` かつ `untranslated` のブロック (英語のまま残った失敗ブロックを「現在の日本語訳」として渡さない)、`edited` かつ `stale` のブロック、並べ替えだけのページの mark
- **中断と復旧**: 既存ページで、日本語の書き出しの直後、マニフェストの書き出しの直後、スナップショットの書き出しの直後、`finalized` の記録の直前にそれぞれ中断して `--resume` し、中断しなかった場合と同じ ID・状態・`synced_at` になり、AI を呼び直さないこと。新規ページで、日本語の書き出しの直後に中断した場合 (再開で確定だけを行い、失敗ブロックは `untranslated` になる)、確定の後、`finalized` の記録の前に中断した場合 (登録し直さない)、失敗ブロックを含めて登録した同じ起動では訳し直さず、次の再開で失敗ブロックだけを訳すこと。マニフェストにない日本語ファイルがあるページを上書きせず `UNTRACKED` と報告すること。翌日に再開しても、確定の時刻が中断しなかった場合と同じになること。空行だけが変わったページで、手動の mark がマニフェストの書き出しの直後に中断した場合に、整合性の復旧が全文の比較で検出すること。スナップショットを消した後に中断し、旧コミットを読めない場合も、削除をやり直せること。`writing` で日本語が別の内容になっていた場合の `ERROR` と、手動の mark (`mark_confirmed` の記録) の後の再開で解消し、mark をしていなければ解消しないこと。手動の `sync-mark.py` がマニフェストの書き出しの直後に中断した場合に、次の check が整合性の復旧 (6.4.2) を行ってから監査すること。main から `--resume` して、記録したブランチ・モデル・範囲で続けること
- **キャッシュ**: 単体テストで、1 つのブロックのダイジェストの入力 (組になった旧英語、新英語、参考にした JA、前後の JA) を 1 つずつ変えると、そのブロックだけキャッシュに当たらないこと。CLI のテストで、モデルか thinking level を変えて再開すると、全ての対象がキャッシュに当たらないこと。重複の訳し直し、コードのタイトル、コメントの結果が、本文の結果と別のキーになること。バッチの応答の解析に失敗し、ブロックごとの呼び出しで成功した場合に確定できること
- **nav.adoc**: nav.adoc だけが変わった場合に nav の同期が 1 回だけ動き、ページの処理を通らないこと。表示テキストのない xref の追加では AI を呼ばないこと。同じ参照先で表示テキストが変わった場合 (空から文字列、文字列の変更) に訳し直すこと。表示テキストの翻訳に失敗したら nav.adoc を書き換えず、再開で訳すこと
- **保持したブロックの保護**: 用語の規則や書式に合わない保持ブロック (例: 「名前空間」、全角括弧)、用語集と異なる手訳の見出し、見出しが変わったセクションのリスト項目の中の訳したコードが、translate の後も変わらないこと。今回訳したブロックには規則が当たること。今回訳したブロックが保持したブロックと同じ訳になった場合に、今回訳した方だけを訳し直すこと
- **書き換えない約束**: `INCOMPLETE` と `HOLD` のページに日本語のアドモニションキーワードや重複した見出しを置き、translate の前後でバイト単位で変わらないこと
- **削除の判定**: `git ls-tree` が失敗した場合に、ページを削除せずにエラー終了すること。日本語ファイルが既にないページの、マニフェストとスナップショットが片付くこと。スナップショットを消した後、マニフェストのエントリを取り除く前に中断した場合に、次の実行で片付くこと
- **アセット**: ページの変化がなく、画像だけが upstream で変わった場合に同期すること。`_JA_GENERATED_ASSETS` を、通常の同期でも `appendix` モジュールの削除でも削除しないこと。ツリーにあるファイルの取得に失敗した場合に、削除せずにエラーにすること
- **version 1 の移行**: すべて `synced` / `new` で ID とハッシュがスナップショットと一致するマニフェストは読み替えられ (`new` は監査し直して `untranslated` / `stale` になる)、`outdated` / `removed` を含むものと、訳があり古くもない `new` を含むものはエラーになること

### 11.3 段階的な導入

実装は 2 つの PR に分ける。

- **PR 1** (版間の対応づけ、`sync-check.py` の報告、`sync-status.py`): 報告だけを変える (check の報告は `--dry-run` かどうかによらず新しい対応づけで出す)。`sync-check.py --dry-run` と `sync-status.py` を実行しても、マニフェスト (version 1 のまま) と `originals/` がバイト単位で変わらないことを CLI で確かめる。非 dry-run の check の書き込みは、PR 2 まで旧実装のまま (既存の E2E が `outdated` の保存を前提にしているため)。このため PR 1 の報告は、旧実装の check が書いた状態を、スナップショットに対する日本語の状態として読む: `outdated` と `removed` は `synced` (スナップショットに対する訳はある)、スナップショットにある ID の `new` はメモリ上で監査し直して `untranslated` か `stale` として表示し (どちらでもなければ `UNTRANSLATED (legacy new)`)、スナップショットにない ID の `new` (旧 check が upstream の ID で追加したもの) は無視する。version 1 のマニフェストで、ファイルがバイト単位で変わらないことと `STALE` の表示を、あわせて確かめる。status は、「要反映、翻訳 0 件」(並べ替えだけ、空行だけ、削除だけ)、同じページで「要反映」と「未訳あり」の両方、「upstream で削除」を、期待する出力として確かめる
- **PR 2** (translate、mark、再開、nav、マニフェスト version 2、check の書き込み): 非 dry-run の check がマニフェストに書くのは監査の結果だけであることを CLI で確かめる。11.1 の受け入れ条件はこの PR で満たす
