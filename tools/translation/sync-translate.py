#!/usr/bin/env python3
"""AI による自動翻訳スクリプト (SYNC-SPEC 7.4)。

upstream の対象版でのブロックの変化 (OUTDATED / NEW / REMOVED) と、未訳・古い訳
(untranslated / stale) を Gemini API で日本語ファイルに反映する。変わっていない
ブロックの訳はそのまま残す。翻訳作業は現在のブランチから作成した新規ローカル
ブランチ上で行い、人間がレビューできる状態で停止する (git add / git commit /
git push は行わない)。対象版は開始時に完全な SHA に固定し、ページごとに
日本語を書き出してから確定処理 (sync-mark.py と同じ) を行う。

使い方:
  # 全管理対象ファイルを upstream/main に合わせて翻訳
  # (デフォルト: モデル gemini-4-hydrogen、thinking level low)
  python3 tools/translation/sync-translate.py

  # sync-check.py が表示した版に合わせて翻訳
  python3 tools/translation/sync-translate.py --upstream-ref 9070170b8d74a9f327fa7b90bdc7262254b7267b

  # モデルを指定
  python3 tools/translation/sync-translate.py --model gemini-4-neon

  # thinking level を指定 (none で thinkingConfig を送らない)
  python3 tools/translation/sync-translate.py --thinking-level none

  # dry-run (翻訳対象のブロックを API で翻訳するが、ファイルには書き込まず、ブランチも作成しない。訳文は表示されず、ブロック ID だけが表示される)
  python3 tools/translation/sync-translate.py --dry-run

  # ブランチ名を指定
  python3 tools/translation/sync-translate.py --branch translate/2026-08-12

  # 中断した翻訳を再開 (最初の実行と同じ版・同じ範囲で続ける)
  python3 tools/translation/sync-translate.py --resume
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter
from typing import NamedTuple

sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

from _lib.block_parser import (
    Block,
    find_duplicate_ids,
    generate_block_ids,
    parse_blocks,
)
from _lib.common import in_scope, is_sync_target, repo_relative
from _lib.composition import SYNCED
from _lib.coverage import stale_refs
from _lib.en_alignment import UNCHANGED
from _lib.finalize import (
    SNAPSHOT_DIR,
    FinalizeError,
    MigrationError,
    entry_matches_blocks,
    finalize_file,
    migrate_v1,
    parse,
    read_text,
    snapshot_path,
    verify_snapshots,
)
from _lib.formatting import format_text
from _lib.git_utils import (
    GitError,
    git_branch_exists,
    git_current_branch,
    git_fetch,
    git_ls_tree_checked,
    git_remote_exists,
    git_resolve_commit,
    git_show,
    git_show_binary,
    git_status_clean,
    git_switch,
    git_switch_create_branch,
)
from _lib.manifest import (
    MANIFEST_PATH,
    ManifestError,
    _utc_now_iso,
    atomic_write_text,
    load_manifest_checked,
    remove_file_entry,
    save_manifest,
)
from _lib.progress import (
    PROGRESS_PATH,
    ProgressError,
    delete_progress,
    load_progress,
    save_progress,
    text_hash,
)
from _lib.sync_analysis import FileAnalysis, analyze_file, select_targets, write_audit
from _lib.terms import _scan_comment, apply_fixes, find_issues

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_IMMUTABLE_TYPES = frozenset({"literal_block", "block_attribute"})
_RE_LITERAL_DELIM = re.compile(r"^\.{4,}\s*$")


def _is_literal_block_lines(lines: list[str]) -> bool:
    """行がリテラルブロック (``....`` で囲んだもの) か。

    同期済みのリテラルブロックで JA を残すときに、照合の取り違えで別の種類の
    ブロックを入れないための確認。
    """
    delims = [i for i, line in enumerate(lines) if _RE_LITERAL_DELIM.match(line)]
    return len(delims) >= 2 and delims[-1] == len(lines) - 1


_RE_COMMENT_LINE = re.compile(r"^(\s*#\s?)(.*)")
_NO_TRAILING_BLANK = frozenset({"block_attribute", "block_title"})
_RE_ADMONITION_PREFIX = re.compile(
    r"^(NOTE|WARNING|IMPORTANT|CAUTION|TIP):\s*"
)
_TRANSLATED_ADMONITION_MAP: dict[str, str] = {
    "注": "NOTE", "注記": "NOTE", "注意": "CAUTION",
    "重要": "IMPORTANT", "ヒント": "TIP", "警告": "WARNING",
}
_HEADING_GLOSSARY: dict[str, str] = {
    "See Also": "参照",
    "Additional Resources": "追加リソース",
    "Summary": "まとめ",
    "Prerequisites": "前提条件",
    "Cleanup": "クリーンアップ",
    "Overview": "概要",
    "Troubleshooting": "トラブルシューティング",
    "Next Steps": "次のステップ",
    "Best Practices": "ベストプラクティス",
}
# 照合は大文字と小文字を区別しない (upstream は Additional resources と
# Additional Resources の両方を使う)
_HEADING_GLOSSARY_FOLDED: dict[str, str] = {
    en.casefold(): ja for en, ja in _HEADING_GLOSSARY.items()
}


def _heading_glossary_lookup(en_text: str) -> str | None:
    """英語の見出しテキストの用語集の訳語 (大文字と小文字を区別しない。9.18)。"""
    return _HEADING_GLOSSARY_FOLDED.get(en_text.casefold())

# 訳語の用語集 — 全翻訳プロンプトに含める。既存訳 (modules/) で多数派の表記に
# 合わせている (2026-12 時点の集計)。表記を変える場合は、既存訳の一括置換と
# あわせてここを更新すること。
_TERM_GLOSSARY: tuple[tuple[str, str], ...] = (
    ("VM", "VM のまま (「仮想マシン」に言い換えない。原文が virtual machine の場合は「仮想マシン」)"),
    ("Operator", "Operator のまま (「オペレーター」にしない)"),
    ("Kubernetes / KubeVirt のリソース種別 (Pod, DataVolume, DataSource, "
     "StorageClass, PersistentVolumeClaim, VirtualMachine など)",
     "英語のまま (カタカナにしない)"),
    ("namespace / namespaces / Namespace",
     "namespace (頭文字は小文字。「名前空間」にしない。コードと `kind: Namespace` などの"
     "バッククォート内はそのまま。namespace selector も小文字)"),
    ("bond / bonds (ネットワークのボンディング)", "英語のまま (「ボンド」にしない)"),
    ("hosted control plane / hosted control planes / Hosted Control Planes",
     "Hosted Control Plane (頭文字を大文字にした単数形。「ホストされたコントロールプレーン」"
     "にしない。リソース種別の HostedControlPlane はそのまま)"),
    ("hosted cluster / hosted clusters",
     "Hosted Cluster (頭文字を大文字にした単数形。「ホストされたクラスター」にしない。"
     "リソース種別の HostedCluster はそのまま)"),
    # 次の語は、原文が小文字や複数形でも、頭文字を大文字にした単数形に揃える
    ("control plane / control planes",
     "Control Plane (「コントロールプレーン」にしない)"),
    ("control plane node / control plane nodes",
     "Control Plane Node (「コントロールプレーンノード」にしない)"),
    ("worker node / worker nodes",
     "Worker Node (「ワーカーノード」にしない)"),
    ("nested virtualization / Nested Virtualization",
     "Nested Virtualization (「ネストされた仮想化」にしない)"),
    ("virtualization operator / virtualization operators / Virtualization Operator",
     "Virtualization Operator (「仮想化 Operator」にしない。"
     "OpenShift Virtualization Operator はそのまま)"),
    ("guest agent / guest agents / QEMU guest agent",
     "Guest Agent (頭文字を大文字にした単数形。QEMU guest agent は「QEMU Guest Agent」。"
     "「ゲストエージェント」にしない。パッケージ名やサービス名の qemu-guest-agent はそのまま)"),
    ("access mode / access modes (PVC のモード。フィールド名 accessModes は除く)",
     "Access Mode (頭文字を大文字にした単数形。「アクセスモード」にしない。"
     "スイッチポートの access mode は別の語)"),
    ("volume mode / volume modes (PVC のモード。フィールド名 volumeMode は除く)",
     "Volume Mode (頭文字を大文字にした単数形。「ボリュームモード」にしない)"),
    ("volume binding mode / volume binding modes (フィールド名 volumeBindingMode は除く)",
     "Volume Binding Mode (頭文字を大文字にした単数形。「ボリュームバインディングモード」にしない)"),
    ("binding mode / binding modes (StorageClass のボリュームのバインディングモード)",
     "Binding Mode (頭文字を大文字にした単数形。「バインディングモード」にしない)"),
    ("volume binding",
     "Volume Binding (頭文字を大文字にする。「ボリュームのバインディング」にしない)"),
    ("PVC binding",
     "PVC Binding (頭文字を大文字にする。「PVC バインディング」にしない。"
     "ネットワークの bridge binding や RBAC の RoleBinding は別の語)"),
    ("reclaim policy / reclaim policies",
     "Reclaim Policy (「回収ポリシー」「リクレームポリシー」「リクレイムポリシー」にしない)"),
    ("eviction policy / eviction policies",
     "Eviction Policy (頭文字を大文字にする。「退避ポリシー」「エビクションポリシー」にしない)"),
    ("eviction strategy / eviction strategies",
     "Eviction Strategy (「エビクション戦略」「退避戦略」にしない)"),
    ("evict / evicted / eviction",
     "Evict / Eviction (「エビクト」「エビクション」にしない。例: 「VM が Evict されます」)"),
    ("StorageClass / StorageClasses / storage class / storage classes",
     "原文がスペースなしなら StorageClass、スペースありなら Storage Class "
     "(単数形にする。「ストレージクラス」にしない)"),
    ("default StorageClass / default storage class / default storage classes",
     "原文がスペースなしなら Default StorageClass、スペースありなら Default Storage Class "
     "(頭文字を大文字にした単数形。「デフォルト StorageClass」「デフォルトの Storage Class」にしない)"),
    ("StorageProfile / StorageProfiles / storage profile / storage profiles",
     "原文がスペースなしなら StorageProfile、スペースありなら Storage Profile "
     "(頭文字を大文字にした単数形。「ストレージプロファイル」にしない。"
     "アラート名の CDIStorageProfilesIncomplete はそのまま)"),
    ("default StorageProfile / default storage profile / default storage profiles",
     "原文がスペースなしなら Default StorageProfile、スペースありなら Default Storage Profile "
     "(頭文字を大文字にした単数形。「デフォルトのストレージプロファイル」「デフォルトの StorageProfile」にしない)"),
    ("default storage (storage class / storage profile が続かないもの)",
     "Default Storage (頭文字を大文字にする。「デフォルトストレージ」「デフォルトのストレージ」にしない。"
     "default storage class / default storage profile は上の項目に従う)"),
    ("ServiceAccount / ServiceAccounts / service account / service accounts",
     "原文がスペースなしなら ServiceAccount、スペースありなら Service Account "
     "(単数形にする。「サービスアカウント」にしない。フィールド名の serviceAccount / "
     "serviceAccountName と system:serviceaccount はそのまま)"),
    ("probe / probes (kubelet の probe、確認用に作るリソースなど)",
     "Probe (「プローブ」にしない。例: 「kubelet Probe」「Probe リソース」)"),
    ("network policy / network policies",
     "Network Policy (頭文字を大文字にした単数形。「ネットワークポリシー」にしない。"
     "リソース種別の NetworkPolicy / AdminNetworkPolicy、ファイル名の network-policies はそのまま。"
     "multi-network policy は別の語)"),
    ("role binding / role bindings (RBAC。リソース種別の RoleBinding は除く)",
     "Role Binding (頭文字を大文字にした単数形。「ロールバインディング」にしない。"
     "リソース種別の RoleBinding / ClusterRoleBinding とコマンドの rolebinding はそのまま。"
     "cluster role binding は「Cluster Role Binding」)"),
    # ここから下は、原文の表記どおりにするもの・訳語を決めたもの
    ("virtualization API / Virtualization APIs",
     "英語のまま、原文の表記どおり (「仮想化 API」にしない)"),
    ("multi-network policy (OVN-Kubernetes の MultiNetworkPolicy)",
     "英語のまま、原文の表記どおり (「マルチネットワークポリシー」にしない)"),
    ("Layer 2 / Layer 3 (Layer 1 なども同じ)",
     "Layer 2 / Layer 3 (頭文字を大文字にする。「レイヤー 2」にしない)"),
    ("node selector / node selectors / NodeSelector (VM の配置の規則。"
     "フィールド名 nodeSelector は除く)",
     "Node Selector (頭文字を大文字にする。「ノードセレクター」「NodeSelector」にしない)"),
    ("selector / selectors (単独。Service や NetworkPolicy の selector も含む。"
     "フィールド名 deviceSelector などは除く)",
     "Selector (頭文字を大文字にする。「セレクター」にしない。例: 「Service の Selector」)"),
    ("device selector / device selectors (LVM Storage のデバイスの選択。"
     "フィールド名 deviceSelector は除く)",
     "Device Selector (頭文字を大文字にする。「デバイスセレクター」にしない)"),
    ("label selector / label selectors (フィールド名 labelSelector は除く)",
     "Label Selector (頭文字を大文字にする。「ラベルセレクター」にしない)"),
    ("pod selector / pod selectors (フィールド名 podSelector は除く)",
     "Pod Selector (頭文字を大文字にする。「Pod セレクター」にしない)"),
    ("namespace selector / namespace selectors (フィールド名 namespaceSelector は除く)",
     "namespace selector (namespace と同じく小文字。「namespace セレクター」"
     "「Namespace Selector」にしない)"),
    ("node affinity / NodeAffinity (VM の配置の規則。フィールド名 nodeAffinity は除く)",
     "Node Affinity (頭文字を大文字にする。「ノードアフィニティー」「NodeAffinity」にしない)"),
    ("pod affinity / Pod Affinity (VM の配置の規則。フィールド名 podAffinity は除く)",
     "Pod Affinity (頭文字を大文字にする。「Pod アフィニティー」「PodAffinity」にしない)"),
    ("pod anti-affinity / Pod Anti-Affinity (VM の配置の規則。"
     "フィールド名 podAntiAffinity は除く)",
     "Pod Anti-Affinity (頭文字を大文字にする。「Pod アンチアフィニティー」"
     "「PodAnti-Affinity」にしない)"),
    ("anti-affinity (単独。VM の配置の規則)",
     "Anti-Affinity (頭文字を大文字にする。「アンチアフィニティー」にしない)"),
    ("affinity (単独。VM の配置の規則。node selectors, affinity など)",
     "Affinity (頭文字を大文字にする。「アフィニティー」にしない。IRQ affinity mask "
     "などカーネルの affinity mask は別の語)"),
    ("toleration / tolerations (Taint に対応する VM の配置の規則。"
     "フィールド名 tolerations は除く)",
     "Toleration (頭文字を大文字にした単数形。「容認」「トレレーション」にしない。"
     "動詞 tolerate の「許容する」はそのまま)"),
    ("volume group / volume groups (LVM)",
     "Volume Group (頭文字を大文字にした単数形。「ボリュームグループ」にしない。略称の VG はそのまま)"),
    ("thin provisioning pool (LVM)",
     "Thin Provisioning Pool (頭文字を大文字にした単数形。「シンプロビジョニングプール」にしない。"
     "lvcreate の --type thin-pool や thin-pool-1 のような名前はそのまま)"),
    ("Linux bridge / Linux bridges / Linux Bridge",
     "Linux bridge (原文の本文の表記。bridge は小文字の単数形。「Linux ブリッジ」にしない。"
     "CNI の種類やファイル名の linux-bridge はそのまま)"),
    ("OVS bridge / OVS bridges / OVS Bridge",
     "OVS bridge (原文の本文の表記。bridge は小文字の単数形。「OVS ブリッジ」にしない。"
     "OVS bridge mapping は「OVS bridge mapping」。インターフェースの種類の ovs-bridge はそのまま)"),
    ("primary UDN / primary UDNs",
     "Primary UDN (頭文字を大文字にした単数形。「プライマリ UDN」にしない。"
     "ラベル名の primary-user-defined-network や role: Primary はそのまま)"),
    ("persistent volume claim / persistent volume claims",
     "Persistent Volume Claim (頭文字を大文字にした単数形。「永続ボリューム要求」"
     "「永続ボリュームクレーム」にしない。リソース種別の PersistentVolumeClaim と略称の PVC はそのまま)"),
    ("thin pool / thin pools (LVM)",
     "Thin Pool (頭文字を大文字にした単数形。「シンプール」にしない。"
     "thin provisioning pool とは別の語として原文どおりに書き分ける)"),
    ("taint / taints (ノードに付ける配置の規則。フィールド名 taints とコマンドの "
     "oc adm taint は除く)",
     "Taint (頭文字を大文字にした単数形。Toleration と対にして「Taint と Toleration」。"
     "「テイント」にしない。tainted node は「Taint が設定されたノード」)"),
    ("single-worker cluster / single worker cluster",
     "単一の Worker Node を持つクラスター (「シングルワーカークラスター」にしない)"),
    ("multi-worker cluster / multi worker cluster",
     "複数の Worker Node を持つクラスター (「マルチワーカークラスター」にしない)"),
    ("export pod / export pods (VirtualMachineExport が起動する Pod)",
     "Export Pod (名詞なので英語にし、頭文字を大文字にする。「エクスポート Pod」にしない)"),
    ("A, B, and C (3 つ以上の項目を and でつないだ列挙)",
     "読点でつなぐ: 「A、B、C」(「A、B、および C」にしない。2 つをつなぐ and は"
     "「A と B」「A および B」のままでよい)"),
    ("launcher / launcher pod / VM launcher (virt-launcher の略)",
     "launcher (英語のまま。「ランチャー」にしない。launcher pod は「launcher Pod」、"
     "VM launcher は「VM launcher」。virt-launcher Pod も英語のまま)"),
    ("VM spec / VMI spec / VM template spec / pod spec / HyperConverged spec "
     "(それぞれのリソースの spec)",
     "VM spec / VMI spec / VM template spec / Pod spec / HyperConverged spec "
     "(英語のまま、spec は小文字。「VM の仕様」「VMI 仕様」「VM スペック」"
     "「VM テンプレートスペック」「Pod スペック」「HyperConverged スペック」にしない。"
     "VM spec を「VM の設定」とも訳さない。VM configuration の訳の「VM の設定」はそのまま)"),
    ("cross-cluster migration",
     "クロスクラスターマイグレーション (「クラスター間マイグレーション」にしない)"),
    ("cross-cluster mobility",
     "クラスター間での VM の移動 (「クラスター間モビリティ」「クラスター間の移動性」にしない)"),
    ("restore / restores / restored / restoring / restoration "
     "(スナップショットやバックアップから戻す操作)",
     "リストア (「復元」にしない。例: 「スナップショットからのリストア」「リストア元」「リストアポイント」。"
     "リソース種別の VirtualMachineRestore と Web コンソールのボタン名 Restore は英語のまま。"
     "一般的な意味の restore や recover も「復元」にせず、「元に戻す」「再び設ける」「取り出す」など"
     "文脈に合う言葉で訳す)"),
    ("addressing (IP addressing など)",
     "アドレスの割り当て (「アドレス指定」「アドレッシング」にしない)"),
    ("reconcile / reconciles / reconciled / reconciliation (Operator や controller の動作)",
     "整合性をとる (受け身は「整合性がとられる」、名詞は「整合性をとる処理」。"
     "「調整」「リコンサイル」「リコンシリエーション」にしない)"),
    ("carry / carries (トラフィック、VLAN、ルートなどを運ぶ意味)",
     "伝送する (「運ぶ」「送信する」にしない。carry forward (引き継ぐ)、"
     "carry annotations (持つ)、carry a risk (伴う) などの別の意味は文脈どおりに訳す)"),
    ("Expected output (コードブロックのタイトルや「Expected output:」)",
     "出力例 (意訳する。Example output と同じ訳。「期待される出力」「想定される出力」"
     "「予想される出力」にしない。「Expected output after X:」は「X の出力例:」、"
     "「The expected output shows ...」は「出力例には ... が表示されます」)"),
    ("Expected result / Expected:", "期待される結果 (「想定される結果」にしない)"),
    ("Hugepages", "Hugepages"),
    ("production (environment)", "本番環境 (「実稼働環境」にしない)"),
    ("SSH key", "SSH 鍵 (「SSH キー」にしない)"),
    ("live migration", "ライブマイグレーション"),
    ("CPU pinning", "CPU ピニング"),
    ("web console", "Web コンソール"),
    ("golden image", "ゴールデンイメージ"),
    ("boot source", "ブートソース"),
    ("instance type / instancetype (KubeVirt の instancetype も)",
     "インスタンスタイプ (本文の instancetype も英語のまま書かない。"
     "リソース種別の VirtualMachineInstancetype / VirtualMachineClusterInstancetype、"
     "YAML のフィールドとパス (spec.instancetype)、API グループ (instancetype.kubevirt.io)、"
     "名前 (u1.medium、change-vm-instancetype など)、UI の表示 (Edit Instancetype) はそのまま)"),
    ("preference (KubeVirt の VirtualMachinePreference / VirtualMachineClusterPreference)",
     "プリファレンス (「インスタンスタイプ」と対にする。cluster preference は「クラスタープリファレンス」。"
     "本文の preference / Preference も英語のまま書かない。"
     "リソース種別の VirtualMachinePreference / VirtualMachineClusterPreference、"
     "YAML のフィールドとパス (spec.preference、preferredUseEfi など)、"
     "名前 (fedora、windows.xp、custom-preference.yaml など) はそのまま。"
     "ノードアフィニティの preference (preferredDuringSchedulingIgnoredDuringExecution の各項目の条件) "
     "と、一般語の preferred は別のものなので、この訳語を使わず「推奨」と訳す)"),
    ("agentic (AI agent による)", "AI エージェント"),
)
# 長音符の有無 (既存訳の表記に合わせる)
_KATAKANA_STYLE = (
    "長音あり: サーバー、ユーザー、ドライバー、パラメーター、コントローラー、"
    "アダプター、クラスター、セカンダリー / "
    "長音なし: メモリ、コンテナ、ディレクトリ、リポジトリ、レジストリ、"
    "プロキシ、エントリ、プライマリ、インターフェース"
)
_TERM_GLOSSARY_RULES = (
    "- 以下の用語集に従って訳語を統一すること (既存の日本語訳に合わせた表記)\n"
    + "".join(f"  - {en} → {ja}\n" for en, ja in _TERM_GLOSSARY)
    + f"  - カタカナ表記: {_KATAKANA_STYLE}\n"
)

# 用語集のうち、機械的に直せる表記 — ``(正規表現, 置換)``。翻訳の後
# (step 10) と ``check-terms.py --fix`` で、日本語の本文に当てる (コード、
# バッククォート、URL、見出しなどは除く。範囲は _lib/terms.py)。上から
# 順に当てるので、長い語を先に置く。用語集を変えたら、ここも合わせる。
_EN = r"(?<![A-Za-z0-9_-])"       # 英単語の前の境界 (\b は日本語でも単語扱い)
_EN_END = r"(?![A-Za-z0-9_-])"
# 「、および」の規則 (_TERM_FIXES) で使う。読点の前が文の区切り (ひらがなで
# 終わる。ただし「〜こと」は名詞) でないこと
_NOT_CLAUSE_END = r"(?:(?<![ぁ-ゖ])|(?<=こと))"
# 読点の前が文頭の句 (「インストール後、」「この場合、」) でないこと
_NOT_LEADING_PHRASE = "".join(
    f"(?<!{w})" for w in ("後", "前", "場合", "際", "時", "中", "以降", "以前", "現在",
                          "通常", "実際", "今回", "一方", "結果", "本来", "原則", "同様")
)
_TERM_FIXES: tuple[tuple[str, str], ...] = (
    # Hosted Control Plane と Hosted Cluster は Control Plane より先に直す。
    # リソース種別の HostedControlPlane / HostedCluster と、ハイフンでつないだ
    # 名前は直さない
    (r"(?:ホストされた|ホステッド) ?(?:コントロールプレーン|[Cc]ontrol [Pp]lanes?(?![A-Za-z0-9_-]))",
     "Hosted Control Plane"),
    (rf"{_EN}[Hh]osted [Cc]ontrol [Pp]lanes?{_EN_END}", "Hosted Control Plane"),
    (r"(?:ホストされた|ホステッド) ?クラスター?", "Hosted Cluster"),
    (rf"{_EN}[Hh]osted [Cc]lusters?{_EN_END}", "Hosted Cluster"),
    (r"(?<!ホストされた)(?<!ホステッド)コントロールプレーンノード", "Control Plane Node"),
    (r"(?<!ホストされた)(?<!ホステッド)コントロールプレーン", "Control Plane"),
    (r"ワーカーノード", "Worker Node"),
    (rf"(?<![Hh]osted ){_EN}[Cc]ontrol [Pp]lane [Nn]odes?{_EN_END}",
     "Control Plane Node"),
    (rf"(?<![Hh]osted ){_EN}[Cc]ontrol [Pp]lanes?{_EN_END}(?! [Nn]ode)",
     "Control Plane"),
    (rf"{_EN}[Ww]orker [Nn]odes?{_EN_END}", "Worker Node"),
    (r"仮想化 ?(?:Operator|オペレーター)", "Virtualization Operator"),
    (rf"(?<!OpenShift ){_EN}[Vv]irtualization [Oo]perators?{_EN_END}",
     "Virtualization Operator"),
    (r"ネストされた仮想化", "Nested Virtualization"),
    (rf"{_EN}[Nn]ested [Vv]irtualization{_EN_END}", "Nested Virtualization"),
    # フィールド名の nodeSelector / nodeSelectorTerms、nodeAffinity、
    # podAntiAffinity、podAffinity / podAffinityTerm は直さない (先頭が小文字で
    # スペースのないもの、後ろに続くもの)。ファイル名などのハイフンでつないだ
    # 形も直さない
    (rf"{_EN}(?:NodeSelectors?|[Nn]ode [Ss]electors?){_EN_END}", "Node Selector"),
    (r"ノード ?セレクター?", "Node Selector"),
    (rf"{_EN}(?:NodeAffinity|[Nn]ode [Aa]ffinity){_EN_END}", "Node Affinity"),
    (r"(?:ノード|Node) ?アフィニティー?", "Node Affinity"),
    (rf"{_EN}(?:Pod ?|pod )[Aa]nti[ -]?[Aa]ffinity{_EN_END}", "Pod Anti-Affinity"),
    (r"(?:Pod|ポッド) ?アンチ ?アフィニティー?", "Pod Anti-Affinity"),
    (rf"{_EN}(?:PodAffinity|[Pp]od [Aa]ffinity){_EN_END}", "Pod Affinity"),
    (r"(?:Pod|ポッド) ?アフィニティー?", "Pod Affinity"),
    # 単独の anti-affinity と affinity。Node Affinity、Pod Anti-Affinity、
    # Pod Affinity は上の規則で直す。affinity mask (IRQ affinity mask など)
    # はカーネルの語
    (rf"(?<![Pp]od ){_EN}[Aa]nti[ -]?[Aa]ffinity{_EN_END}", "Anti-Affinity"),
    (r"(?<!Pod)(?<!Pod )(?<!ポッド)(?<!ポッド )アンチ ?アフィニティー?", "Anti-Affinity"),
    (r"(?<![Nn]ode )(?<![Pp]od )(?<![.A-Za-z0-9_-])affinity(?![A-Za-z0-9_-])(?! mask)",
     "Affinity"),
    (r"(?<!アンチ)(?<!ノード)(?<!ノード )(?<!Pod)(?<!Pod )(?<!ポッド)(?<!ポッド )"
     r"アフィニティー?(?! ?マスク)", "Affinity"),
    # Toleration。spec.tolerations のようなフィールドのパスは直さない。
    # 「容認」は一般語でもあるので、_TERM_CHECKS で報告だけする
    (rf"(?<!\.){_EN}[Tt]olerations?(?!\.\w){_EN_END}", "Toleration"),
    (r"トレ[レラ]ーション", "Toleration"),
    # Taint。Toleration と同じく Title Case の単数形にする。spec.taints の
    # ようなフィールドのパスと、コマンドの oc adm taint / kubectl taint は直さない
    (rf"(?<!\.)(?<!adm )(?<!kubectl ){_EN}[Tt]aints?(?!\.\w){_EN_END}", "Taint"),
    (r"テイント", "Taint"),
    (r"レイヤー ?([1-7])(?![0-9])", r"Layer \1"),
    # namespace selector は namespace と同じく小文字にする (Node Selector など
    # とは違う)。フィールド名の namespaceSelector は直さない
    (rf"{_EN}(?:NamespaceSelectors?|[Nn]amespace [Ss]electors?){_EN_END}", "namespace selector"),
    (rf"(?:{_EN}[Nn]amespace|名前空間|ネームスペース) ?セレクター?", "namespace selector"),
    (r"名前空間", "namespace"),
    # ロール名の Namespace Admin (Cluster Admin と並ぶ) は直さない
    (rf"{_EN}Namespace(s?){_EN_END}(?! [Aa]dmin)", r"namespace\1"),
    # label selector と pod selector。フィールド名の labelSelector と
    # podSelector は直さない
    (rf"{_EN}(?:LabelSelectors?|[Ll]abel [Ss]electors?){_EN_END}", "Label Selector"),
    (r"ラベル ?(?:セレクター?|Selector(?![A-Za-z0-9_-]))", "Label Selector"),
    (rf"{_EN}(?:PodSelectors?|[Pp]od [Ss]electors?){_EN_END}", "Pod Selector"),
    (r"(?:Pod|ポッド) ?セレクター?", "Pod Selector"),
    # device selector。単独の selector の規則より前に置く。フィールド名の
    # deviceSelector と pciDeviceSelector は直さない
    (rf"{_EN}(?:DeviceSelectors?|[Dd]evice [Ss]electors?){_EN_END}", "Device Selector"),
    (r"デバイス ?(?:セレクター?|Selector(?![A-Za-z0-9_-]))", "Device Selector"),
    # 単独の selector。Node Selector、namespace selector、Label Selector、
    # Pod Selector、Device Selector は上の規則で直す (namespace selector の
    # 小文字の selector は大文字にしない)。フィールド名 (deviceSelector など) と
    # --selector などのオプションは直さない
    (rf"(?<![Ll]abel )(?<![Pp]od )(?<![Nn]amespace )(?<![Dd]evice )"
     rf"{_EN}(?:selectors?|Selectors){_EN_END}", "Selector"),
    (r"(?<!ノード)(?<!ノード )(?<!ラベル)(?<!ラベル )(?<![Ll]abel)(?<![Ll]abel )"
     r"(?<!デバイス)(?<!デバイス )"
     r"(?<!Pod)(?<!Pod )(?<!ポッド)(?<!ポッド )(?<!namespace)(?<!namespace )"
     r"セレクター?", "Selector"),
    # Guest Agent。qemu-guest-agent などのハイフンでつないだ名前は直さない
    (rf"{_EN}[Gg]uest [Aa]gents?{_EN_END}", "Guest Agent"),
    (r"ゲスト ?エージェント", "Guest Agent"),
    # Default Storage Class と Default StorageClass。原文のスペースの有無は
    # 日本語の Storage Class / StorageClass に引き継がれているので、それに合わせる。
    # カタカナの「デフォルトのストレージクラス」はどちらか分からないので、
    # _TERM_CHECKS の「ストレージクラス」で報告する
    (rf"(?:デフォルト ?の? ?|{_EN}[Dd]efault )[Ss]torage [Cc]lass(?:es)?{_EN_END}",
     "Default Storage Class"),
    (rf"(?:デフォルト ?の? ?|{_EN}[Dd]efault )StorageClass(?:es)?{_EN_END}", "Default StorageClass"),
    # Default Storage。クラスやプロファイルが続くものは直さない (上の
    # Default Storage Class と下の Default Storage Profile のルールで直し、カタカナの
    # 「デフォルトストレージクラス」は _TERM_CHECKS の「ストレージクラス」で報告する)
    (r"デフォルト[・ ]?の? ?ストレージ(?![・ ]?(?:クラス|プロファイル|[Cc]lass|[Pp]rofile))",
     "Default Storage"),
    (rf"{_EN}[Dd]efault [Ss]torage(?! ?(?:[Cc]lass|[Pp]rofile)){_EN_END}", "Default Storage"),
    # Service Account。リソース種別の ServiceAccount は英語のまま残るので、
    # 「サービスアカウント」は原文の service account から来る
    (r"サービス[・ ]?アカウント", "Service Account"),
    (rf"{_EN}[Ss]ervice [Aa]ccounts?{_EN_END}", "Service Account"),
    (rf"{_EN}ServiceAccounts{_EN_END}", "ServiceAccount"),
    # Storage Profile と StorageProfile。原文のスペースの有無に合わせる。
    # リソース種別の StorageProfile は英語のまま残るので、カタカナの
    # 「ストレージプロファイル」は原文の storage profile から来る。
    # アラート名の CDIStorageProfilesIncomplete とファイル名 (storageprofile-*.yaml)
    # は直さない
    (rf"(?:デフォルト ?の? ?|{_EN}[Dd]efault )"
     rf"(?:ストレージ[・ ]?プロファイル|[Ss]torage [Pp]rofiles?{_EN_END})", "Default Storage Profile"),
    (rf"(?:デフォルト ?の? ?|{_EN}[Dd]efault )StorageProfiles?{_EN_END}", "Default StorageProfile"),
    (r"ストレージ[・ ]?プロファイル", "Storage Profile"),
    (rf"{_EN}[Ss]torage [Pp]rofiles?{_EN_END}", "Storage Profile"),
    (rf"{_EN}StorageProfiles{_EN_END}", "StorageProfile"),
    # PVC の Access Mode と Volume Mode。フィールド名の accessModes /
    # volumeMode は直さない。スイッチポートの access mode (トランクモードの
    # 対) も同じ文字列なので、ネットワークのページで直ったら手で戻す
    (r"アクセス ?モード", "Access Mode"),
    (rf"{_EN}[Aa]ccess [Mm]odes?{_EN_END}", "Access Mode"),
    (r"ボリューム ?モード", "Volume Mode"),
    (rf"{_EN}[Vv]olume [Mm]odes?{_EN_END}", "Volume Mode"),
    # LVM の Volume Group、Thin Provisioning Pool、Thin Pool。略称の VG、thin-pool
    # (lvcreate の --type や thin-pool-1 のような名前)、VolumeGroupSnapshot は直さない
    (rf"{_EN}[Vv]olume [Gg]roups?{_EN_END}", "Volume Group"),
    (r"ボリューム ?グループ", "Volume Group"),
    (rf"{_EN}[Tt]hin[ -][Pp]rovisioning [Pp]ools?{_EN_END}", "Thin Provisioning Pool"),
    (r"シン ?プロビジョニング ?プール", "Thin Provisioning Pool"),
    (rf"{_EN}[Tt]hin [Pp]ools?{_EN_END}", "Thin Pool"),
    (r"シン ?プール", "Thin Pool"),
    # Linux bridge と OVS bridge。原文の本文の表記 (bridge は小文字) にそろえる。
    # CNI やインターフェースの種類、ファイル名の linux-bridge / ovs-bridge は直さない
    (rf"{_EN}[Ll]inux [Bb]ridges?{_EN_END}", "Linux bridge"),
    (r"Linux ?ブリッジ", "Linux bridge"),
    (r"OVS ?ブリッジ ?マッピング", "OVS bridge mapping"),
    (rf"{_EN}(?:OVS|[Oo]vs) [Bb]ridges?{_EN_END}", "OVS bridge"),
    (r"OVS ?ブリッジ", "OVS bridge"),
    # Primary UDN。ラベル名の primary-user-defined-network、role: Primary、
    # プライマリネットワークのように UDN が続かない語は直さない
    (r"プライマリー? ?UDN", "Primary UDN"),
    (rf"{_EN}[Pp]rimary UDNs?{_EN_END}", "Primary UDN"),
    # Network Policy。リソース種別の NetworkPolicy / AdminNetworkPolicy、
    # ファイル名の network-policies、別の語の multi-network policy は直さない
    (r"(?<!マルチ)(?<!マルチ )ネットワーク ?ポリシー", "Network Policy"),
    (rf"{_EN}[Nn]etwork [Pp]olic(?:y|ies){_EN_END}", "Network Policy"),
    # Role Binding (RBAC)。スペースのないリソース種別の RoleBinding /
    # ClusterRoleBinding とコマンドの rolebinding は直さない。
    # Cluster Role Binding を先に直す (「クラスターRole Binding」にしないため)
    (r"クラスター ?ロール ?バインディング", "Cluster Role Binding"),
    (rf"{_EN}[Cc]luster [Rr]ole [Bb]indings?{_EN_END}", "Cluster Role Binding"),
    (r"ロール ?バインディング", "Role Binding"),
    (rf"{_EN}[Rr]ole [Bb]indings?{_EN_END}", "Role Binding"),
    # Persistent Volume Claim。リソース種別の PersistentVolumeClaim は英語のまま
    # 残るので、日本語の訳は原文の persistent volume claim から来る。
    # PersistentVolumeClaim、PVC、フィールド名の persistentVolumeClaim は直さない
    (rf"{_EN}[Pp]ersistent [Vv]olume [Cc]laims?{_EN_END}", "Persistent Volume Claim"),
    (r"永続 ?ボリューム ?(?:の ?)?(?:要求|クレーム)|パーシステント ?ボリューム ?クレーム",
     "Persistent Volume Claim"),
    # StorageClass のボリュームのバインディング。ネットワークのブリッジバインディング、
    # volumeBindingMode などのフィールド名は直さない (RBAC のロールバインディングは
    # 上の Role Binding で直す)
    (r"(?:ボリューム|Volume) ?バインディング ?モード", "Volume Binding Mode"),
    (rf"{_EN}[Vv]olume [Bb]inding [Mm]odes?{_EN_END}", "Volume Binding Mode"),
    (r"バインディング ?モード", "Binding Mode"),
    (rf"{_EN}[Bb]inding [Mm]odes?{_EN_END}", "Binding Mode"),
    (r"ボリューム ?の? ?バインディング", "Volume Binding"),
    (rf"{_EN}[Vv]olume [Bb]inding(?! [Mm]ode){_EN_END}", "Volume Binding"),
    (r"PVC ?の? ?バインディング", "PVC Binding"),
    (rf"{_EN}PVC [Bb]inding{_EN_END}", "PVC Binding"),
    (r"回収ポリシー|リクレー?ムポリシー|リクレイムポリシー", "Reclaim Policy"),
    (rf"{_EN}[Rr]eclaim [Pp]olic(?:y|ies){_EN_END}", "Reclaim Policy"),
    (r"エビクション戦略|退避戦略", "Eviction Strategy"),
    (rf"{_EN}[Ee]viction [Ss]trateg(?:y|ies){_EN_END}", "Eviction Strategy"),
    # エビクション → Eviction の規則より前に置く
    (r"(?:退避|エビクション|Eviction) ?ポリシー", "Eviction Policy"),
    (rf"{_EN}[Ee]viction [Pp]olic(?:y|ies){_EN_END}", "Eviction Policy"),
    (r"エビクト", "Evict"),
    (r"エビクション", "Eviction"),
    (r"プローブ", "Probe"),
    (r"オペレーター", "Operator"),
    (r"ランチャー", "launcher"),
    # 3 つ以上の列挙の and は読点でつなぐ (A、B、および C → A、B、C)。前に読点で
    # 区切られた項目が 2 つ以上あるときだけ直す。読点の前がひらがなで終わる
    # もの (「〜では、」「〜し、」などの文の区切り) は、最初の読点でも
    # 「、および」の前でも除く。「〜こと」は名詞として扱う。文頭の句
    # (「インストール後、」「この場合、」「通常、」) は項目とみなさない。括弧の
    # 中の読点は項目の区切りとみなさない
    (rf"{_NOT_CLAUSE_END}{_NOT_LEADING_PHRASE}"
     rf"(、(?:[^、。()]|\([^()]*\)){{1,80}}?){_NOT_CLAUSE_END}、 ?および ?",
     r"\1、"),
    # VM spec、VMI spec、VM template spec、Pod spec、HyperConverged spec。
    # 英語の見出しは「VM Spec」と書くので、英語の表記は pod spec のほかは
    # 直さない。リソースの specification などほかの「仕様」は決めていない
    (rf"{_EN}VM ?テンプレート ?の? ?(?:仕様(?!書)|スペック)", "VM template spec"),
    (rf"{_EN}(VMI?) ?の? ?(?:仕様(?!書)|スペック)", r"\1 spec"),
    (rf"(?:{_EN}Pod|ポッド) ?の? ?(?:仕様(?!書)|スペック)", "Pod spec"),
    (rf"{_EN}pod spec{_EN_END}", "Pod spec"),
    (rf"{_EN}HyperConverged ?の? ?(?:仕様(?!書)|スペック)", "HyperConverged spec"),
    # virt-export-pod などのハイフンでつないだ名前は直さない
    (r"エクスポート ?(?:Pods?|ポッド)(?![A-Za-z0-9_-])", "Export Pod"),
    (rf"{_EN}[Ee]xport [Pp]ods?{_EN_END}", "Export Pod"),
    (r"シングル ?ワーカー ?クラスター?", "単一の Worker Node を持つクラスター"),
    (r"マルチ ?ワーカー ?クラスター?", "複数の Worker Node を持つクラスター"),
    (r"実稼働環境", "本番環境"),
    (r"SSH ?キー", "SSH 鍵"),
    # instance type と instancetype は「インスタンスタイプ」。日本語との間の
    # スペースも取る。リソース種別 (VirtualMachineClusterInstancetype)、
    # フィールドのパス (spec.instancetype)、API グループ (instancetype.kubevirt.io)、
    # ハイフンでつないだ名前 (change-vm-instancetype)、コンソールのメニューの
    # InstanceTypes、ダイアログ名の Edit Instancetype は直さない
    (rf"(?:(?<=[^\x00-\x7F]) )?(?<!\.)(?<![Ee]dit ){_EN}"
     rf"(?:[Ii]nstancetypes?|[Ii]nstance [Tt]ypes?)(?!\.\w){_EN_END}"
     r"(?: (?=[^\x00-\x7F]))?", "インスタンスタイプ"),
    (r"インスタンス[・ ]タイプ", "インスタンスタイプ"),
    # KubeVirt の preference は「プリファレンス」(cluster preference は「クラスター
    # プリファレンス」)。日本語との間のスペースも取る。リソース種別
    # (VirtualMachineClusterPreference)、フィールドのパス (spec.preference)、
    # VirtualMachine[Cluster]Preferences、preferenceName などの続く語、
    # ハイフンでつないだ名前 (custom-preference.yaml) は直さない。
    # ノードアフィニティの preference は訳で「推奨」とする (用語集)
    (rf"(?:(?<=[^\x00-\x7F]) )?{_EN}[Cc]luster [Pp]references?(?!\.\w){_EN_END}"
     r"(?: (?=[^\x00-\x7F]))?", "クラスタープリファレンス"),
    (rf"(?:(?<=[^\x00-\x7F]) )?(?<![.\]]){_EN}[Pp]references?(?!\.\w){_EN_END}"
     r"(?: (?=[^\x00-\x7F]))?", "プリファレンス"),
    (r"クラスター ?プリファレンス", "クラスタープリファレンス"),
    # cross-cluster mobility は「クラスター間での VM の移動」と訳す
    (r"クラスター?間 ?の? ?(?:モビリティー?|移動性)|クロス ?クラスター? ?モビリティー?",
     "クラスター間での VM の移動"),
    # 英語のまま残ったもの。日本語との間のスペースも取る
    (rf"(?:(?<=[^\x00-\x7F]) )?{_EN}[Cc]ross[- ][Cc]luster [Mm]obility{_EN_END}"
     r"(?: (?=[^\x00-\x7F]))?", "クラスター間での VM の移動"),
    # cross-cluster migration は「クロスクラスターマイグレーション」と訳す
    (r"クラスター?間 ?(?:での|の)? ?マイグレーション|クロス ?クラスター? ?マイグレーション",
     "クロスクラスターマイグレーション"),
    (rf"(?:(?<=[^\x00-\x7F]) )?{_EN}[Cc]ross[- ][Cc]luster [Mm]igrations?{_EN_END}"
     r"(?: (?=[^\x00-\x7F]))?", "クロスクラスターマイグレーション"),
    # restore は「リストア」。用語集で一般的な意味の restore や recover も「復元」と
    # 訳さないことにしているので、「復元」は常に「リストア」にしてよい
    (r"復元", "リストア"),
    # Expected output は「出力例」と意訳する。「X に期待される出力」は「X の出力例」
    (r"に(?:想定|予想|予期|期待)される出力(?:例)?", "の出力例"),
    (r"(?:想定|予想|予期|期待)される出力(?:例)?|想定出力(?:例)?", "出力例"),
    # 長音符の有無 (_KATAKANA_STYLE)。後ろにカタカナが続くもの
    # (「クラスタリング」など) は別の語なので直さない
    (r"(サーバ|ユーザ|ドライバ|パラメータ|コントローラ|アダプタ|クラスタ|セカンダリ)"
     r"(?![ァ-ヿ])", r"\1ー"),
    (r"(メモリ|コンテナ|ディレクトリ|リポジトリ|レジストリ|プロキシ|エントリ|プライマリ)ー",
     r"\1"),
    (r"インタフェース|インターフェイス", "インターフェース"),
)
# 用語集のうち、文脈や原文によって直し方が変わるため報告だけする表記 —
# ``(正規表現, 正しい表記)``
_TERM_CHECKS: tuple[tuple[str, str], ...] = (
    (r"ボンド", "bond"),
    (r"マルチ ?ネットワーク ?ポリシー", "multi-network policy (原文の表記どおり)"),
    (rf"仮想化 ?APIs?{_EN_END}", "virtualization API (原文の表記どおり)"),
    (r"アドレス指定|アドレッシング", "アドレスの割り当て"),
    (r"リコンサイル|リコンシル|リコンシリエーション", "整合性をとる"),
    (r"(?:トラフィック|VLAN|ルート|パケット) ?を運", "伝送する"),
    (r"ストレージクラス", "原文に合わせて StorageClass または Storage Class"),
    (r"(?:想定|予想|予期)される結果", "期待される結果 (Expected result の場合)"),
    (r"容認", "Toleration (toleration の訳の場合)"),
)


def _report_term_issues(paths: list[str]) -> int:
    """自動修正の後に残った、用語集に反する表記を ``TERMCHECK`` で表示する。

    残るのは、見出しの中のもの (直すと自動 ID が変わるため) と
    ``_TERM_CHECKS`` に当たるもの。件数を返す。
    """
    total = 0
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        for issue in find_issues(text, _TERM_FIXES, _TERM_CHECKS, _COMMENT_LANGS):
            total += 1
            print(
                f"TERMCHECK   {path}:{issue.line} "
                f"「{issue.found}」→ {issue.expected} ({issue.kind})"
            )
    if total:
        print(
            f"TERMCHECK   {total} term issue(s) left; fix them by hand "
            "(python3 tools/translation/check-terms.py lists them again)"
        )
    return total

# ---------------------------------------------------------------------------
# 中断点と時計 (テストが差し替える。SYNC-TEST-SPEC 3.2)
# ---------------------------------------------------------------------------


def _now() -> str:
    """確定に使う時刻 (テストで差し替えて固定する)。"""
    return _utc_now_iso()


def _checkpoint(name: str, path: str) -> None:
    """名前の付いた中断点 (通常は何もしない。テストが差し替えて中断を注入する)。

    名前: ``after_writing_record``、``after_ja_write``、``after_manifest_write``、
    ``after_snapshot_write``、``before_finalized_record``、``after_snapshot_delete``。
    """


def _sigint_handler(signum, frame):
    print("\n\nInterrupted. To resume later:\n"
          "  python3 tools/translation/sync-translate.py --resume\n",
          file=sys.stderr, flush=True)
    sys.exit(130)


def _error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr, flush=True)
    sys.exit(1)


# ---------------------------------------------------------------------------
# Gemini REST API — setup, rate control, and call
# ---------------------------------------------------------------------------

_AI_TIMEOUT = 120  # seconds
_DEFAULT_MODEL = "gemini-4-hydrogen"
# 思考 (thinking) の量。翻訳では深い推論が不要で、思考トークンは出力料金で
# 課金されるため low を既定にする (2026-12 の比較で品質は同等、思考トークンは
# 既定設定の約 1/6、応答も速い)。None なら thinkingConfig を送らない。
_DEFAULT_THINKING_LEVEL = "low"
_thinking_level: str | None = _DEFAULT_THINKING_LEVEL
_GEMINI_BASE_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models"
)
_ATTEMPTS = 3


def _validate_gemini(model: str | None) -> tuple[str, str]:
    """Validate Gemini setup and return ``(api_key, model)``."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print(
            "Error: GEMINI_API_KEY environment variable not set",
            file=sys.stderr,
        )
        sys.exit(1)
    return (api_key, model or _DEFAULT_MODEL)


class _RateState:
    """Thread-safe rate limit state from Gemini response headers (9.21.1、9.21.3)。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.rpm_limit: int = 0
        self.tpm_limit: int = 0
        self.remaining_rpm: int = 0
        self.remaining_tpm: int = 0
        self.request_count: int = 0
        self.batch_size: int = 5  # default until both limits are known
        self._batch_computed = False

    def update_from_headers(self, headers: dict[str, str]) -> None:
        """レート制限のヘッダーを読む。

        読むのは上限と残りの 4 つだけ。数値として読めない値は無視する。応答に
        ない値は前の値のまま残す。RPM と TPM の上限が両方わかった最初の応答で
        バッチサイズを計算する。
        """
        fields = {
            "x-ratelimit-limit-requests": "rpm_limit",
            "x-ratelimit-limit-tokens": "tpm_limit",
            "x-ratelimit-remaining-requests": "remaining_rpm",
            "x-ratelimit-remaining-tokens": "remaining_tpm",
        }
        with self._lock:
            for key, val in headers.items():
                attr = fields.get(key.lower())
                if attr is None:
                    continue
                try:
                    setattr(self, attr, int(str(val).strip()))
                except ValueError:
                    continue
            self.request_count += 1
            if self.rpm_limit and self.tpm_limit and not self._batch_computed:
                self.batch_size = max(1, min(
                    self.rpm_limit // 2,
                    self.tpm_limit // 4000,
                    15,
                ))
                self._batch_computed = True

    def adaptive_wait(self) -> float:
        with self._lock:
            if self.remaining_rpm <= 0 and self.rpm_limit > 0:
                return 60.0
            if self.remaining_tpm <= 0 and self.tpm_limit > 0:
                return 60.0
            if self.rpm_limit and self.remaining_rpm < self.rpm_limit * 0.2:
                return max(0.5, 60.0 / max(self.remaining_rpm, 1))
            return 0.0

    def halve_batch(self) -> None:
        with self._lock:
            self.batch_size = max(1, self.batch_size // 2)

    def status_line(self) -> str:
        with self._lock:
            if not self.rpm_limit:
                return ""
            return (
                f"RPM: {self.remaining_rpm}/{self.rpm_limit}, "
                f"TPM: {self.remaining_tpm}/{self.tpm_limit} "
                f"(batch_size={self.batch_size})"
            )


_rate_state = _RateState()


def _response_text(raw: bytes) -> str | None:
    """応答の本文から訳文を取り出す。正しくなければ None (9.21.1「応答の検証」)。"""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list) or not parts or not isinstance(parts[0], dict):
        return None
    text = parts[0].get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    return text


def _call_ai(
    gemini_info: tuple[str, str], prompt: str
) -> str | None:
    """Gemini REST API を呼ぶ (9.21.1)。訳文か、失敗なら ``None`` を返す。

    1 回の呼び出しは最大 3 回の試行からなる。429、500、503、通信のエラーは
    再試行し、それ以外の HTTP エラーと、正しくない応答は再試行せずに失敗にする。
    3 回目の試行が失敗したら待たずに失敗を返す。
    """
    api_key, model = gemini_info
    url = f"{_GEMINI_BASE_URL}/{model}:generateContent?key={api_key}"
    payload: dict = {"contents": [{"parts": [{"text": prompt}]}]}
    if _thinking_level:
        payload["generationConfig"] = {
            "thinkingConfig": {"thinkingLevel": _thinking_level}
        }
    body = json.dumps(payload).encode("utf-8")

    consecutive_429 = 0

    for attempt in range(_ATTEMPTS):
        last = attempt == _ATTEMPTS - 1
        wait = _rate_state.adaptive_wait()
        if wait > 0:
            time.sleep(wait)

        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=_AI_TIMEOUT) as resp:
                hdrs = {k: v for k, v in resp.getheaders()}
                _rate_state.update_from_headers(hdrs)
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            code = exc.code
            if code == 429:
                consecutive_429 += 1
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    wait_s = float(retry_after) if retry_after else 4 * 2 ** attempt
                except ValueError:
                    wait_s = 4 * 2 ** attempt
                if consecutive_429 >= 3:
                    _rate_state.halve_batch()
                    print(
                        f"    429 x{consecutive_429}, batch halved to "
                        f"{_rate_state.batch_size}",
                        file=sys.stderr, flush=True,
                    )
                print(
                    f"    Rate limited (429) (attempt {attempt + 1}/{_ATTEMPTS})",
                    file=sys.stderr, flush=True,
                )
            elif code in (500, 503):
                wait_s = 4 * 2 ** attempt
                print(
                    f"    Server error ({code}) (attempt {attempt + 1}/{_ATTEMPTS})",
                    file=sys.stderr, flush=True,
                )
            else:
                err_body = exc.read().decode("utf-8", errors="replace")[:200]
                print(
                    f"    API error ({code}): {err_body}",
                    file=sys.stderr, flush=True,
                )
                return None
            if not last:
                time.sleep(wait_s)
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(
                f"    Network error: {exc} (attempt {attempt + 1}/{_ATTEMPTS})",
                file=sys.stderr, flush=True,
            )
            if not last:
                time.sleep(4 * 2 ** attempt)
            continue

        text = _response_text(raw)
        if text is None:
            print("    Invalid response (no translated text)",
                  file=sys.stderr, flush=True)
            return None
        if _rate_state.request_count % 10 == 0:
            status = _rate_state.status_line()
            if status:
                print(f"RATE LIMIT  {status}", flush=True)
        return text

    print(f"    Failed after {_ATTEMPTS} attempts", file=sys.stderr, flush=True)
    return None


# ---------------------------------------------------------------------------
# Batch translation
# ---------------------------------------------------------------------------

_BLOCK_DELIM_RE = re.compile(r"===BLOCK_(\d+)===")


def _build_batch_prompt(
    blocks_text: list[str], base_rules: str
) -> str:
    """Build a batched prompt with ===BLOCK_N=== delimiters."""
    parts = [base_rules]
    parts.append(
        "\n- 各ブロックは ===BLOCK_N=== で区切られています"
        "\n- 翻訳結果も同じ ===BLOCK_N=== 区切りで出力してください"
        "\n- ブロック数を変えないでください\n"
    )
    for i, text in enumerate(blocks_text, 1):
        parts.append(f"\n===BLOCK_{i}===\n{text}")
    return "\n".join(parts)


def _parse_batch_response(
    response: str, expected_count: int
) -> list[str] | None:
    """Parse a batched response into individual blocks.

    Returns a list of translated texts, or None if parsing fails.
    """
    chunks: list[tuple[int, str]] = []
    current_idx = -1
    current_lines: list[str] = []

    for line in response.split("\n"):
        m = _BLOCK_DELIM_RE.match(line.strip())
        if m:
            if current_idx >= 0:
                chunks.append((current_idx, "\n".join(current_lines).strip()))
            current_idx = int(m.group(1))
            current_lines = []
        else:
            current_lines.append(line)

    if current_idx >= 0:
        chunks.append((current_idx, "\n".join(current_lines).strip()))

    if len(chunks) != expected_count:
        return None

    chunks.sort(key=lambda x: x[0])
    for i, (idx, _) in enumerate(chunks, 1):
        if idx != i:
            return None

    results = [text for _, text in chunks]
    if any(not t for t in results):
        return None
    return results


def _call_ai_batch(
    gemini_info: tuple[str, str],
    blocks_text: list[str],
    base_rules: str,
) -> list[str | None]:
    """Translate multiple blocks in one API call with fallback.

    Returns a list of translated texts (same length as blocks_text).
    Individual entries may be None on failure.
    """
    if len(blocks_text) == 1:
        prompt = base_rules + "\n\n## 翻訳対象の英語:\n" + blocks_text[0]
        result = _call_ai(gemini_info, prompt)
        return [result]

    prompt = _build_batch_prompt(blocks_text, base_rules)
    response = _call_ai(gemini_info, prompt)

    if response:
        parsed = _parse_batch_response(response, len(blocks_text))
        if parsed:
            return parsed

    results: list[str | None] = []
    for text in blocks_text:
        prompt = base_rules + "\n\n## 翻訳対象の英語:\n" + text
        result = _call_ai(gemini_info, prompt)
        results.append(result)
    return results


def _call_ai_batch_full(
    gemini_info: tuple[str, str],
    full_prompts: list[str],
) -> list[str | None]:
    """Batch translate blocks, each with its own complete prompt.

    Falls back to individual calls if batch parsing fails.
    """
    if len(full_prompts) == 1:
        return [_call_ai(gemini_info, full_prompts[0])]

    combined = (
        "以下の翻訳タスクを ===BLOCK_N=== で区切って示します。"
        "各タスクを独立に処理し、結果を同じ ===BLOCK_N=== 区切りで"
        "出力してください。ブロック数を変えないでください。\n"
    )
    for i, prompt in enumerate(full_prompts, 1):
        combined += f"\n===BLOCK_{i}===\n{prompt}"

    response = _call_ai(gemini_info, combined)
    if response:
        parsed = _parse_batch_response(response, len(full_prompts))
        if parsed:
            return parsed

    results: list[str | None] = []
    for prompt in full_prompts:
        results.append(_call_ai(gemini_info, prompt))
    return results


# ---------------------------------------------------------------------------
# Prompt builders
# ---------------------------------------------------------------------------

def _build_outdated_prompt(
    section_title: str,
    old_en: str,
    new_en: str,
    current_ja: str,
    stale: bool = False,
) -> str:
    """更新のプロンプト。``stale`` なら属性参照と URL を英語と同じ表記で含める指示を加える (9.28)。"""
    stale_rule = (
        "- 新英語にある属性参照 (`{ocp-min-version}` など波括弧で囲んだもの) と "
        "URL は、英語と同じ表記で必ず含めること。数値に置き換えないこと\n"
        if stale else ""
    )
    return (
        "あなたは技術文書の翻訳者です。OpenShift Virtualization に関する"
        "英語ドキュメントの日本語翻訳を更新してください。\n\n"
        "## ルール\n"
        "- AsciiDoc の構文 (マークアップ、xref、コードブロック参照、"
        "リンク等) はそのまま維持すること\n"
        "- 技術用語 (CLI コマンド、YAML キー、API 名、製品名) は"
        "英語のまま残すこと\n"
        + _TERM_GLOSSARY_RULES +
        "- AsciiDoc のアドモニションキーワード (NOTE:, WARNING:, "
        "IMPORTANT:, TIP:, CAUTION:) は英語のまま維持すること。"
        "日本語に翻訳しないこと\n"
        "- インラインアドモニション (NOTE: テキスト) とブロックアドモニション "
        "([NOTE]\\n====) の形式を相互に変換しないこと\n"
        "- `Note:` (小文字 n) は通常テキストであり、AsciiDoc のアドモニション"
        "キーワード `NOTE:` (大文字) に変換しないこと。"
        "同様に `Tip:`, `Important:`, `Warning:`, `Caution:` も"
        "小文字始まりの場合は大文字に変換しないこと\n"
        + stale_rule +
        "- 既存の日本語翻訳のスタイルと文体を維持すること\n"
        "- 翻訳文のみを出力し、説明や注記は付けないこと\n\n"
        f"## セクション: {section_title}\n\n"
        f"## 旧英語 (翻訳元):\n{old_en}\n\n"
        f"## 新英語 (更新後):\n{new_en}\n\n"
        f"## 現在の日本語翻訳:\n{current_ja}\n\n"
        "## 指示:\n"
        "旧英語から新英語への変更点を、現在の日本語翻訳に反映してください。"
        "変更がない部分はそのまま維持してください。"
    )


def _build_new_prompt(
    section_title: str,
    new_en: str,
    prev_ja: str,
    next_ja: str,
) -> str:
    return (
        "あなたは技術文書の翻訳者です。OpenShift Virtualization に関する"
        "英語ドキュメントを日本語に翻訳してください。\n\n"
        "## ルール\n"
        "- AsciiDoc の構文 (マークアップ、xref、コードブロック参照、"
        "リンク等) はそのまま維持すること\n"
        "- 技術用語 (CLI コマンド、YAML キー、API 名、製品名) は"
        "英語のまま残すこと\n"
        + _TERM_GLOSSARY_RULES +
        "- AsciiDoc のアドモニションキーワード (NOTE:, WARNING:, "
        "IMPORTANT:, TIP:, CAUTION:) は英語のまま維持すること。"
        "日本語に翻訳しないこと\n"
        "- インラインアドモニション (NOTE: テキスト) とブロックアドモニション "
        "([NOTE]\\n====) の形式を相互に変換しないこと\n"
        "- `Note:` (小文字 n) は通常テキストであり、AsciiDoc のアドモニション"
        "キーワード `NOTE:` (大文字) に変換しないこと。"
        "同様に `Tip:`, `Important:`, `Warning:`, `Caution:` も"
        "小文字始まりの場合は大文字に変換しないこと\n"
        "- 以下の前後のブロックの文体に合わせること\n"
        "- 翻訳文のみを出力し、説明や注記は付けないこと\n\n"
        f"## セクション: {section_title}\n\n"
        f"## 前のブロック (文体参考):\n{prev_ja}\n\n"
        f"## 翻訳対象の英語:\n{new_en}\n\n"
        f"## 後のブロック (文体参考):\n{next_ja}"
    )


def _build_new_file_prompt(en_text: str) -> str:
    return (
        "あなたは技術文書の翻訳者です。OpenShift Virtualization に関する"
        "英語ドキュメントを日本語に翻訳してください。\n\n"
        "## ルール\n"
        "- AsciiDoc の構文 (マークアップ、xref、コードブロック参照、"
        "リンク等) はそのまま維持すること\n"
        "- 技術用語 (CLI コマンド、YAML キー、API 名、製品名) は"
        "英語のまま残すこと\n"
        + _TERM_GLOSSARY_RULES +
        "- AsciiDoc のアドモニションキーワード (NOTE:, WARNING:, "
        "IMPORTANT:, TIP:, CAUTION:) は英語のまま維持すること。"
        "日本語に翻訳しないこと\n"
        "- インラインアドモニション (NOTE: テキスト) とブロックアドモニション "
        "([NOTE]\\n====) の形式を相互に変換しないこと\n"
        "- `Note:` (小文字 n) は通常テキストであり、AsciiDoc のアドモニション"
        "キーワード `NOTE:` (大文字) に変換しないこと。"
        "同様に `Tip:`, `Important:`, `Warning:`, `Caution:` も"
        "小文字始まりの場合は大文字に変換しないこと\n"
        "- 翻訳文のみを出力し、説明や注記は付けないこと\n"
        "- 自然な日本語で、技術的に正確な翻訳を行うこと\n\n"
        f"## 翻訳対象の英語:\n{en_text}"
    )


def _build_code_comment_prompt(en_code: str, current_ja: str | None = None) -> str:
    base = (
        "あなたは技術文書の翻訳者です。以下のコードブロック内の"
        "コメント (# で始まる行と、行末の # 以降) のみを日本語に翻訳してください。\n\n"
        "## ルール\n"
        "- コメント (# で始まる行と、行末の # 以降) のみを翻訳すること\n"
        "- コメント以外の部分 (コマンド、YAML、変数、空行、行末のコメントの"
        "前のコード等) は一切変更せず、そのまま出力すること\n"
        "- コメント内の技術用語 (CLI コマンド、YAML キー、API 名、製品名) は"
        "英語のまま残すこと\n"
        + _TERM_GLOSSARY_RULES +
        "- 出力はコードブロック全体 (コメント行を翻訳済み) とし、"
        "説明や注記は付けないこと\n\n"
        f"## コードブロック:\n{en_code}"
    )
    if current_ja:
        base += f"\n\n## 参考: 現在の日本語版:\n{current_ja}"
    return base


def _strip_list_prefix(lines: list[str]) -> tuple[str, list[str]]:
    """リスト項目の構造プレフィックスを分離して返す。"""
    if not lines:
        return "", lines
    first = lines[0]
    m = re.match(r"^(\*+\s+|\.+\s+)", first)
    if m:
        prefix = m.group(1)
        stripped_first = first[len(prefix):]
        return prefix, [stripped_first] + lines[1:]
    return "", lines


def _restore_list_prefix(prefix: str, lines: list[str]) -> list[str]:
    """翻訳後のテキストにリストプレフィックスを再付与する。"""
    if not prefix or not lines:
        return lines
    return [prefix + lines[0]] + lines[1:]


def _ensure_list_prefix(original_lines: list[str], translated_lines: list[str]) -> list[str]:
    """翻訳結果にリストプレフィックスが残っていることを保証する。"""
    if not original_lines or not translated_lines:
        return translated_lines
    m = re.match(r"^(\*+\s+|\.+\s+)", original_lines[0])
    if not m:
        return translated_lines
    prefix = m.group(1)
    if not re.match(r"^(\*+\s+|\.+\s+)", translated_lines[0]):
        translated_lines[0] = prefix + translated_lines[0]
    return translated_lines


def _strip_admonition_prefix(lines: list[str]) -> tuple[str, list[str]]:
    """アドモニションキーワードプレフィックスを分離して返す。"""
    if not lines:
        return "", lines
    m = _RE_ADMONITION_PREFIX.match(lines[0])
    if m:
        keyword = m.group(1)
        rest = lines[0][m.end():]
        return keyword, [rest] + lines[1:]
    return "", lines


def _restore_admonition_prefix(keyword: str, lines: list[str]) -> list[str]:
    """翻訳後のテキストにアドモニションキーワードを再付与する。"""
    if not keyword or not lines:
        return lines
    return [f"{keyword}: {lines[0]}"] + lines[1:]


def _ensure_admonition_prefix(
    original_lines: list[str], translated_lines: list[str]
) -> list[str]:
    """翻訳結果のアドモニションキーワードが英語のまま残っていることを保証する。"""
    if not original_lines or not translated_lines:
        return translated_lines
    m = _RE_ADMONITION_PREFIX.match(original_lines[0])
    if not m:
        return translated_lines
    keyword = m.group(1)
    if _RE_ADMONITION_PREFIX.match(translated_lines[0]):
        return translated_lines
    for ja_kw in _TRANSLATED_ADMONITION_MAP:
        pat = f"{ja_kw}: "
        if translated_lines[0].startswith(pat):
            rest = translated_lines[0][len(pat):]
            translated_lines[0] = f"{keyword}: {rest}"
            return translated_lines
        pat2 = f"{ja_kw}:"
        if translated_lines[0].startswith(pat2) and (
            len(translated_lines[0]) == len(pat2)
            or translated_lines[0][len(pat2)] == " "
        ):
            rest = translated_lines[0][len(pat2):].lstrip()
            translated_lines[0] = f"{keyword}: {rest}"
            return translated_lines
    translated_lines[0] = f"{keyword}: {translated_lines[0]}"
    return translated_lines


def _ensure_heading_level(
    en_lines: list[str], ja_lines: list[str]
) -> list[str]:
    """翻訳結果の見出しレベルを EN と一致させる。

    訳文が見出しの記号を落とした場合 (段落になる) は、EN の記号を補う。
    """
    if not en_lines or not ja_lines:
        return ja_lines
    en_m = re.match(r"^(={1,5})\s", en_lines[0])
    ja_m = re.match(r"^(={1,5})\s", ja_lines[0])
    if en_m and ja_m and en_m.group(1) != ja_m.group(1):
        ja_lines = [en_m.group(1) + ja_lines[0][len(ja_m.group(1)):]] + ja_lines[1:]
    elif (en_m and not ja_m and len(ja_lines) == 1 and ja_lines[0].strip()
          and not ja_lines[0].startswith(("=", "["))):
        ja_lines = [f"{en_m.group(1)} {ja_lines[0].strip()}"]
    return ja_lines


def _ensure_admonition_case(
    en_lines: list[str], ja_lines: list[str]
) -> list[str]:
    """EN が小文字アドモニション (Note: 等) の場合、JA の大文字変換を復元する。"""
    if not en_lines or not ja_lines:
        return ja_lines
    en_first = en_lines[0]
    ja_first = ja_lines[0]
    for lower_kw, upper_kw in [
        ("Note:", "NOTE:"), ("Tip:", "TIP:"), ("Important:", "IMPORTANT:"),
        ("Warning:", "WARNING:"), ("Caution:", "CAUTION:"),
    ]:
        if en_first.startswith(lower_kw) and ja_first.startswith(upper_kw):
            ja_lines = [lower_kw + ja_first[len(upper_kw):]] + ja_lines[1:]
            break
    return ja_lines


_RE_ATTR_LINE = re.compile(r"^:([^:]+):\s*(.*)")


_TRANSLATABLE_ATTRS = {"navtitle"}


def _ensure_doc_header_attrs(
    en_lines: list[str], ja_lines: list[str]
) -> list[str]:
    """document_header の属性行を EN 側と一致させる。

    EN にある属性のうち翻訳対象 (:navtitle:) は JA の値を保持する。
    その他の属性は EN の値で上書きする。
    EN にあって JA にない属性は追加する。
    """
    if not en_lines or not ja_lines:
        return ja_lines

    en_attrs: dict[str, str] = {}
    for line in en_lines:
        m = _RE_ATTR_LINE.match(line)
        if m:
            en_attrs[m.group(1)] = line

    if not en_attrs:
        return ja_lines

    result: list[str] = []
    seen_attrs: set[str] = set()
    for line in ja_lines:
        m = _RE_ATTR_LINE.match(line)
        if m and m.group(1) in en_attrs:
            if m.group(1) not in seen_attrs:
                if m.group(1) in _TRANSLATABLE_ATTRS:
                    result.append(line)
                else:
                    result.append(en_attrs[m.group(1)])
                seen_attrs.add(m.group(1))
        else:
            result.append(line)

    insert_pos = 1
    for line in result[1:]:
        if _RE_ATTR_LINE.match(line):
            insert_pos += 1
        else:
            break
    for attr_name, attr_line in en_attrs.items():
        if attr_name not in seen_attrs:
            result.insert(insert_pos, attr_line)
            insert_pos += 1

    return result


def _dedup_sections(
    new_contents: list[tuple[str, list[str]]],
    up_blocks: list,
) -> list[tuple[str, list[str]]]:
    """new_contents から、内容を失わない重複セクションだけを除去する。

    除去する位置は :func:`_dedup_section_indices` で決める。
    """
    remove = _dedup_section_indices(new_contents, up_blocks)
    if not remove:
        return new_contents
    return [entry for i, entry in enumerate(new_contents) if i not in remove]


def _dedup_section_indices(
    new_contents: list[tuple[str, list[str]]],
    up_blocks: list,
) -> set[int]:
    """内容を失わない重複セクションとして除去する new_contents の位置を返す。

    JA のセクション見出し総数が EN を超える場合のみ処理する。除去するのは
    同じテキスト・同じレベルの見出しのうち、次のどちらかに当たるものだけ:

    - 本文を持たない見出し (直後が同じか上のレベルの見出し、または末尾)
      — 見出し行のみ除去。直後が下位の見出しなら、子セクションを持つ
      見出しなので本文ありとみなす
    - 先に出現した同じ見出しのセクションと本文まで完全に一致するもの
      — セクション全体を除去

    本文が異なる重複は除去しない。異なる EN 見出しが同じ訳語になった
    正当なセクション (例: Overview と Summary がどちらも「概要」) や、
    EN でも繰り返し出現する見出し (例: 各手法の「=== 仕組み」) の
    可能性があり、除去すると内容が失われるため。この場合は警告のみ出す。
    除去する見出し数は超過数 (JA - EN) を上限とする。
    """
    def _heading_text(lines: list[str]) -> str:
        if not lines:
            return ""
        return re.sub(r"^={1,5}\s+", "", lines[0]).strip()

    def _heading_level(lines: list[str]) -> int:
        if not lines:
            return 0
        m = re.match(r"^(={1,5})\s", lines[0])
        return len(m.group(1)) if m else 0

    en_section_count = sum(
        1 for b in up_blocks if b.block_type == "section_header"
    )
    ja_section_count = sum(
        1 for btype, _ in new_contents if btype == "section_header"
    )
    excess = ja_section_count - en_section_count
    if excess <= 0:
        return set()

    n = len(new_contents)

    def _span_end(i: int, lvl: int) -> int:
        for j in range(i + 1, n):
            jtype, jlines = new_contents[j]
            if jtype == "section_header" and _heading_level(jlines) <= lvl:
                return j
        return n

    def _has_body(i: int) -> bool:
        if i + 1 >= n:
            return False
        nxt_type, nxt_lines = new_contents[i + 1]
        if nxt_type != "section_header":
            return True
        # 下位の見出しが続く = 子セクションを持つ
        return _heading_level(nxt_lines) > _heading_level(new_contents[i][1])

    # key -> 出現位置 (見出しレベル 2 以上)
    occurrences: dict[str, list[int]] = {}
    for i, (btype, lines) in enumerate(new_contents):
        if btype == "section_header":
            lvl = _heading_level(lines)
            if lvl >= 2:
                key = f"{lvl}:{_heading_text(lines)}"
                occurrences.setdefault(key, []).append(i)

    remove: set[int] = set()
    removed_headers = 0
    unresolved: list[str] = []

    for key, idxs in occurrences.items():
        if len(idxs) < 2:
            continue
        lvl = int(key.split(":", 1)[0])
        kept: list[int] = []
        for i in idxs:
            if removed_headers >= excess:
                kept.append(i)
                continue
            if not _has_body(i):
                # 見出しだけの重複: 本文のある出現を残すため、
                # 他に残る出現があるときだけ除去する
                others = [k for k in idxs if k != i and k not in remove]
                if others:
                    remove.add(i)
                    removed_headers += 1
                    continue
            elif kept:
                end_i = _span_end(i, lvl)
                span_i = new_contents[i:end_i]
                headers_in_span = sum(
                    1 for k in range(i, end_i)
                    if k not in remove and new_contents[k][0] == "section_header"
                )
                # 子セクションの見出しも数に入れ、超過数を超える除去はしない
                if removed_headers + headers_in_span <= excess and any(
                    new_contents[k:_span_end(k, lvl)] == span_i
                    for k in kept
                ):
                    for k in range(i, end_i):
                        if k not in remove:
                            remove.add(k)
                            if new_contents[k][0] == "section_header":
                                removed_headers += 1
                    continue
            kept.append(i)
        if len(kept) >= 2:
            unresolved.append(key.split(":", 1)[1])

    if remove:
        print(
            f"    DEDUP   {len(remove)} duplicate blocks removed",
            flush=True,
        )
    if removed_headers < excess and unresolved:
        print(
            "    WARNING duplicate headings with different content kept "
            f"(review needed): {', '.join(unresolved)}",
            flush=True,
        )
    return remove


def _enforce_heading_structure(
    new_contents: list[tuple[str, list[str]]],
    up_blocks: list,
) -> list[tuple[str, list[str]]]:
    """見出しレベルシーケンスを EN と位置ベースで一致させる。"""
    def _hl(lines: list[str]) -> int:
        if not lines:
            return 0
        m = re.match(r"^(={1,5})\s", lines[0])
        return len(m.group(1)) if m else 0

    en_headers = [b for b in up_blocks if b.block_type == "section_header"]
    ja_indices = [i for i, (bt, _) in enumerate(new_contents)
                  if bt == "section_header"]

    if len(en_headers) != len(ja_indices):
        return new_contents

    changed = False
    for en_b, ja_i in zip(en_headers, ja_indices):
        en_level = _hl(list(en_b.lines))
        _, ja_lines = new_contents[ja_i]
        ja_level = _hl(ja_lines)
        if en_level != ja_level and en_level > 0:
            ja_lines[0] = re.sub(r"^=+", "=" * en_level, ja_lines[0])
            new_contents[ja_i] = ("section_header", ja_lines)
            changed = True

    if changed:
        print("  HEADFIX     heading levels enforced to match EN")
    return new_contents


def _apply_heading_glossary(lines: list[str]) -> list[str] | None:
    """見出しテキストが用語集に一致すれば翻訳済み行を返す。一致しなければ None。"""
    if not lines:
        return None
    line = lines[0]
    m = re.match(r"^(={2,5})\s+", line)
    if not m:
        return None
    prefix = m.group(0)
    text = line[len(prefix):].strip()
    anchor = ""
    anchor_m = re.search(r"\s*\[\[([^\]]+)\]\]\s*$", text)
    if anchor_m:
        anchor = " " + anchor_m.group(0).strip()
        text = text[: anchor_m.start()].strip()
    ja_text = _heading_glossary_lookup(text)
    if ja_text is None:
        return None
    return [f"{prefix}{ja_text}{anchor}"]


# ---------------------------------------------------------------------------
# Code blocks — keep code identical to EN, take only titles and comments
# ---------------------------------------------------------------------------

_RE_DELIM_LINE = re.compile(r"^(-{4,}|\.{4,})\s*$")
_RE_MD_FENCE = re.compile(r"^\s*```")
_RE_SOURCE_LANG = re.compile(r"^\[source,\s*([^,\]\s]+)")
_RE_TITLE_LINE = re.compile(r"^\.[^.\s]")
# コメントを訳すコードの言語 (``#`` で始まる行がコメントになる言語)。
# 言語の指定がないブロックや text / console などは出力例であることが多く、
# ``#`` で始まる行もコメントではない (例: cyclictest の出力、root の
# プロンプト、エージェントの出力の見出し) ため訳さない。
_COMMENT_LANGS = frozenset({
    "bash", "sh", "shell", "zsh", "yaml", "yml", "powershell", "ps1",
    "python", "py", "ini", "toml", "conf", "dockerfile", "ruby", "perl",
    "makefile", "terraform", "hcl",
})
# ``#`` で始まってもコメントではない行 (cloud-init のヘッダー、シバン)
_RE_NOT_COMMENT = re.compile(r"^\s*#(cloud-config|cloud-boothook|include|!)")


def _split_code_block(
    lines: list[str],
) -> tuple[list[str], list[str], list[str]] | None:
    """コードブロックを ``(header, body, footer)`` に分ける。

    header は属性行 (``[source,yaml]``)・タイトル行・開始デリミタ、footer は
    終了デリミタ。デリミタ (``----`` / ``....``) がなければ None。
    """
    start = next(
        (i for i, line in enumerate(lines) if _RE_DELIM_LINE.match(line)), None
    )
    if start is None:
        return None
    delim = lines[start].strip()
    end = next(
        (i for i in range(len(lines) - 1, start, -1)
         if lines[i].strip() == delim),
        None,
    )
    if end is None:
        return None
    return list(lines[:start + 1]), list(lines[start + 1:end]), list(lines[end:])


def _code_block_lang(header: list[str]) -> str | None:
    for line in header:
        m = _RE_SOURCE_LANG.match(line.strip())
        if m:
            return m.group(1).lower()
    return None


def _code_title(lines: list[str]) -> str | None:
    """コードブロックのタイトル行 (``.Expected output``) を返す。"""
    parts = _split_code_block(lines)
    header = parts[0] if parts else lines
    return next((line for line in header if _RE_TITLE_LINE.match(line)), None)


def _is_code_comment(line: str) -> bool:
    return bool(_RE_COMMENT_LINE.match(line)) and not _RE_NOT_COMMENT.match(line)


def _has_inline_comment(line: str) -> bool:
    """``code  # comment`` の形の行末コメントがあるか (コールアウトは除く)。"""
    _, tail = _split_inline_comment(line)
    if not tail or _RE_CALLOUT.search(tail):
        return False
    return bool(re.search(r"[^\W\d_]", tail.lstrip().lstrip("#")))


def _comments_translatable(lines: list[str]) -> bool:
    """コメントを訳すべきコードブロックか。

    言語がコメントを持つもの (``_COMMENT_LANGS``) で、コメント行か行末の
    コメントがある場合。行末のコメントだけのブロック (``enp1s0:  # Not eth0``)
    も対象にする。対象にしないと、JA のコメント訳が EN に戻される。
    """
    parts = _split_code_block(lines)
    if parts is None:
        return False
    header, body, _ = parts
    if _code_block_lang(header) not in _COMMENT_LANGS:
        return False
    return any(
        _is_code_comment(line) or _has_inline_comment(line) for line in body
    )


def _has_comments(lines: list[str]) -> bool:
    """コードブロック内にコメント行があるか判定する (言語は問わない)。"""
    parts = _split_code_block(lines)
    body = parts[1] if parts else lines
    return any(_is_code_comment(line) for line in body)


def _norm_code(line: str) -> str:
    return " ".join(line.split())


def _split_inline_comment(line: str) -> tuple[str, str]:
    """``code  # comment`` を ``("code ", " # comment")`` に分ける。

    行末のコメントは、空白かタブの後にあり、引用符の外にある ``#`` から
    始まる (``echo "Ticket #1"`` の ``#`` はコマンドの引数。
    ``_lib.terms._comment_start``)。引用符を閉じないまま終わる行 (YAML の
    ``Don't`` など) は引用符を当てにできないので、最初の ``" #"`` で分ける。
    """
    if not line.strip() or line.lstrip().startswith("#"):
        return line, ""
    c, unclosed = _scan_comment(line)
    if c is not None:
        return line[: c - 1], line[c - 1 :]
    idx = line.find(" #") if unclosed else -1
    if idx <= 0 or not line[:idx].strip():
        return line, ""
    return line[:idx], line[idx:]


def _merge_code_body(
    en_body: list[str], ja_body: list[str], translate_comments: bool
) -> list[str] | None:
    """EN のコード本体に、JA のコメント訳だけを取り込む。

    行の対応は、コメント行を同じものとみなし、コード行は空白を正規化して
    比べる (インデントが崩れた行や、空白が詰まった表も対応づく)。EN の
    コード行のうち、JA の対応行と一致するものが半分未満なら、別のブロック
    と取り違えているとみなして None を返す。
    """
    if not translate_comments:
        return list(en_body)

    def key(line: str) -> str:
        if _is_code_comment(line):
            return "\0#"
        return _norm_code(_split_inline_comment(line)[0])

    en_keys = [key(line) for line in en_body]
    ja_keys = [key(line) for line in ja_body]
    pair: dict[int, int] = {}
    sm = difflib.SequenceMatcher(None, en_keys, ja_keys, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
            for k in range(i2 - i1):
                pair[i1 + k] = j1 + k

    code_idx = [
        i for i, line in enumerate(en_body)
        if line.strip() and not _is_code_comment(line)
    ]
    same = sum(
        1 for i in code_idx if i in pair and en_keys[i] == ja_keys[pair[i]]
    )
    if code_idx and same * 2 < len(code_idx):
        return None

    out: list[str] = []
    for i, en_line in enumerate(en_body):
        j = pair.get(i)
        if j is None:
            out.append(en_line)
            continue
        ja_line = ja_body[j]
        if _is_code_comment(en_line):
            if _is_code_comment(ja_line):
                indent = en_line[: len(en_line) - len(en_line.lstrip())]
                out.append(indent + ja_line.lstrip())
            else:
                out.append(en_line)
            continue
        en_code, en_tail = _split_inline_comment(en_line)
        ja_code, ja_tail = _split_inline_comment(ja_line)
        if (
            en_tail and ja_tail
            and _norm_code(en_code) == _norm_code(ja_code)
            and not _RE_CALLOUT.search(en_tail)
        ):
            out.append(en_code + ja_tail)
        else:
            out.append(en_line)
    return out


def _merge_code_block(
    en_lines: list[str],
    ja_lines: list[str],
    translate_comments: bool,
    keep_title: bool = True,
) -> list[str] | None:
    """EN のコードブロックに、JA のタイトル訳とコメント訳だけを取り込む。

    属性行、デリミタ、コメント以外の行 (コマンド、YAML、出力) は常に EN の
    行を使う。そのため、JA で Markdown のフェンス (```) が混入していても、
    デリミタが置き換わっていても、インデントが崩れていても EN に戻る。

    Args:
        translate_comments: False なら JA のコメント訳を取り込まない
            (出力例など、``#`` で始まる行がコメントではないブロック)。
        keep_title: False なら JA のタイトル訳を取り込まない
            (EN のタイトルが変わり、JA の訳が古い場合)。

    Returns:
        結合した行。JA のコードが EN とほとんど対応しない場合は None。
    """
    en = _split_code_block(en_lines)
    if en is None:
        return None
    en_head, en_body, en_foot = en
    ja_clean = [line for line in ja_lines if not _RE_MD_FENCE.match(line)]
    ja = _split_code_block(ja_clean)
    if ja is None:
        ja_head: list[str] = []
        ja_body = [
            line for line in ja_clean
            if not _RE_DELIM_LINE.match(line) and not _RE_SOURCE_LANG.match(line)
        ]
    else:
        ja_head, ja_body, _ = ja

    head = _with_ja_title(en_head, ja_head, keep_title)
    body = _merge_code_body(en_body, ja_body, translate_comments)
    if body is None:
        return None
    return head + body + en_foot


def _with_ja_title(
    en_head: list[str], ja_head: list[str], keep_title: bool
) -> list[str]:
    """EN のヘッダー行のタイトルを、JA のタイトル訳に置き換える。"""
    head = list(en_head)
    ja_title = next((ln for ln in ja_head if _RE_TITLE_LINE.match(ln)), None)
    if keep_title and ja_title is not None:
        for i, line in enumerate(head):
            if _RE_TITLE_LINE.match(line):
                head[i] = ja_title
                break
    return head


# 出力例や図を書くコードブロックの言語 (言語の指定なしを含む)。本文の一部を
# 日本語に訳したもの (判断ツリーの説明、エージェントの出力の見出しなど) は、
# check-code.py で EN とのずれとして報告しない (_keep_ja_text_code)。
_TEXT_LANGS = frozenset({None, "text", "txt", "plaintext", "markdown", "md"})
_RE_JA_CHAR = re.compile(r"[぀-ヿ㐀-鿿]")


def _split_ja_code(ja_lines: list[str]):
    return _split_code_block(
        [line for line in ja_lines if not _RE_MD_FENCE.match(line)]
    )


def _keep_ja_text_code(
    en_lines: list[str], ja_lines: list[str], keep_title: bool = True
) -> list[str] | None:
    """text 系のコードブロックで、JA が本文を訳していれば、その本文を残す。

    ``_merge_code_block`` は本文に EN の行を使うため、判断ツリーや
    エージェントの出力のように本文の一部を日本語に訳したブロックは、
    組み立て直すと EN に戻ってしまう。次の条件をすべて満たすものは、意図
    して訳したものとみなす (``check-code.py`` はずれとして報告しない)。

    - 言語が ``_TEXT_LANGS`` のもの (コードではなく、出力例や図)
    - JA の本文に日本語がある
    - JA の本文のうち、日本語を含まない行はすべて EN の本文にある (空白の
      違いは無視)。訳していない行が崩れていないことの確認。JA で省いた行
      (訳に含めた説明の行など) があってもよい

    Returns:
        EN の属性行とデリミタに、JA のタイトルと本文を入れた行。条件を
        満たさなければ None。
    """
    en = _split_code_block(en_lines)
    if en is None:
        return None
    en_head, en_body, en_foot = en
    # Markdown のフェンス (```) は、EN の本文にあれば例の一部なので外さない
    if any(_RE_MD_FENCE.match(line) for line in en_body):
        ja = _split_code_block(ja_lines)
    else:
        ja = _split_ja_code(ja_lines)
    if ja is None:
        return None
    ja_head, ja_body, _ = ja
    if _code_block_lang(en_head) not in _TEXT_LANGS:
        return None
    if not any(_RE_JA_CHAR.search(line) for line in ja_body):
        return None
    en_set = {_norm_code(line) for line in en_body}
    if any(
        not _RE_JA_CHAR.search(line) and _norm_code(line) not in en_set
        for line in ja_body
    ):
        return None
    return _with_ja_title(en_head, ja_head, keep_title) + list(ja_body) + list(en_foot)


def _drops_ja_text(en_lines: list[str], ja_lines: list[str]) -> bool:
    """text 系のコードブロックで、JA の本文にある日本語の訳が EN に戻るか。"""
    en = _split_code_block(en_lines)
    ja = _split_ja_code(ja_lines)
    if en is None or ja is None or _code_block_lang(en[0]) not in _TEXT_LANGS:
        return False
    return any(_RE_JA_CHAR.search(line) for line in ja[1])


def _restore_code_segment(
    en_lines: list[str], ja_lines: list[str]
) -> list[str] | None:
    """コードを EN の行に戻し、JA のタイトルとコメントの訳だけを残す。

    コメントを訳す言語で JA のコードが EN とほとんど対応しないときは、
    コメントの訳も捨てる。EN がコードブロックでなければ None。
    """
    merged = None
    if _comments_translatable(en_lines):
        merged = _merge_code_block(en_lines, ja_lines, True)
    if merged is None:
        merged = _merge_code_block(en_lines, ja_lines, False)
    return merged


_RE_BLOCK_ATTR_LINE = re.compile(r"^\[[^\]]*\]\s*$")


def _embedded_code_ranges(lines: list[str]) -> list[tuple[int, int]]:
    """ブロックの中にあるコードブロック (リスト継続 ``+`` の後など) の範囲。

    Returns:
        ``(start, end)`` のリスト。``lines[start:end]`` が、直前の属性行
        (``[source,yaml]``)・タイトル行と、開始・終了デリミタを含む
        コードブロック全体。
    """
    ranges: list[tuple[int, int]] = []
    i = 0
    while i < len(lines):
        if not _RE_DELIM_LINE.match(lines[i]):
            i += 1
            continue
        delim = lines[i].strip()
        end = next(
            (k for k in range(i + 1, len(lines)) if lines[k].strip() == delim),
            None,
        )
        if end is None:
            break
        start = i
        floor = ranges[-1][1] if ranges else 0
        while start > floor and (
            _RE_BLOCK_ATTR_LINE.match(lines[start - 1])
            or _RE_TITLE_LINE.match(lines[start - 1])
        ):
            start -= 1
        ranges.append((start, end + 1))
        i = end + 1
    return ranges


# ---------------------------------------------------------------------------
# setext 形式の見出しを防ぐ (SYNC-SPEC 9.36)
# ---------------------------------------------------------------------------

# Asciidoctor の setext 形式 (2 行) の見出しの下線に使える記号
# (SETEXT_SECTION_LEVELS)
_SETEXT_CHARS = frozenset("=-~^+")
# Asciidoctor の英数字 (CG_ALNUM: 文字、字母数字、10 進数字)
_ALNUM_CATEGORIES = frozenset({"Lu", "Ll", "Lt", "Lm", "Lo", "Nl", "Nd"})
_RE_SECTION_TITLE_LINE = re.compile(r"^=+\s")
_RE_BLOCK_MACRO_LINE = re.compile(r"^[A-Za-z][\w-]*::[^\s\[]*\[.*\]$")
# setext の見出しを防ぐために、JA のコードブロックに補う属性行
SETEXT_GUARD_ATTR = "[source,text]"


def _js_len(text: str) -> int:
    """JavaScript の文字列の長さ (UTF-16 の単位数)。

    サイトをビルドする Asciidoctor.js は、行の長さをこれで比べる。
    """
    return len(text.encode("utf-16-le")) // 2


def _is_setext_title(line1: str, line2: str) -> bool:
    """Asciidoctor が ``line1`` を、下線 ``line2`` の見出しとして読むか。

    Asciidoctor の ``setext_section_title?`` と同じ条件。``line2`` が
    ``_SETEXT_CHARS`` の 1 文字だけでできていて、``line1`` が ``.`` で
    始まらず英数字を含み、2 行の長さの差が 2 未満。コードブロックの開始
    デリミタ ``----`` も下線になるため、「出力例:」のような短い日本語の
    行の直後に ``----`` があると、その行が見出しになる (英語の
    「Example output:」は長いため見出しにならない)。
    """
    line1 = line1.rstrip()
    line2 = line2.rstrip()
    if not line1 or not line2 or line1.startswith("."):
        return False
    if line2[0] not in _SETEXT_CHARS or line2.count(line2[0]) != len(line2):
        return False
    if not any(unicodedata.category(c) in _ALNUM_CATEGORIES for c in line1):
        return False
    return abs(_js_len(line1) - _js_len(line2)) < 2


def _is_text_line(line: str) -> bool:
    """段落の行 (本文、リスト項目、アドモニションの行) か。

    空行、属性行、タイトル行、アンカー、コメント、見出し、属性の定義、
    ブロックマクロ (``image::``)、リスト継続 (``+``)、デリミタは段落の
    行ではない。
    """
    s = line.rstrip()
    if not s.strip():
        return False
    if (_RE_BLOCK_ATTR_LINE.match(s) or _RE_TITLE_LINE.match(s)
            or (s.startswith("[[") and s.endswith("]]"))
            or s.startswith("//") or s == "+"
            or _RE_SECTION_TITLE_LINE.match(s) or _RE_ATTR_LINE.match(s)
            or _RE_BLOCK_MACRO_LINE.match(s) or s.startswith("|===")):
        return False
    # デリミタ (----、....、====、****、____、++++ など)
    return not (len(s) >= 4 and s.count(s[0]) == len(s) and not s[0].isalnum())


def _makes_setext_title(lines: list[str], i: int, delim: str) -> bool:
    """``lines[i]`` の位置に開始デリミタ ``delim`` があると、直前の行が
    setext 形式の見出しになるか。

    Asciidoctor は、ブロックの始まり (空行、見出し、属性行、閉じた
    ブロックの後など) で、次の 2 行が見出しかどうかを調べる。段落の 1 行
    目の直後に開始デリミタがあり、2 行が ``_is_setext_title`` を満たすと、
    その行を見出しとして読む。見出しの後のデリミタがずれて対応するため、
    コードの ``# ...`` の行がレベル 0 の見出しとして読まれてビルドが
    エラーになるか、エラーなしでページに余分な節ができる。段落の 2 行目
    以降の直後にあるデリミタは段落を閉じるだけで、見出しにはならない。

    リスト継続 (``+``) の後と、デリミタ付きブロック (``====``) の中では
    見出しにならないが、区別せずに含める (属性行を補っても害はない)。
    """
    if i < 1 or not _is_text_line(lines[i - 1]):
        return False
    if i >= 2 and _is_text_line(lines[i - 2]):
        return False        # 段落の 2 行目以降
    return _is_setext_title(lines[i - 1], delim)


def _setext_title_delims(lines: list[str]) -> list[int]:
    """直前の行が setext 形式の見出しになる、コードブロックの開始デリミタ。

    Returns:
        ``lines`` での開始デリミタの位置 (0 始まり)。
    """
    return [
        start for start, _end in _embedded_code_ranges(lines)
        # 属性行かタイトル行があるものは見出しにならない
        if _RE_DELIM_LINE.match(lines[start])
        and _makes_setext_title(lines, start, lines[start])
    ]


def _guard_setext_titles(
    text: str, en_text: str | None = None
) -> tuple[str, list[int], list[int]]:
    """setext 形式の見出しになる行の後に、``[source,text]`` を補う。

    ``en_text`` (EN の原文) を渡すと、EN でも同じ位置のコードブロックの
    直前の行が見出しになるものは補わない。``----`` を下線にした本物の
    見出しが 2 つあると、2 つの下線をコードブロックの開始と終了と取り
    違えるため。EN と JA でコードブロックの数が違い、位置を対応づけられ
    ないときは、EN に見出しになる形が 1 つもなければすべて補い (JA の
    ものはどれも偶然できたもの)、あれば補わずに判断できないものとして
    返す。

    CRLF の行 (行末に ``\r`` が残る) も扱う。補う行の改行コードは、
    直後のデリミタの行に合わせる (ほかの行は変えない)。

    Returns:
        ``(補った本文, 補った属性行の行番号, 判断できなかった行の行番号)``。
        行番号は 1 始まり。判断できなかった行は、見出しになるかもしれない
        JA の行 (``text`` での位置)。
    """
    lines = text.split("\n")
    delims = _setext_title_delims(lines)
    unsure: list[int] = []
    if delims and en_text is not None:
        en_lines = en_text.split("\n")
        en_titles = set(_setext_title_delims(en_lines))
        en_ranges = _embedded_code_ranges(en_lines)
        ja_ranges = _embedded_code_ranges(lines)
        if len(en_ranges) == len(ja_ranges):
            same_in_en = {
                js for (js, _), (es, _) in zip(ja_ranges, en_ranges)
                if es in en_titles
            }
            delims = [i for i in delims if i not in same_in_en]
        elif en_titles:
            unsure = list(delims)
            delims = []
    for i in reversed(delims):
        cr = "\r" if lines[i].endswith("\r") else ""
        lines.insert(i, SETEXT_GUARD_ATTR + cr)
    return (
        "\n".join(lines),
        [i + 1 + k for k, i in enumerate(delims)],
        unsure,
    )


def _code_attr_lines(lines: list[str]) -> list[str]:
    """コードブロックの開始デリミタより前にある属性行 (``[source,yaml]`` など)。"""
    start = next(
        (i for i, line in enumerate(lines) if _RE_DELIM_LINE.match(line)),
        len(lines),
    )
    return [line for line in lines[:start] if _RE_BLOCK_ATTR_LINE.match(line)]


def _has_ja_guard(en_lines: list[str], ja_lines: list[str]) -> bool:
    """EN のコードブロックに属性行がなく、JA に ``[source,text]`` があるか。

    ほかの属性行は対象にしない。EN で消えた古い属性行
    (``[source,bash,role=execute]`` など) を残さないため。
    """
    return not _code_attr_lines(en_lines) and any(
        line.strip() == SETEXT_GUARD_ATTR for line in _code_attr_lines(ja_lines)
    )


def _keeps_ja_attrs(
    en_lines: list[str], ja_lines: list[str], prev_line: str | None
) -> list[str]:
    """EN の行で組み立て直したコードブロックに残す、JA の属性行。

    EN のコードブロックに属性行がなく、JA に ``[source,text]`` があり、
    JA の直前の行 (``prev_line``) が段落の行なら、``[source,text]`` を
    残す。ないと、その行が見出しになることがある
    (``_makes_setext_title``)。それ以外は空のリスト。
    """
    if prev_line is None or not _is_text_line(prev_line):
        return []
    return [SETEXT_GUARD_ATTR] if _has_ja_guard(en_lines, ja_lines) else []


def _restore_embedded_code(
    en_lines: list[str], ja_lines: list[str]
) -> list[str] | None:
    """ブロックの中にあるコードブロックのコードを EN に戻す。

    リスト項目の中のコードブロックは、リスト項目ごと AI に渡して訳すため、
    表の空白が詰まる、インデントが崩れる、コードが訳されるといったことが
    起きる。単独のコードブロック (``_merge_code_block``) と同じく、コードは
    EN の行を使い、タイトルとコメントの訳だけを JA から取り込む。

    Returns:
        コードを戻した行。EN にも JA にもコードブロックがなければ
        ``ja_lines`` のコピー。EN と JA でコードブロックの数が異なり、
        対応づけられない場合は None (EN にはなく JA にだけあるもの、つまり
        EN で消えたコードや AI が足したコードも含む)。
    """
    en_ranges = _embedded_code_ranges(en_lines)
    ja_ranges = _embedded_code_ranges(ja_lines)
    if len(en_ranges) != len(ja_ranges):
        return None
    if not en_ranges:
        return list(ja_lines)
    out: list[str] = []
    pos = 0
    for (es, ee), (js, je) in zip(en_ranges, ja_ranges):
        out.extend(ja_lines[pos:js])
        en_seg = list(en_lines[es:ee])
        ja_seg = list(ja_lines[js:je])
        merged = _restore_code_segment(en_seg, ja_seg)
        out.extend(merged if merged is not None else en_seg)
        pos = je
    out.extend(ja_lines[pos:])
    return out


def _set_code_title(lines: list[str], title_text: str) -> list[str]:
    """コードブロックのタイトル行を ``.<title_text>`` に置き換える。"""
    text = title_text.strip().split("\n")[0].strip().lstrip(".").strip()
    if not text:
        return lines
    out = list(lines)
    for i, line in enumerate(out):
        if _RE_DELIM_LINE.match(line):
            break
        if _RE_TITLE_LINE.match(line):
            out[i] = "." + text
            break
    return out


_TITLE_MARK = "\0title"


def _title_needs_translation(title_line: str) -> bool:
    """コードブロックのタイトルを訳すべきか。

    ファイル名だけのタイトル (``.vm.yaml``) のように空白を含まないものは
    訳さない (訳しても変わらず、処理のたびに AI を呼ぶことになるため)。
    """
    text = title_line.lstrip(".").strip()
    return " " in text and bool(re.search(r"[A-Za-z]", text))


# ---------------------------------------------------------------------------
# Block layout — blank lines between blocks follow the EN source
# ---------------------------------------------------------------------------


def _block_gaps(blocks: list[Block]) -> list[int]:
    """各ブロックの直前にある空行の数を返す (先頭のブロックは 0)。"""
    gaps: list[int] = []
    prev_end: int | None = None
    for b in blocks:
        gaps.append(0 if prev_end is None else max(0, b.start_line - prev_end - 1))
        prev_end = b.end_line
    return gaps


def _strip_inner_blank_lines(
    en_lines: list[str], ja_lines: list[str]
) -> list[str]:
    """EN のブロックに空行がないのに訳に空行がある場合、空行を除く。

    訳に空行が入ると、1 つのブロックが 2 つに分かれ (例: ``+`` の直後の
    空行でリストの継続が切れる)、表示も EN との対応も崩れる。
    """
    if any(not line.strip() for line in en_lines):
        return ja_lines
    stripped = [line for line in ja_lines if line.strip()]
    return stripped or ja_lines


def _ensure_dash_list(en_lines: list[str], ja_lines: list[str]) -> list[str]:
    """``- `` で始まる行だけの段落 (箇条書き) の訳で、記号を補う。

    ``- `` の箇条書きはブロック解析では段落として扱われるため、リスト記号の
    補正 (:func:`_ensure_list_prefix`) が効かない。行数が同じときだけ補う。
    """
    if not en_lines or not all(line.startswith("- ") for line in en_lines):
        return ja_lines
    if len(ja_lines) != len(en_lines):
        return ja_lines
    return [
        line if line.startswith("- ") else "- " + line.lstrip("-・* ").lstrip()
        for line in ja_lines
    ]


def _ja_reference_fits(en_lines: list[str], ja_lines: list[str]) -> bool:
    """JA の訳が、その EN ブロックの訳として妥当か (英数字語の共通度)。

    照合を取り違えると、更新の参考として別の項目の訳を渡してしまい、
    隣の項目の訳が重複したり、古い訳が残ったりする。JA に残っている
    英数字語の半分以上が EN にも現れれば妥当とみなす。JA に英数字語が
    なければ判断できないため妥当とみなす。
    """
    ja_tok = set(t.lower() for t in _RE_LATIN_WORD.findall("\n".join(ja_lines)))
    if not ja_tok:
        return True
    en_tok = set(t.lower() for t in _RE_LATIN_WORD.findall("\n".join(en_lines)))
    return len(ja_tok & en_tok) * 2 >= len(ja_tok)


_RE_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*[A-Za-z0-9_]|\d+(?:\.\d+)*")
_DUP_CHECK_TYPES = frozenset({"prose", "list_item", "admonition_inline"})
_DUP_SIMILAR_RATIO = 0.7


def _find_conflicting_duplicates(
    contents: list[tuple[str, list[str]] | None],
    sources: list[Block],
) -> list[int]:
    """EN の内容が異なるのに JA が同じになったブロックの位置を返す。

    箇条書きなどで照合を取り違えると、隣の項目の訳がそのまま使われ、
    同じ訳が 2 回現れる (そして本来の項目の訳が欠ける)。どちらが正しいか
    は判断できないため、該当するすべての位置を返す (EN から訳し直す)。
    短い行 (12 文字以下) は対象外。EN が言い回しだけ異なる場合
    (``Verify the filesystem reflects ...`` と ``Confirm the filesystem now
    reflects ...`` など、文字の一致率が :data:`_DUP_SIMILAR_RATIO` 以上)
    は、同じ訳で正しいため対象外。
    """
    seen: dict[str, list[int]] = {}
    for i, entry in enumerate(contents):
        if entry is None or entry[0] not in _DUP_CHECK_TYPES:
            continue
        text = "\n".join(entry[1]).strip()
        if len(text) <= 12:
            continue
        seen.setdefault(text, []).append(i)
    result: set[int] = set()
    for idxs in seen.values():
        if len(idxs) < 2:
            continue
        en = {i: "\n".join(sources[i].lines).strip().lower() for i in idxs}
        for a in idxs:
            for b in idxs:
                if a < b and difflib.SequenceMatcher(
                    None, en[a], en[b], autojunk=False
                ).ratio() < _DUP_SIMILAR_RATIO:
                    result.update((a, b))
    return sorted(result)


# ---------------------------------------------------------------------------
# Anchors — keep JA-only heading anchors and repair broken internal refs
# ---------------------------------------------------------------------------

_RE_TRAILING_ANCHOR = re.compile(r"\s*\[\[([^\],\]]+)(?:,[^\]]*)?\]\]\s*$")
_RE_INTERNAL_REF = re.compile(r"<<([^,>\n]+)(,[^>\n]*)?>>")
_RE_EXPLICIT_ID = re.compile(r"\[\[([^\],\]]+)(?:,[^\]]*)?\]\]|\[#([^\],.\]]+)")
_RE_HEADING_LINE = re.compile(r"^(={1,5})\s+(.+?)\s*$")


def _keep_ja_heading_anchor(
    old_ja: list[str] | None, new_lines: list[str], en_lines: list[str]
) -> list[str]:
    """訳し直した見出しに、JA にだけあった見出し末尾のアンカーを付け直す。

    JA では、EN の見出しの自動 ID (``_storage_profile_parameters``) で参照
    できるよう、見出し末尾にアンカーを付けていることがある。EN にはない
    ため、EN から訳し直すと消えてしまう。
    """
    if not old_ja or not new_lines:
        return new_lines
    m = _RE_TRAILING_ANCHOR.search(old_ja[0])
    if not m:
        return new_lines
    anchor = m.group(0).strip()
    if anchor in new_lines[0] or (en_lines and anchor in en_lines[0]):
        return new_lines
    return [new_lines[0].rstrip() + " " + anchor] + new_lines[1:]


_RE_ANCHOR_ONLY = re.compile(r"^\s*(\[\[[^\]]+\]\]|\[#[^\]]+\])\s*$")


def _auto_id(title: str) -> str:
    """Asciidoctor が見出しに付ける自動 ID (idprefix / idseparator は ``_``)。"""
    text = re.sub(r"<[^>]+>", "", title).lower()
    text = re.sub(r"&[a-z][a-z]+\d{0,2};|&#\d+;|[^\w\s.-]", "", text)
    return "_" + re.sub(r"[\s.-]+", "_", text.strip()).strip("_")


_RE_ANCHOR_LINE_ID = re.compile(r"^\s*(?:\[\[([^\],\]]+)(?:,[^\]]*)?\]\]|\[#([^\],.\]]+)[^\]]*\])\s*$")


def _headings(text: str) -> list[tuple[int, str, str | None]]:
    """``(行番号, 見出しテキスト, 明示アンカー)`` のリスト (コードブロック外)。

    明示アンカーは、見出しの末尾の ``[[id]]`` か、見出しの直前の行のアンカー
    (``[[id]]`` / ``[#id]``)。
    """
    out: list[tuple[int, str, str | None]] = []
    in_code = False
    delim = ""
    lines = text.split("\n")
    for n, line in enumerate(lines):
        if _RE_DELIM_LINE.match(line):
            if not in_code:
                in_code, delim = True, line.strip()
            elif line.strip() == delim:
                in_code = False
            continue
        if in_code:
            continue
        m = _RE_HEADING_LINE.match(line)
        if m and len(m.group(1)) >= 2:
            title = m.group(2)
            am = _RE_TRAILING_ANCHOR.search(title)
            anchor = am.group(1) if am else None
            if am:
                title = title[: am.start()].strip()
            if anchor is None and n > 0:
                pm = _RE_ANCHOR_LINE_ID.match(lines[n - 1])
                if pm:
                    anchor = pm.group(1) or pm.group(2)
            out.append((n, title, anchor))
    return out


def _repair_xref_anchors(ja_text: str, en_text: str) -> tuple[str, list[str]]:
    """JA のページ内参照 (``<<id>>``) のうち解決できないものを直す。

    EN の見出しの自動 ID を参照しているのに、JA の見出しは日本語なので
    自動 ID が異なり、参照先が見つからない場合がある (EN の見出しが変わって
    ID が変わった場合も含む)。見出しの数が EN と同じときに限り、同じ位置の
    JA の見出しの末尾に ``[[id]]`` を付ける。EN の見出しテキストで参照
    している (``<<Title Text>>``) 場合は、参照を ID の形に書き換える。

    Returns:
        ``(修正後のテキスト, 対応できなかった参照の説明のリスト)``。
    """
    ja_heads = _headings(ja_text)
    en_heads = _headings(en_text)
    defined: set[str] = set()
    for m in _RE_EXPLICIT_ID.finditer(ja_text):
        defined.add(m.group(1) or m.group(2))
    ja_titles = {title for _, title, _ in ja_heads}
    defined |= {_auto_id(title) for title in ja_titles}

    def resolved(ref: str) -> bool:
        is_title = " " in ref or any(c.isupper() for c in ref)
        return ref in defined or (is_title and ref in ja_titles)

    # コードブロック外の参照だけを対象にする
    lines = ja_text.split("\n")
    in_code = False
    delim = ""
    unresolved: list[str] = []
    for line in lines:
        if _RE_DELIM_LINE.match(line):
            if not in_code:
                in_code, delim = True, line.strip()
            elif line.strip() == delim:
                in_code = False
            continue
        if in_code:
            continue
        for m in _RE_INTERNAL_REF.finditer(line):
            ref = m.group(1).strip()
            if "#" in ref or ref.endswith(".adoc") or resolved(ref):
                continue
            if ref not in unresolved:
                unresolved.append(ref)
    if not unresolved:
        return ja_text, []

    notes: list[str] = []
    if len(ja_heads) != len(en_heads):
        return ja_text, [f"<<{r}>> (headings differ from EN)" for r in unresolved]

    rename: dict[str, str] = {}
    add_anchor: dict[int, str] = {}
    for ref in unresolved:
        pos = next(
            (k for k, (_, title, anchor) in enumerate(en_heads)
             if ref in (_auto_id(title), anchor, title)),
            None,
        )
        if pos is None:
            notes.append(f"<<{ref}>> (no matching EN heading)")
            continue
        _, en_title, en_anchor = en_heads[pos]
        target = ref if ref in (_auto_id(en_title), en_anchor) else (
            en_anchor or _auto_id(en_title)
        )
        line_no, _, ja_anchor = ja_heads[pos]
        if ja_anchor:
            # 既にある明示アンカーは置き換えない (それを使うほかの参照が切れる)
            target = ja_anchor
        elif line_no in add_anchor:
            # 1 つの見出しに足すアンカーは 1 つだけ。2 つ目以降の参照はそれに書き換える
            target = add_anchor[line_no]
        else:
            add_anchor[line_no] = target
        if target != ref:
            rename[ref] = target

    for line_no, anchor in add_anchor.items():
        lines[line_no] = lines[line_no].rstrip() + f" [[{anchor}]]"

    def _sub(m: re.Match) -> str:
        ref = m.group(1).strip()
        if ref not in rename:
            return m.group(0)
        # 表示テキストのない参照 (<<Title Text>>) は ID だけにする。
        # Asciidoctor が参照先の JA の見出しを表示する
        return f"<<{rename[ref]}{m.group(2) or ''}>>"

    in_code = False
    for n, line in enumerate(lines):
        if _RE_DELIM_LINE.match(line):
            if not in_code:
                in_code, delim = True, line.strip()
            elif line.strip() == delim:
                in_code = False
            continue
        if not in_code and rename:
            lines[n] = _RE_INTERNAL_REF.sub(_sub, line)
    return "\n".join(lines), notes


# ---------------------------------------------------------------------------
# Admonition keyword case — follow EN by position
# ---------------------------------------------------------------------------

_LOWER_ADMON_KWS = {
    "NOTE": "Note", "TIP": "Tip", "IMPORTANT": "Important",
    "WARNING": "Warning", "CAUTION": "Caution",
}
_RE_ANY_ADMON_PREFIX = re.compile(
    r"^(NOTE|WARNING|IMPORTANT|CAUTION|TIP|Note|Warning|Important|Caution|Tip"
    + "".join("|" + re.escape(k) for k in _TRANSLATED_ADMONITION_MAP)
    + r"):\s*"
)


def _admonition_keyword(block: Block, allow_translated: bool) -> str | None:
    """ブロック先頭のアドモニションキーワードを EN の表記で返す。

    ``NOTE`` (大文字、アドモニション) と ``Note`` (小文字、通常の段落) を
    区別する。``allow_translated`` なら日本語に訳されたキーワード
    (``注記:``) も ``NOTE`` として扱う。
    """
    if not block.lines or block.block_type not in ("admonition_inline", "prose"):
        return None
    m = _RE_ANY_ADMON_PREFIX.match(block.lines[0])
    if not m:
        return None
    kw = m.group(1)
    if kw in _TRANSLATED_ADMONITION_MAP:
        return _TRANSLATED_ADMONITION_MAP[kw] if allow_translated else None
    return kw


def _admonition_case_plan(
    en_blocks: list[Block], ja_blocks: list[Block]
) -> dict[int, str]:
    """JA ブロックのインデックス → EN と同じ表記のキーワード。

    EN と JA のアドモニション候補を出現順に対応づける。候補の数か
    キーワードの種類の並びが一致しない場合は、位置を特定できないため
    空の dict を返す (どのブロックも変更しない)。
    """
    en_seq = [k for b in en_blocks if (k := _admonition_keyword(b, False))]
    ja_seq = [
        (i, k) for i, b in enumerate(ja_blocks)
        if (k := _admonition_keyword(b, True))
    ]
    if len(en_seq) != len(ja_seq):
        return {}
    plan: dict[int, str] = {}
    for en_kw, (i, ja_kw) in zip(en_seq, ja_seq):
        if en_kw.upper() != ja_kw.upper():
            return {}
        plan[i] = en_kw
    return plan


def _set_admonition_keyword(lines: list[str], keyword: str) -> list[str]:
    rest = _RE_ANY_ADMON_PREFIX.sub("", lines[0], count=1)
    return [f"{keyword}: {rest}"] + list(lines[1:])


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------


def _get_section_title(blocks: list[Block], target: Block) -> str:
    """Return the human-readable heading for *target*'s section."""
    sp = target.section_path
    if sp == "_root":
        return "(document root)"
    for b in blocks:
        if b.block_type == "section_header" and b.section_path == sp:
            return re.sub(r"^=+\s*", "", b.lines[0]).strip() if b.lines else sp
    return sp


def _reconstruct_file(
    entries: list[tuple[str, list[str]]],
    gaps: list[int] | None = None,
) -> str:
    """Rebuild file text from ``(block_type, lines)`` pairs.

    ``gaps`` を渡した場合は、各ブロックの直前に ``gaps[i]`` 行の空行を置く
    (EN の空行の入れ方をそのまま再現する)。空行なしで続けると前のブロックと
    1 つにつながってしまう場合だけは、空行を 1 行入れる。``gaps`` がなければ
    従来の規則 (ブロック間に空行 1 行、リスト項目の間と属性・タイトルの後は
    空行なし) を使う。
    """
    parts: list[str] = []
    for i, (btype, lines) in enumerate(entries):
        if i > 0:
            prev_type, prev_lines = entries[i - 1]
            if gaps is not None:
                n_blank = gaps[i]
                if n_blank == 0 and _would_merge(prev_lines, lines):
                    n_blank = 1
                parts.extend([""] * n_blank)
            else:
                need_blank = True
                if prev_type in _NO_TRAILING_BLANK:
                    need_blank = False
                elif prev_type == "list_item" and btype == "list_item":
                    need_blank = False
                if need_blank:
                    parts.append("")
        parts.extend(lines)
    return "\n".join(parts) + "\n" if parts else ""


def _would_merge(prev_lines: list[str], lines: list[str]) -> bool:
    """2 つのブロックを空行なしで続けると 1 つのブロックとして解析されるか。"""
    if not prev_lines or not lines:
        return False
    return len(parse_blocks("\n".join(prev_lines + lines))) < 2


_RE_XREF_TARGET = re.compile(r"xref:([^\[]+)\[")
_RE_XREF_DISPLAY = re.compile(r"\[([^\]]*)\]")


def _extract_xref_target(line: str) -> str | None:
    m = _RE_XREF_TARGET.search(line)
    return m.group(1) if m else None


def _extract_xref_display(line: str) -> str:
    m = _RE_XREF_DISPLAY.search(line)
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------
# Inline sync-check
# ---------------------------------------------------------------------------


def _finalize_translation(
    block: Block,
    translated: str,
    prefix: str,
    ja_ref: list[str] | None = None,
    warnings: list[str] | None = None,
) -> list[str]:
    """AI の訳文を、ブロック種別ごとの規則で整えて行のリストにする。

    Args:
        warnings: 指定した場合、警告をすぐに表示せずにこのリストへ追加する
            (進捗の ``.`` を表示している間に割り込まないようにするため)。
    """
    result_lines = translated.strip().split("\n")
    result_lines = _strip_inner_blank_lines(list(block.lines), result_lines)
    bt = block.block_type
    if bt == "list_item":
        if prefix:
            result_lines = _restore_list_prefix(prefix, result_lines)
        result_lines = _ensure_list_prefix(block.lines, result_lines)
    elif bt == "admonition_inline":
        if prefix:
            result_lines = _restore_admonition_prefix(prefix, result_lines)
        result_lines = _ensure_admonition_prefix(block.lines, result_lines)
    elif bt == "section_header":
        result_lines = _ensure_heading_level(list(block.lines), result_lines)
        result_lines = _keep_ja_heading_anchor(
            ja_ref, result_lines, list(block.lines)
        )
    elif bt == "prose":
        result_lines = _ensure_admonition_case(list(block.lines), result_lines)
        result_lines = _ensure_dash_list(list(block.lines), result_lines)
    elif bt == "document_header":
        result_lines = _ensure_doc_header_attrs(list(block.lines), result_lines)
    if bt != "code_block":
        msgs: list[str] = []
        restored = _restore_embedded_code(list(block.lines), result_lines)
        if restored is None:
            msgs.append(f"  WARNING     {block.block_id}  (code inside the "
                        "block did not match EN; review needed)")
        else:
            result_lines = restored
            if ja_ref is not None and _has_embedded_ja_text(ja_ref):
                msgs.append(f"  WARNING     {block.block_id}  (EN changed, so "
                            "the Japanese text in a code block inside the "
                            "block was replaced with EN; translate it again "
                            "by hand if needed)")
        for msg in msgs:
            if warnings is not None:
                warnings.append(msg)
            else:
                print(msg)
    return result_lines


def _has_embedded_ja_text(lines: list[str]) -> bool:
    """ブロックの中に、本文を日本語に訳した text 系のコードブロックがあるか。"""
    return any(
        _drops_ja_text(lines[s:e], lines[s:e])
        for s, e in _embedded_code_ranges(lines)
    )


def _strip_prefix_for_prompt(block: Block) -> tuple[str, list[str]]:
    """プロンプトに渡す前に、リスト記号・アドモニションキーワードを外す。"""
    en_lines = list(block.lines)
    if block.block_type == "admonition_inline":
        return _strip_admonition_prefix(en_lines)
    if block.block_type == "list_item":
        return _strip_list_prefix(en_lines)
    return "", en_lines


def _build_refresh_prompt(section_title: str, en: str, current_ja: str) -> str:
    return (
        "あなたは技術文書の翻訳者です。OpenShift Virtualization に関する"
        "英語ドキュメントの日本語翻訳を、現在の英語に合わせて更新して"
        "ください。現在の日本語は古い版の英語を訳したもので、英語と"
        "食い違う箇所があります。\n\n"
        "## ルール\n"
        "- AsciiDoc の構文 (マークアップ、xref、コードブロック参照、"
        "リンク等) はそのまま維持すること\n"
        "- 英語にある属性参照 (`{ocp-min-version}` など波括弧で囲んだもの) と "
        "URL は、英語と同じ表記で必ず含めること。数値に置き換えないこと\n"
        "- 技術用語 (CLI コマンド、YAML キー、API 名、製品名) は"
        "英語のまま残すこと\n"
        + _TERM_GLOSSARY_RULES +
        "- AsciiDoc のアドモニションキーワード (NOTE:, WARNING:, "
        "IMPORTANT:, TIP:, CAUTION:) は英語のまま維持すること\n"
        "- 英語と食い違わない部分は、現在の日本語の表現を維持すること\n"
        "- 翻訳文のみを出力し、説明や注記は付けないこと\n\n"
        f"## セクション: {section_title}\n\n"
        f"## 現在の英語:\n{en}\n\n"
        f"## 現在の日本語翻訳 (古い):\n{current_ja}"
    )


# ---------------------------------------------------------------------------
# AI の呼び出しとキャッシュ (7.4 ステップ 8e)
# ---------------------------------------------------------------------------

# キャッシュのキーの種類: 本文 / コードブロックのタイトル / コードのコメント /
# 重複の訳し直し / nav.adoc の表示テキスト
_KIND_BODY = "body"
_KIND_TITLE = "title"
_KIND_COMMENT = "comment"
_KIND_DUP = "dup"
_KIND_NAV = "nav"


def _cache_key(
    target_sha: str,
    rel_path: str,
    block_id: str,
    kind: str,
    prompt: str,
    model: str | None,
    thinking_level: str | None,
) -> str:
    """AI の結果のキャッシュのキー (7.4 ステップ 8e)。

    キーは、対象 SHA、ファイル、新ブロックの ID、種類、入力のダイジェスト。
    ダイジェストは、プロンプト (ブロックの入力と指示部分。用語集を含む)、
    モデル名、thinking level から計算する。入力が変われば (旧訳や前後の訳が
    変わった場合も) キーが変わる。
    """
    digest = hashlib.sha256(
        "\0".join((prompt, model or "", thinking_level or "none")).encode("utf-8")
    ).hexdigest()
    return hashlib.sha256(
        json.dumps([target_sha, rel_path, block_id, kind, digest]).encode("utf-8")
    ).hexdigest()


class _Job(NamedTuple):
    """AI に訳させる 1 つの入力。

    ``prompt`` は完全なプロンプト。新規ページのバッチ (共通の指示を 1 回だけ
    書く) では原文のテキストで、指示は ``_Translator.translate`` の ``rules``。
    """

    rel_path: str
    block_id: str
    kind: str
    prompt: str


class _Translator:
    """AI の呼び出しとキャッシュ。

    成功した結果は、バッチごとにキャッシュ (プログレスファイルの ``cache``) に
    入れて保存する。呼び出す前にキャッシュを引き、キーが一致する結果があれば
    API を呼ばない。
    """

    def __init__(self, gemini_info: tuple[str, str], target_sha: str,
                 cache: dict, save) -> None:
        self.gemini_info = gemini_info
        self.target_sha = target_sha
        self.cache = cache
        self.save = save

    def key(self, job: _Job, rules: str | None = None) -> str:
        prompt = job.prompt if rules is None else f"{rules}\n\0\n{job.prompt}"
        return _cache_key(self.target_sha, job.rel_path, job.block_id, job.kind,
                          prompt, self.gemini_info[1], _thinking_level)

    def cached(self, jobs: list[_Job], rules: str | None = None) -> int:
        return sum(1 for job in jobs if self.key(job, rules) in self.cache)

    def translate(
        self,
        jobs: list[_Job],
        *,
        rules: str | None = None,
        batch_size: int | None = None,
        single: bool = False,
        progress=None,
    ) -> list[str | None]:
        """ジョブを訳す。失敗したものは ``None``。

        Args:
            rules: 新規ページのバッチの共通の指示 (``_call_ai_batch``)。
                ``None`` ならブロックごとの完全なプロンプトを並べる
                (``_call_ai_batch_full``)。
            batch_size: バッチサイズ (ファイルの処理を始めた時点の値)。
            single: 1 つずつ呼ぶ (コードのコメント、nav の表示テキスト)。
            progress: 呼び出しの後に、処理したジョブのインデックスの一覧を受け取る関数
                (キャッシュに当たったものは最初にまとめて)。
        """
        results: list[str | None] = [None] * len(jobs)
        todo: list[int] = []
        for i, job in enumerate(jobs):
            hit = self.cache.get(self.key(job, rules))
            if hit is not None:
                results[i] = hit
            else:
                todo.append(i)
        if progress and len(todo) < len(jobs):
            pending = set(todo)
            progress([i for i in range(len(jobs)) if i not in pending])
        size = 1 if single else max(1, batch_size or _rate_state.batch_size)
        for start in range(0, len(todo), size):
            chunk = todo[start:start + size]
            if single:
                outs = [_call_ai(self.gemini_info, jobs[chunk[0]].prompt)]
            elif rules is not None:
                outs = _call_ai_batch(
                    self.gemini_info, [jobs[i].prompt for i in chunk], rules)
            else:
                outs = _call_ai_batch_full(
                    self.gemini_info, [jobs[i].prompt for i in chunk])
            stored = False
            for i, out in zip(chunk, outs):
                if out is not None and out.strip():
                    results[i] = out
                    self.cache[self.key(jobs[i], rules)] = out
                    stored = True
            if stored:
                self.save()
            if progress:
                progress(chunk)
        return results


# ---------------------------------------------------------------------------
# 実行の状態
# ---------------------------------------------------------------------------

_LEGACY_PROGRESS_KEYS = ("completed_files", "sync_check_done")
_WRITING_FIELDS = ("output_hash", "pairs", "finalize_time", "failed_ids")


class _Run:
    """1 回の起動の状態。

    (このスクリプトはテストで ``sys.modules`` に登録せずにロードするため、
    ``dataclass`` を使わない)
    """

    def __init__(self, *, dry_run: bool, progress: dict, manifest: dict, sha: str,
                 tree: set[str], scopes: list[str], full_run: bool) -> None:
        self.dry_run = dry_run
        self.progress = progress
        self.manifest = manifest
        self.sha = sha
        self.tree = tree
        self.scopes = scopes
        self.full_run = full_run
        self.translator: _Translator | None = None
        self.stats: Counter = Counter()
        self.failed_blocks: list[tuple[str, str]] = []
        self.incomplete: set[str] = set()
        self.held: set[str] = set()
        self.errors: set[str] = set()
        self.recovered: set[str] = set()   # ステップ 3a で確定・登録した
        self.created: set[str] = set()     # ステップ 5 で登録した新規ページ
        self.done: set[str] = set()        # この起動で書いて確定したファイル
        self.formatted: set[str] = set()
        self.snapshots: dict[str, str | None] = {}   # 整合性の確認 (6.4.2) の後のスナップショット
        self.antora_updated = False
        self.playbook_updated = False

    @property
    def files(self) -> dict:
        return self.progress.setdefault("files", {})

    def save(self) -> None:
        if not self.dry_run:
            save_progress(self.progress)

    def problems(self) -> bool:
        return bool(self.incomplete or self.held or self.errors or self.failed_blocks)


def _plural(n: int, singular: str, plural_form: str) -> str:
    return f"{n} {singular}" if n == 1 else f"{n} {plural_form}"


def _module_of(path: str) -> str | None:
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] == "modules":
        return "/".join(parts[:2])
    return None


def _is_module_nav(path: str) -> bool:
    """モジュールの nav.adoc (``modules/<module>/nav.adoc``) か。

    ``pages/`` の中の ``nav.adoc`` という名前のページは、ほかのページと同じに扱う。
    """
    parts = path.split("/")
    return len(parts) == 3 and parts[0] == "modules" and parts[2] == "nav.adoc"


# ---------------------------------------------------------------------------
# 書き出しと確定 (7.4 ステップ 8h、9、新規ファイル翻訳)
# ---------------------------------------------------------------------------

def _finalize_written(run: _Run, rel: str, rec: dict, ja_text: str,
                      new_text: str | None = None):
    """書き出した日本語で確定処理を行い、``finalized`` を記録する。"""
    upstream_path = rec.get("upstream_path", rel)
    if new_text is None:
        new_text = git_show(run.sha, upstream_path)
        if new_text is None:
            raise FinalizeError(f"cannot read {upstream_path} at {run.sha}")
    old_text = None if rec.get("new_page") else read_text(snapshot_path(rel))
    pairs = rec.get("pairs")
    result = finalize_file(
        run.manifest, rel,
        upstream_path=upstream_path, target_sha=run.sha,
        old_text=old_text, new_text=new_text, ja_text=ja_text,
        now=rec["finalize_time"],
        pairs=[tuple(p) for p in pairs] if pairs is not None else None,
        failed_ids=rec.get("failed_ids") or (),
        checkpoint=lambda name, path: _checkpoint(name, path),
    )
    _checkpoint("before_finalized_record", rel)
    rec["stage"] = "finalized"
    run.save()
    return result


def _write_and_finalize(
    run: _Run,
    rel: str,
    text: str,
    *,
    upstream_path: str,
    new_text: str | None,
    pairs: list[tuple[int, int, str]] | None,
    new_page: bool = False,
    failed_ids: list[str] | tuple = (),
):
    """``writing`` を記録してから日本語を書き出し、確定する (9.16)。"""
    rec = run.files.setdefault(rel, {})
    if "ja_hash" not in rec:
        # ページは処理の前 (pending) に記録している。nav.adoc はここで記録し、
        # 書き出す前に中断したときに処理し直せるようにする
        before = read_text(rel)
        rec["ja_hash"] = text_hash(before) if before is not None else None
    if "snapshot_hash" not in rec:
        # 復旧で、確定処理がスナップショットを進めたかを見分けるため (9.16)
        snap = None if new_page else read_text(snapshot_path(rel))
        rec["snapshot_hash"] = text_hash(snap) if snap is not None else None
    if "entry_hash" not in rec:
        # 同じく、確定処理がマニフェストを書いたかを見分けるため
        rec["entry_hash"] = _entry_hash(run.manifest["files"].get(rel))
    rec.update({
        "stage": "writing",
        "upstream_path": upstream_path,
        "output_hash": text_hash(text),
        "pairs": [list(p) for p in pairs] if pairs is not None else None,
        "finalize_time": _now(),
        "new_page": new_page,
        "failed_ids": sorted(failed_ids),
    })
    rec.pop("error", None)
    run.save()
    _checkpoint("after_writing_record", rel)
    parent = os.path.dirname(rel)
    if parent:
        os.makedirs(parent, exist_ok=True)
    atomic_write_text(rel, text)
    _checkpoint("after_ja_write", rel)
    result = _finalize_written(run, rel, rec, text, new_text)
    run.done.add(rel)
    return result


# ---------------------------------------------------------------------------
# 中断した書き込みの復旧 (7.4 ステップ 3a、9.16)
# ---------------------------------------------------------------------------

def _already_finalized(run: _Run, rel: str, rec: dict) -> bool:
    """確定処理が済んでいるか。

    確定処理はマニフェストを書いた後でスナップショットを書く (6.4.2 の復旧も、
    マニフェストが対象版のときだけスナップショットを書く)。このため、
    ``upstream_commit`` が対象 SHA で、スナップショットが対象版になり、処理を
    始めたときのスナップショット (``snapshot_hash``) から変わっていれば、済んでいる。
    スナップショットが処理の前から対象版のまま (英語は変わらず、未訳や古い訳の
    ブロックだけを訳した場合) は、マニフェストを書いたかどうかが分からないため、
    済んでいないとみなして確定処理をやり直す (同じ入力から同じ結果になる)。
    """
    entry = run.manifest["files"].get(rel)
    if not entry or entry.get("upstream_commit") != run.sha:
        return False
    snapshot = read_text(snapshot_path(rel))
    target = git_show(run.sha, entry.get("upstream_path", rel))
    if snapshot is None or target is None or snapshot != target:
        return False
    return text_hash(snapshot) != rec.get("snapshot_hash")


def _entry_hash(entry: dict | None) -> str | None:
    """マニフェストのファイルエントリのハッシュ (エントリがなければ ``None``)。"""
    if entry is None:
        return None
    return text_hash(json.dumps(entry, sort_keys=True, ensure_ascii=False))


def _finalize_advanced(run: _Run, rel: str, rec: dict) -> bool:
    """この実行の確定処理が、マニフェスト (とスナップショット) を対象版に進めたか。

    新規ページはエントリがあれば進めている。既存ページは、``upstream_commit`` が
    対象 SHA で、スナップショットが処理を始めたときから変わっていれば進めている
    (確定処理はマニフェストの後でスナップショットを書き、6.4.2 の復旧もマニフェストが
    対象版のときだけスナップショットを書くため)。スナップショットが処理の前から
    対象版のまま (英語は変わらず、失敗したブロックなどを訳し直した) なら、エントリが
    処理を始めたとき (``entry_hash``) から変わっていれば進めている。
    """
    entry = run.manifest["files"].get(rel)
    if entry is None or entry.get("upstream_commit") != run.sha:
        return False
    if rec.get("new_page"):
        return True
    snapshot = read_text(snapshot_path(rel))
    if snapshot is not None and text_hash(snapshot) != rec.get("snapshot_hash"):
        return True
    return "entry_hash" in rec and _entry_hash(entry) != rec["entry_hash"]


def _restored_to_pending(run: _Run, rel: str, rec: dict) -> bool:
    """書き込み前の日本語に戻したファイルを ``pending`` に戻す。戻せなければ False。

    確定処理が既に基準を進めていた場合、既存ページは前の基準 (スナップショットと
    エントリ) を作り直せないため、手で確かめるよう求める (False)。新規ページは
    登録を取り消して、新規ページとして処理し直す。
    """
    if _finalize_advanced(run, rel, rec):
        if not rec.get("new_page"):
            return False
        if not run.dry_run:
            remove_file_entry(run.manifest, rel)
            save_manifest(run.manifest)
            snap = snapshot_path(rel)
            if os.path.exists(snap):
                os.remove(snap)
    _to_pending(rec)
    run.save()
    return True


def _restored_error(run: _Run, rel: str, rec: dict) -> None:
    rec["error"] = "restored after it was finalized"
    run.save()
    run.errors.add(rel)
    print(f"ERROR       {rel} was restored to its content before the run, but its "
          f"manifest entry was already updated to {run.sha[:12]}; "
          "update the Japanese to that English and run "
          f"sync-mark.py --upstream-ref {run.sha} {rel}, then rerun --resume")


def _to_pending(rec: dict) -> None:
    rec["stage"] = "pending"
    rec.pop("error", None)
    # entry_hash は、次に処理するときのエントリで記録し直す (再開のインライン check が
    # エントリの状態を書き換えることがあるため)
    for key in (*_WRITING_FIELDS, "entry_hash"):
        rec.pop(key, None)


def _recovery_error(run: _Run, rel: str) -> None:
    run.errors.add(rel)
    if rel in run.manifest["files"]:
        print(f"ERROR       {rel} changed after it was written; check it and run "
              f"sync-mark.py --upstream-ref {run.sha} {rel}, or restore it and "
              "rerun --resume")
    else:
        # 登録の前に中断した新規ページ。sync-mark.py は管理対象のファイルだけを
        # 扱うため、先に sync-init.py で登録する (sync-mark.py が mark_confirmed を記録する)
        print(f"ERROR       {rel} changed after it was written; check it and run "
              f"sync-init.py --upstream-ref {run.sha} {rel} and then "
              f"sync-mark.py --upstream-ref {run.sha} {rel}, or delete it and "
              "rerun --resume to translate it again")


def _complete_new_page_snapshot(run: _Run, rel: str, rec: dict) -> None:
    """新規ページの確定処理が、マニフェストを書いてスナップショットを書く前に中断して
    いたら、スナップショットを書く (確定処理が書く内容と同じ対象版の英語)。

    整合性の確認 (6.4.2) はスナップショットのないファイルを確かめない。これがないと、
    書き込み後に手で直したページを ``sync-mark.py`` で確定できない (スナップショットの
    ない管理対象のファイルは mark しない)。
    """
    entry = run.manifest["files"].get(rel)
    if (not rec.get("new_page") or entry is None
            or entry.get("upstream_commit") != run.sha
            or os.path.exists(snapshot_path(rel))):
        return
    text = git_show(run.sha, entry.get("upstream_path", rel))
    if text is None or not entry_matches_blocks(entry, parse(text)):
        return
    atomic_write_text(snapshot_path(rel), text)
    print(f"REPAIRED {rel} (snapshot restored to {run.sha})")


def _recover(run: _Run) -> None:
    """プログレスファイルで ``writing`` のファイルと、復旧エラーのファイルを片付ける。"""
    for rel in sorted(run.files):
        rec = run.files[rel]
        _complete_new_page_snapshot(run, rel, rec)
        ja = read_text(rel)
        current = text_hash(ja) if ja is not None else None
        if rec.get("error"):
            confirmed = rec.get("mark_confirmed") or {}
            if (confirmed.get("target_sha") == run.sha and current is not None
                    and confirmed.get("ja_hash") == current):
                rec.pop("error", None)
                rec["stage"] = "finalized"
                run.save()
                run.recovered.add(rel)
                print(f"FINALIZED   {rel} (marked by hand)")
            elif current == rec.get("ja_hash"):
                if not _restored_to_pending(run, rel, rec):
                    _restored_error(run, rel, rec)
            else:
                _recovery_error(run, rel)
            continue
        if rec.get("stage") != "writing":
            continue
        if current is not None and current == rec.get("output_hash"):
            if _already_finalized(run, rel, rec):
                rec["stage"] = "finalized"
                run.save()
            else:
                try:
                    _finalize_written(run, rel, rec, ja)
                except FinalizeError as e:
                    run.errors.add(rel)
                    print(f"ERROR       {e}")
                    continue
            run.recovered.add(rel)
            print(f"FINALIZED   {rel} (recovered)")
            # 新規ページの失敗ブロックは、中断しなかった場合と同じく失敗として
            # 数える (プログレスファイルを残し、次の --resume で訳す)
            run.failed_blocks.extend((rel, bid) for bid in rec.get("failed_ids") or ())
        elif current == rec.get("ja_hash"):
            if not _restored_to_pending(run, rel, rec):
                _restored_error(run, rel, rec)
        else:
            rec["error"] = "changed after it was written"
            run.save()
            _recovery_error(run, rel)


# ---------------------------------------------------------------------------
# 訳したブロックの仕上げ (7.4 ステップ 8g)
# ---------------------------------------------------------------------------

def _polish(lines: list[str]) -> tuple[list[str], int, bool]:
    """今回訳したブロックに、用語の自動修正と書式整形を当てる。

    Returns:
        ``(行, 用語の置き換えの数, 書式整形で変わったか)``。
    """
    text = "\n".join(lines)
    fixed, count = apply_fixes(text, _TERM_FIXES, _COMMENT_LANGS)
    formatted = format_text(fixed + "\n")[:-1]
    return formatted.split("\n"), count, formatted != fixed


def _restore_ja_admonition(en_lines: list[str], lines: list[str]) -> list[str]:
    """先頭の日本語のアドモニションキーワードを英語に戻す (9.20)。

    EN の同じブロックが小文字の表記 (``Note:``) で始まれば、それに合わせる。
    """
    if not lines:
        return lines
    m = _RE_JA_ADMONITION_PREFIX.match(lines[0])
    if not m:
        return lines
    keyword = _TRANSLATED_ADMONITION_MAP[m.group(1)]
    em = _RE_ANY_ADMON_PREFIX.match(en_lines[0]) if en_lines else None
    if em and em.group(1).upper() == keyword:
        keyword = em.group(1)
    return [f"{keyword}: {lines[0][m.end():]}"] + list(lines[1:])


def _heading_text(lines) -> str:
    return re.sub(r"^={1,5}\s+", "", lines[0]).strip() if lines else ""


def _without_anchor(title: str) -> str:
    return _RE_TRAILING_ANCHOR.sub("", title).strip()


def _assemble(
    contents: list[tuple[str, list[str]]],
    gaps: list[int],
    sources: list[Block],
    en_blocks: list[Block],
    en_text: str,
    rel: str,
) -> str:
    """ファイル全体の構文の補修をして本文を作る (7.4 ステップ 8g の後半)。

    順序: アドモニションキーワードを英語に戻す (9.20)、セクション重複の除去
    (9.22)、見出しレベル (9.25)、ページ内参照の修復 (9.29)、最後に setext 見出しを
    防ぐ ``[source,text]`` (9.36)。
    """
    contents = [
        (bt, _restore_ja_admonition(list(src.lines), lines))
        if bt in ("admonition_inline", "prose") else (bt, lines)
        for (bt, lines), src in zip(contents, sources)
    ]
    remove = _dedup_section_indices(contents, en_blocks)
    if remove:
        contents = [e for i, e in enumerate(contents) if i not in remove]
        gaps = [g for i, g in enumerate(gaps) if i not in remove]
    contents = _enforce_heading_structure(contents, en_blocks)
    text = _reconstruct_file(contents, gaps)
    text, notes = _repair_xref_anchors(text, en_text)
    for note in notes:
        print(f"  WARNING     unresolved reference {note}")
    text, added, unsure = _guard_setext_titles(text, en_text)
    for n in unsure:
        print(f"  WARNING     {rel}:{n} (this line may be read as a heading; "
              "the English page has a heading of the same shape and its code "
              f"blocks could not be matched, so {SETEXT_GUARD_ATTR} was not "
              "added. Check it by hand)")
    for n in added:
        print(f"  SETEXT      {rel}:{n} ({SETEXT_GUARD_ATTR} added so that "
              "the line above the code block is not read as a heading)")
    return text


# ---------------------------------------------------------------------------
# 既存ページの更新 (7.4 ステップ 8)
# ---------------------------------------------------------------------------

_MODE_TEXT = {
    "new": "new",
    "untranslated": "untranslated",
    "outdated": "outdated",
    "outdated_stale": "outdated; was stale",
    "refresh": "stale",
    "refskip": "outdated",
    "review": "new",
}


def _block_mode(fa: FileAnalysis, n: int) -> str:
    """新ブロックの扱い (7.4 ステップ 8c の表)。"""
    comp, view = fa.comp, fa.view
    if n in comp.suppressed:
        return "suppressed"
    pair = comp.pair_of_new(n)
    if pair is None:
        return "review" if n in comp.reviews else "new"
    state = view.state(pair.old)
    ja = comp.ja.get(n)
    if pair.kind == UNCHANGED:
        if state == SYNCED:
            return "keep" if ja is not None else "new"
        if state[0] == "stale":
            return "refresh" if ja is not None else "new"
        return "untranslated"
    if state[0] == "untranslated" or ja is None:
        return "untranslated"
    if state[0] == "stale":
        return "outdated_stale"
    if not _ja_reference_fits(fa.old_blocks[pair.old].lines, ja.lines):
        return "refskip"
    return "outdated"


def _process_page(run: _Run, rel: str, fa: FileAnalysis, snapshot: str,
                  upstream: str, ja_text: str) -> str:
    """既存ページを対象版に合わせて更新し、確定する。

    Returns:
        ``"finalized"``、``"incomplete"``、``"hold"``、``"dry-run"`` のどれか。
    """
    entry = run.manifest["files"][rel]
    upstream_path = entry.get("upstream_path", rel)
    rec = run.files.get(rel)
    snap_hash, ja_hash = text_hash(snapshot), text_hash(ja_text)
    if rec and (rec.get("snapshot_hash"), rec.get("ja_hash")) != (snap_hash, ja_hash):
        print(f"NOTE        {rel} changed since the previous run; recomputing")
    rec = run.files.setdefault(rel, {})
    rec.update(stage="pending", snapshot_hash=snap_hash, ja_hash=ja_hash,
               entry_hash=_entry_hash(entry), upstream_path=upstream_path,
               new_page=False)
    run.save()

    print(f"{rel}:")
    holds = [line for line in fa.lines if line.label == "HOLD"]
    if holds or fa.duplicates:
        for line in holds:
            print(line.render())
        print("  HOLD        JA left unchanged (resolve the blocks above by hand)")
        run.held.add(rel)
        return "hold"

    old_blocks, new_blocks = fa.old_blocks, fa.new_blocks
    comp, view = fa.comp, fa.view
    en_gaps = _block_gaps(new_blocks)
    modes = {n: _block_mode(fa, n) for n in range(len(new_blocks))}
    kept = [n for n, m in modes.items() if m == "keep"]

    def adjacent(n: int, step: int) -> str:
        k = n + step
        while 0 <= k < len(new_blocks):
            if modes[k] == "keep":
                return "\n".join(comp.ja[k].lines)
            k += step
        return "(なし)"

    batch_size = _rate_state.batch_size
    contents: list[tuple[str, list[str]]] = []
    sources: list[Block] = []
    gaps: list[int] = []
    translated: list[bool] = []
    body_jobs: list[_Job] = []
    body_meta: list[tuple[int, Block, str, list[str] | None, str]] = []  # (位置, ブロック, 接頭辞, 旧 JA, 扱い)
    comment_jobs: list[_Job] = []
    comment_meta: list[tuple[int, Block, list[str], list[str] | None, bool]] = []
    title_targets: list[int] = []
    code_refs: dict[int, tuple[list[str], list[str]]] = {}
    warnings: list[str] = []
    term_count = 0
    formatted = False
    counted = {"blocks": 0, "code": 0}

    def emit(block: Block, btype: str, lines: list[str], gap: int,
             done: bool = False) -> int:
        contents.append((btype, list(lines)))
        sources.append(block)
        gaps.append(gap)
        translated.append(done)
        return len(contents) - 1

    for n, block in enumerate(new_blocks):
        mode = modes[n]
        bid = block.block_id
        if mode == "suppressed":
            print(f"  MERGED      {bid}  (already merged into adjacent JA block)")
            continue
        pair = comp.pair_of_new(n)
        ja = comp.ja.get(n)
        ja_lines = list(ja.lines) if ja is not None else None
        gap = en_gaps[n]
        anchor = comp.anchors.get(n)
        if anchor:
            emit(block, "block_attribute", list(anchor), gap)
            gap = 0
        if pair is not None and pair.old in view.split:
            print(f"  SPLIT       {bid}  (merged JA block split to match EN)")
        if mode == "review":
            print(f"  REVIEW      {bid}  (same English as other old blocks "
                  "with different JA; translated from EN)")
        elif mode == "refskip":
            print(f"  REFSKIP     {bid}  (JA reference does not match EN; "
                  "translating from EN)")

        bt = block.block_type
        en_lines = list(block.lines)

        # literal_block / block_attribute: AI を呼ばない (9.33)
        if bt in _IMMUTABLE_TYPES:
            lines = en_lines
            if (bt == "literal_block" and mode == "keep" and ja_lines is not None
                    and _is_literal_block_lines(ja_lines)):
                lines = ja_lines
            emit(block, bt, lines, gap)
            continue

        if mode == "keep":
            if bt == "code_block" and _split_code_block(ja_lines) is None:
                merged = _merge_code_block(en_lines, ja_lines,
                                           _comments_translatable(en_lines), True)
                if merged is not None:
                    emit(block, bt, merged, gap)
                    continue
                mode = "outdated"
            else:
                lines = ja_lines
                if bt == "section_header":
                    lines = _ensure_heading_level(en_lines, lines)
                    en_title = _without_anchor(_heading_text(en_lines))
                    ja_title = _without_anchor(_heading_text(lines))
                    if (_heading_glossary_lookup(en_title) is None
                            and ja_title in _HEADING_GLOSSARY.values()):
                        print(f"  WARNING     {bid}  (heading may belong to "
                              "another section (review needed))")
                emit(block, bt, lines, gap)
                continue

        # ここからは今回訳すブロック
        ref = ja_lines if mode in ("outdated", "outdated_stale", "refresh") else None
        if bt == "code_block":
            keep_title = (
                pair is not None
                and _code_title(old_blocks[pair.old].lines) == _code_title(en_lines)
            )
            translatable = _comments_translatable(en_lines)
            if ref is not None and _drops_ja_text(en_lines, ref):
                warnings.append(f"  WARNING     {bid}  (EN changed, so the Japanese "
                                "text in the code block was replaced with EN; "
                                "translate it again by hand if needed)")
            idx = emit(block, bt, en_lines, gap)
            if translatable:
                header, body, footer = _split_code_block(en_lines)
                cur = None
                if ref is not None:
                    parts = _split_code_block(ref)
                    cur = "\n".join(parts[1] if parts else ref)
                comment_jobs.append(_Job(rel, bid, _KIND_COMMENT,
                                         _build_code_comment_prompt("\n".join(body), cur)))
                comment_meta.append((idx, block, header + ["\0"] + footer, ref, keep_title))
            else:
                result = None
                if ref is not None:
                    result = _merge_code_block(en_lines, ref, False, keep_title)
                contents[idx] = (bt, result or en_lines)
                if (_code_title(contents[idx][1]) == _code_title(en_lines)
                        and _code_title(en_lines) is not None
                        and _title_needs_translation(_code_title(en_lines))):
                    title_targets.append(idx)
            if ref is not None and _has_ja_guard(en_lines, ref):
                code_refs[idx] = (en_lines, ref)
            continue

        if bt == "section_header":
            glossary = _apply_heading_glossary(en_lines)
            if glossary is not None:
                lines = _ensure_heading_level(en_lines, glossary)
                lines = _keep_ja_heading_anchor(ja_lines, lines, en_lines)
                emit(block, bt, lines, gap, done=True)
                print(f"  GLOSSARY    {bid}  (heading from glossary)")
                counted["blocks"] += 1
                continue

        section = _get_section_title(new_blocks, block)
        prefix, stripped = _strip_prefix_for_prompt(block)
        if mode in ("outdated", "outdated_stale"):
            old_block = old_blocks[pair.old]
            old_prefix, old_stripped = _strip_prefix_for_prompt(old_block)
            cur = ref
            if bt == "admonition_inline":
                cur = _strip_admonition_prefix(list(ref))[1]
            elif bt == "list_item":
                cur = _strip_list_prefix(list(ref))[1]
            prefix = prefix or old_prefix
            prompt = _build_outdated_prompt(
                section, "\n".join(old_stripped), "\n".join(stripped),
                "\n".join(cur), stale=mode == "outdated_stale",
            )
        elif mode == "refresh":
            cur = ref
            if prefix:
                cur = (_strip_admonition_prefix(list(ref))[1]
                       if bt == "admonition_inline"
                       else _strip_list_prefix(list(ref))[1])
            prompt = _build_refresh_prompt(section, "\n".join(stripped), "\n".join(cur))
        else:
            prompt = _build_new_prompt(section, "\n".join(stripped),
                                       adjacent(n, -1), adjacent(n, 1))
        idx = emit(block, bt, en_lines, gap)
        body_jobs.append(_Job(rel, bid, _KIND_BODY, prompt))
        heading_ref = ja_lines if bt == "section_header" else None
        body_meta.append((idx, block, prefix, ref if ref is not None else heading_ref, mode))

    # ---- AI の呼び出し ----
    failed: list[str] = []
    body_out = run.translator.translate(body_jobs, batch_size=batch_size)
    comment_out = run.translator.translate(comment_jobs, single=True)

    for (idx, block, prefix, ref, mode), out in zip(body_meta, body_out):
        if out is None:
            failed.append(block.block_id)
            continue
        lines = _finalize_translation(block, out, prefix, ref, warnings=warnings)
        lines, n_fix, changed = _polish(lines)
        term_count += n_fix
        formatted = formatted or changed
        contents[idx] = (block.block_type, lines)
        translated[idx] = True
        print(f"  TRANSLATED  {block.block_id}  ({_MODE_TEXT[mode]})")
        counted["blocks"] += 1
        if mode in ("refresh", "outdated_stale"):
            left = stale_refs(block.lines, lines)
            if left:
                warnings.append(f"  WARNING     {block.block_id}  (lacks "
                                f"{', '.join(sorted(left))}; still stale "
                                "(review needed))")

    for (idx, block, frame, ref, keep_title), out in zip(comment_meta, comment_out):
        en_lines = list(block.lines)
        if out is None:
            failed.append(block.block_id)
            continue
        header, footer = frame[:frame.index("\0")], frame[frame.index("\0") + 1:]
        candidate = header + out.strip().split("\n") + footer
        if ref is not None and keep_title:
            ja_title = _code_title(ref)
            if ja_title:
                candidate = _set_code_title(candidate, ja_title)
        result = _merge_code_block(en_lines, candidate, True)
        if result is None:
            warnings.append(f"  WARNING     {block.block_id}  (translated code did "
                            "not match EN; comments left in English)")
            result = (_merge_code_block(en_lines, ref, False, keep_title)
                      if ref is not None else None) or en_lines
        else:
            result, n_fix, changed = _polish(result)
            term_count += n_fix
            formatted = formatted or changed
            print(f"  TRANSLATED  {block.block_id}  (code block comments translated)")
            counted["code"] += 1
            translated[idx] = True
        contents[idx] = ("code_block", result)
        en_title = _code_title(en_lines)
        if (en_title is not None and _code_title(result) == en_title
                and _title_needs_translation(en_title)):
            title_targets.append(idx)

    # コードブロックのタイトル (ファイルごとに 1 回の呼び出し)
    if title_targets and not failed:
        jobs = [_Job(rel, sources[i].block_id, _KIND_TITLE,
                     _build_new_file_prompt(_code_title(contents[i][1])[1:]))
                for i in title_targets]
        outs = run.translator.translate(jobs, batch_size=len(jobs))
        for i, out in zip(title_targets, outs):
            if out is None:
                failed.append(sources[i].block_id)
                continue
            lines, n_fix, changed = _polish(_set_code_title(contents[i][1], out))
            term_count += n_fix
            formatted = formatted or changed
            if not translated[i]:
                counted["code"] += 1
            contents[i] = (contents[i][0], lines)
            translated[i] = True

    # 異なる EN が同じ訳になったブロックを、今回訳した方だけ EN から訳し直す (9.30)
    if not failed:
        dup = [i for i in _find_conflicting_duplicates(contents, sources) if translated[i]]
        if dup:
            jobs = []
            prefixes = []
            for i in dup:
                block = sources[i]
                prefix, stripped = _strip_prefix_for_prompt(block)
                prefixes.append(prefix)
                jobs.append(_Job(rel, block.block_id, _KIND_DUP, _build_new_prompt(
                    _get_section_title(new_blocks, block), "\n".join(stripped),
                    "(なし)", "(なし)")))
            outs = run.translator.translate(jobs, batch_size=batch_size)
            for i, prefix, out in zip(dup, prefixes, outs):
                block = sources[i]
                if out is None:
                    failed.append(block.block_id)
                    continue
                lines = _finalize_translation(block, out, prefix, warnings=warnings)
                lines, n_fix, changed = _polish(lines)
                term_count += n_fix
                formatted = formatted or changed
                contents[i] = (block.block_type, lines)
                print(f"  RETRANSLATE {block.block_id}  "
                      "(same translation as a different EN block)")

    for w in warnings:
        print(w)

    if failed:
        print(f"  INCOMPLETE  {_plural(len(failed), 'block', 'blocks')} failed; "
              "JA left unchanged")
        run.failed_blocks.extend((rel, bid) for bid in failed)
        run.incomplete.add(rel)
        return "incomplete"

    # JA にだけある属性行 ([source,text]) を、組み立て直したコードブロックに残す (9.36)
    for i, (en_lines, ref) in code_refs.items():
        btype, lines = contents[i]
        prev = contents[i - 1][1] if i > 0 else []
        prev_line = prev[-1] if prev and gaps[i] == 0 else None
        attrs = _keeps_ja_attrs(en_lines, ref, prev_line)
        if attrs and not _code_attr_lines(lines):
            contents[i] = (btype, attrs + lines)

    for o in comp.deleted:
        print(f"  REMOVED     {old_blocks[o].block_id}  (removed from upstream)")
    shifted = sum(1 for n in kept
                  if old_blocks[comp.pair_of_new(n).old].block_id != new_blocks[n].block_id)
    if kept:
        note = f" ({_plural(shifted, 'ID shifted', 'IDs shifted')})" if shifted else ""
        print(f"  KEPT        {_plural(len(kept), 'block', 'blocks')}{note}")
    if term_count:
        print(f"  TERMFIX     {rel} ({term_count} replaced)")

    text = _assemble(contents, gaps, sources, new_blocks, upstream, rel)

    run.stats["blocks_translated"] += counted["blocks"]
    run.stats["code_comments"] += counted["code"]
    run.stats["blocks_removed"] += len(comp.deleted)
    run.stats["blocks_kept"] += len(kept)
    if formatted:
        run.formatted.add(rel)
    if run.dry_run:
        run.stats["files_updated"] += 1
        return "dry-run"
    pairs = [(p.old, p.new, p.kind) for p in comp.pairs]
    _write_and_finalize(run, rel, text, upstream_path=upstream_path,
                        new_text=upstream, pairs=pairs)
    print(f"  FINALIZED   {os.path.basename(rel)}")
    run.stats["files_updated"] += 1
    return "finalized"


# ---------------------------------------------------------------------------
# upstream の新規ページ (7.4 ステップ 5、新規ファイル翻訳)
# ---------------------------------------------------------------------------

_NEW_FILE_RULES = (
    "あなたは技術文書の翻訳者です。OpenShift Virtualization に関する"
    "英語ドキュメントを日本語に翻訳してください。\n\n"
    "## ルール\n"
    "- AsciiDoc の構文 (マークアップ、xref、コードブロック参照、リンク等)"
    " はそのまま維持すること\n"
    "- 技術用語 (CLI コマンド、YAML キー、API 名、製品名) は"
    "英語のまま残すこと\n"
    + _TERM_GLOSSARY_RULES +
    "- AsciiDoc のアドモニションキーワード "
    "(NOTE:, WARNING:, IMPORTANT:, TIP:, CAUTION:) は"
    "英語のまま維持すること。日本語に翻訳しないこと\n"
    "- インラインアドモニション (NOTE: テキスト) と"
    "ブロックアドモニション ([NOTE]\\n====) の形式を"
    "相互に変換しないこと\n"
    "- `Note:` (小文字 n) は通常テキストであり、AsciiDoc のアドモニション"
    "キーワード `NOTE:` (大文字) に変換しないこと。"
    "同様に `Tip:`, `Important:`, `Warning:`, `Caution:` も"
    "小文字始まりの場合は大文字に変換しないこと\n"
    "- 翻訳文のみを出力し、説明や注記は付けないこと\n"
    "- 自然な日本語で、技術的に正確な翻訳を行うこと"
)


def _translate_new_page(run: _Run, rel: str) -> None:
    """upstream の新規ページを全文翻訳して書き出し、確定処理で登録する。

    翻訳に失敗したブロックは英語のまま書き出し、``untranslated``
    (``reason: failed``) で登録する (9.16)。
    """
    en_text = git_show(run.sha, rel)
    if en_text is None:
        run.errors.add(rel)
        print(f"ERROR       {rel} (cannot read at {run.sha})")
        return
    blocks = parse_blocks(en_text)
    generate_block_ids(blocks)
    duplicates = find_duplicate_ids(blocks)
    if duplicates:
        for block_id, first, dup in duplicates:
            print(f"HOLD        {rel} (duplicate block ID {block_id}: L{first}, L{dup})")
        run.held.add(rel)
        return
    rec = run.files.setdefault(rel, {})
    rec.update(stage="pending", snapshot_hash=None, ja_hash=None, entry_hash=None,
               upstream_path=rel, new_page=True)
    run.save()

    batch_size = _rate_state.batch_size
    contents: list[tuple[str, list[str]]] = []
    jobs: list[_Job] = []
    meta: list[tuple[int, Block, str, bool]] = []     # (位置, ブロック, 接頭辞, タイトルか)
    comment_jobs: list[_Job] = []
    comment_meta: list[tuple[int, Block]] = []
    done: set[int] = set()
    failed: list[str] = []
    warnings: list[str] = []

    for block in blocks:
        idx = len(contents)
        bt = block.block_type
        contents.append((bt, list(block.lines)))
        if bt in _IMMUTABLE_TYPES:
            continue
        if bt == "code_block":
            en_lines = list(block.lines)
            if _comments_translatable(en_lines):
                header, body, footer = _split_code_block(en_lines)
                comment_jobs.append(_Job(rel, block.block_id, _KIND_COMMENT,
                                         _build_code_comment_prompt("\n".join(body))))
                comment_meta.append((idx, block))
            title = _code_title(en_lines)
            if title is not None and _title_needs_translation(title):
                jobs.append(_Job(rel, block.block_id, _KIND_TITLE, title[1:]))
                meta.append((idx, block, "", True))
            continue
        if bt == "section_header":
            glossary = _apply_heading_glossary(block.lines)
            if glossary is not None:
                contents[idx] = (bt, _ensure_heading_level(list(block.lines), glossary))
                done.add(idx)
                continue
        prefix, stripped = _strip_prefix_for_prompt(block)
        jobs.append(_Job(rel, block.block_id, _KIND_BODY, "\n".join(stripped)))
        meta.append((idx, block, prefix, False))

    # 進捗はブロックで数える (コードブロックはタイトルとコメントの 2 つのジョブに
    # なることがあり、AI を呼ばないブロックもある)。ジョブがすべてキャッシュに当たる
    # ブロックを cached と数え、ジョブがすべて終わったブロックごとに . を出す
    total = sum(1 for b in blocks if b.block_type not in _IMMUTABLE_TYPES)
    remaining = Counter(job.block_id for job in jobs + comment_jobs)
    uncached = {job.block_id for job in jobs
                if not run.translator.cached([job], _NEW_FILE_RULES)}
    uncached |= {job.block_id for job in comment_jobs if not run.translator.cached([job])}
    cached = len(set(remaining) - uncached)
    print(f"  TRANSLATING {os.path.basename(rel)} ({total} blocks, {cached} cached)",
          end="", flush=True)
    print("." * max(0, total - len(remaining)), end="", flush=True)

    def dots_for(job_list: list[_Job]):
        def dots(indices: list[int]) -> None:
            n = 0
            for i in indices:
                bid = job_list[i].block_id
                remaining[bid] -= 1
                if remaining[bid] == 0:
                    n += 1
            print("." * n, end="", flush=True)
        return dots

    outs = run.translator.translate(jobs, rules=_NEW_FILE_RULES,
                                    batch_size=batch_size, progress=dots_for(jobs))
    comment_outs = run.translator.translate(comment_jobs, single=True,
                                            progress=dots_for(comment_jobs))
    print()

    for (idx, block), out in zip(comment_meta, comment_outs):
        if out is None:
            failed.append(block.block_id)
            continue
        en_lines = list(block.lines)
        header, _, footer = _split_code_block(en_lines)
        merged = _merge_code_block(en_lines, header + out.strip().split("\n") + footer, True)
        if merged is None:
            warnings.append(f"  WARNING     {block.block_id}  (translated code did "
                            "not match EN; comments left in English)")
            continue
        contents[idx] = ("code_block", merged)
        done.add(idx)
    for (idx, block, prefix, is_title), out in zip(meta, outs):
        if out is None:
            if block.block_id not in failed:
                failed.append(block.block_id)
            continue
        if is_title:
            contents[idx] = ("code_block", _set_code_title(contents[idx][1], out))
        else:
            contents[idx] = (block.block_type,
                             _finalize_translation(block, out, prefix, warnings=warnings))
        done.add(idx)
    for w in warnings:
        print(w)

    term_count = 0
    for idx in sorted(done):
        if blocks[idx].block_id in failed:
            # タイトルかコメントの一方が失敗したコードブロックは英語に戻す
            contents[idx] = (blocks[idx].block_type, list(blocks[idx].lines))
            continue
        lines, n_fix, changed = _polish(contents[idx][1])
        term_count += n_fix
        if changed:
            run.formatted.add(rel)
        contents[idx] = (contents[idx][0], lines)
    if term_count:
        print(f"  TERMFIX     {rel} ({term_count} replaced)")

    # 異なる EN が同じ訳になったブロックを、EN から 1 回だけ訳し直す (9.30。既存
    # ページと同じ)。失敗したブロックは、ほかの失敗と同じく英語のまま書き出す
    dup = [i for i in _find_conflicting_duplicates(contents, blocks)
           if i in done and blocks[i].block_id not in failed]
    if dup:
        dup_jobs: list[_Job] = []
        prefixes: list[str] = []
        for i in dup:
            prefix, stripped = _strip_prefix_for_prompt(blocks[i])
            prefixes.append(prefix)
            dup_jobs.append(_Job(rel, blocks[i].block_id, _KIND_DUP, _build_new_prompt(
                _get_section_title(blocks, blocks[i]), "\n".join(stripped),
                "(なし)", "(なし)")))
        dup_warnings: list[str] = []
        for i, prefix, out in zip(dup, prefixes,
                                  run.translator.translate(dup_jobs, batch_size=batch_size)):
            block = blocks[i]
            if out is None:
                failed.append(block.block_id)
                contents[i] = (block.block_type, list(block.lines))
                continue
            lines = _finalize_translation(block, out, prefix, warnings=dup_warnings)
            lines, _n_fix, changed = _polish(lines)
            if changed:
                run.formatted.add(rel)
            contents[i] = (block.block_type, lines)
            print(f"  RETRANSLATE {block.block_id}  (same translation as a different EN block)")
        for w in dup_warnings:
            print(w)

    text = _assemble(contents, _block_gaps(blocks), blocks, blocks, en_text, rel)
    count = sum(1 for idx in done if blocks[idx].block_id not in failed)
    run.failed_blocks.extend((rel, bid) for bid in failed)
    run.created.add(rel)
    if not run.dry_run:
        _write_and_finalize(run, rel, text, upstream_path=rel, new_text=en_text,
                            pairs=[], new_page=True, failed_ids=failed)
    print(f"NEW FILE    {rel} ({_plural(count, 'block', 'blocks')} translated)")
    run.stats["new_files"] += 1


# ---------------------------------------------------------------------------
# upstream で削除されたページ・モジュール (7.4 ステップ 6)
# ---------------------------------------------------------------------------

def _under_symlink(path: str) -> bool:
    """``path`` (リポジトリからの相対パス) の親ディレクトリのどれかがシンボリックリンクか。

    そうなら、``path`` を消すとリンク先 (リポジトリの外かもしれない) のファイルを消す。
    """
    parts = path.replace(os.sep, "/").split("/")[:-1]
    return any(os.path.islink("/".join(parts[:i + 1])) for i in range(len(parts)))


def _ja_page_files() -> list[str]:
    """日本語の ``modules/<module>/pages/`` の下の ``.adoc`` (``/`` 区切り)。

    ディレクトリのシンボリックリンクはたどらない (Git はリンク自体を記録するため、
    リンク先のファイルはツリーにないものとして削除の候補になってしまう)。
    """
    out: list[str] = []
    if not os.path.isdir("modules"):
        return out
    for name in sorted(os.listdir("modules")):
        pages = os.path.join("modules", name, "pages")
        if os.path.islink(os.path.join("modules", name)) or os.path.islink(pages):
            continue
        for root, dirs, files in os.walk(pages):     # followlinks=False
            dirs[:] = [d for d in dirs if not d.startswith(".")]   # glob と同じく隠しを除く
            for f in files:
                if f.endswith(".adoc") and not f.startswith("."):
                    out.append(os.path.join(root, f).replace(os.sep, "/"))
    return out


def _only_generated_assets(module: str) -> bool:
    """モジュールのディレクトリに、CI が生成するファイルのほかにファイルがないか。

    モジュールを削除しても、生成されるファイル (PDF) は残す。残ったディレクトリを
    次の実行でまた削除の対象にしないため。
    """
    for root, _dirs, names in os.walk(module):
        for name in names:
            if os.path.normpath(os.path.join(root, name)) not in _JA_GENERATED_ASSETS:
                return False
    return True


def _delete_module_dir(run: _Run, module: str) -> None:
    """モジュールのディレクトリを消す。CI が生成するファイルは残す。

    シンボリックリンクは、リンクだけを消す (リンク先をたどって消さない)。
    """
    if os.path.islink(module):
        if not run.dry_run:
            os.remove(module)
        return
    if not os.path.isdir(module):
        return
    for root, dirs, files in os.walk(module, topdown=False):
        for name in files:
            path = os.path.join(root, name).replace(os.sep, "/")
            if os.path.normpath(path) in _JA_GENERATED_ASSETS:
                print(f"WARNING     {path} kept (generated by CI); check the PDF "
                      "output path")
                continue
            if not run.dry_run:
                os.remove(path)
        if not run.dry_run:
            for name in dirs:
                sub = os.path.join(root, name)
                if os.path.islink(sub):
                    os.remove(sub)      # os.walk はリンクの中に入らない
                elif os.path.isdir(sub) and not os.listdir(sub):
                    os.rmdir(sub)
    if not run.dry_run and os.path.isdir(module) and not os.listdir(module):
        os.rmdir(module)


def _delete_pages(run: _Run, pages: list[str], ja_only: list[str],
                  modules: list[str]) -> int:
    """削除されたページとモジュールを消す。マニフェストのエントリは最後に取り除く。"""
    files = run.manifest["files"]
    removed_entries: list[str] = []
    def remove(path: str) -> None:
        # 親ディレクトリがシンボリックリンクなら、リンク先のファイルを消さない
        if _under_symlink(path):
            print(f"WARNING     {path} is under a symbolic link; not deleted")
        elif os.path.lexists(path):
            os.remove(path)

    for rel in pages:
        if not run.dry_run:
            remove(rel)
            remove(snapshot_path(rel))
            _checkpoint("after_snapshot_delete", rel)
        removed_entries.append(rel)
        print(f"DELETED     {rel} (no upstream counterpart)")
    for rel in ja_only:
        if not run.dry_run:
            remove(rel)
        print(f"DELETED     {rel} (no upstream counterpart)")
    for module in modules:
        _delete_module_dir(run, module)
        snap_dir = os.path.join(SNAPSHOT_DIR, module)
        if not run.dry_run:
            if os.path.islink(snap_dir):
                os.remove(snap_dir)
            elif os.path.isdir(snap_dir) and not _under_symlink(snap_dir):
                shutil.rmtree(snap_dir)
        removed_entries.extend(k for k in files if k.startswith(module + "/"))
        print(f"DELETED     {module}/ (entire module, no upstream counterpart)")
    if removed_entries and not run.dry_run:
        for rel in removed_entries:
            remove_file_entry(run.manifest, rel)
        save_manifest(run.manifest)
    return len(pages) + len(ja_only) + len(modules)


# ---------------------------------------------------------------------------
# nav.adoc の同期 (7.4 ステップ 9、9.13)
# ---------------------------------------------------------------------------

def _xref_label(line: str) -> str:
    m = _RE_XREF_LABEL.search(line)
    return m.group(2) if m else _extract_xref_display(line)


def _with_label(line: str, label: str) -> str:
    m = _RE_XREF_LABEL.search(line)
    if not m:
        return line
    return line[:m.start(2)] + label + line[m.end(2):]


def _by_target(lines: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in lines:
        t = _extract_xref_target(line)
        if t:
            out.setdefault(t, []).append(line)
    return out


def _sync_nav(run: _Run, module: str) -> None:
    nav = f"{module}/nav.adoc"
    if nav in run.errors or nav in run.recovered:
        return
    entry = run.manifest["files"].get(nav)
    managed = entry is not None
    up_path = entry.get("upstream_path", nav) if managed else nav
    if up_path not in run.tree:
        if os.path.exists(nav):
            print(f"WARNING     {module}/nav.adoc not found upstream")
        return
    up_nav = git_show(run.sha, up_path)
    if up_nav is None:
        run.errors.add(nav)
        print(f"ERROR       {nav} (cannot read {up_path} at {run.sha})")
        return
    # dry-run では、整合性の確認 (6.4.2) が復旧したスナップショットはメモリにだけある
    old_en = (run.snapshots[nav] if nav in run.snapshots
              else read_text(snapshot_path(nav))) if managed else None
    ja_text = read_text(nav)
    created = ja_text is None
    ja_lines = ja_text.rstrip("\n").split("\n") if ja_text else []
    ja_by_target = _by_target(ja_lines)
    old_by_target = _by_target(old_en.rstrip("\n").split("\n")) if old_en is not None else None
    ja_labels = _nav_labels_by_key(ja_lines)

    up_lines = up_nav.rstrip("\n").split("\n")
    up_labels = _nav_labels_by_key(up_lines)
    seen: dict[str, int] = {}
    new_lines: list[str | None] = []
    jobs: list[_Job] = []
    job_pos: list[tuple[int, str]] = []
    added = 0
    untranslated_labels = 0
    for i, line in enumerate(up_lines):
        t = _extract_xref_target(line)
        if t:
            k = seen.get(t, 0)
            seen[t] = k + 1
            ja_occ = ja_by_target.get(t, [])
            label = _xref_label(line)
            if k < len(ja_occ):
                changed = False
                if old_by_target is not None:
                    old_occ = old_by_target.get(t, [])
                    changed = k >= len(old_occ) or _xref_label(old_occ[k]) != label
                if not changed:
                    new_lines.append(_nav_line_with_ja_label(line, ja_occ[k]))
                    continue
            else:
                added += 1
            if label.strip():
                jobs.append(_Job(nav, f"{t}#{k}", _KIND_NAV,
                                 _build_new_file_prompt(label)))
                job_pos.append((len(new_lines), line))
                new_lines.append(None)
            else:
                new_lines.append(line)
        elif _RE_NAV_LABEL.match(line):
            key = _nav_label_key(up_lines, i)
            ja_label = ja_labels.get(key) if key in up_labels else None
            if ja_label is None:
                untranslated_labels += 1
                new_lines.append(line)
            else:
                new_lines.append(ja_label)
        else:
            new_lines.append(line)

    outs = run.translator.translate(jobs, single=True)
    failed = [job.block_id for job, out in zip(jobs, outs) if out is None]
    if failed:
        print(f"INCOMPLETE  {nav} ({_plural(len(failed), 'label', 'labels')} "
              "failed; nav.adoc left unchanged)")
        run.failed_blocks.extend((nav, f"nav: {bid}") for bid in failed)
        run.incomplete.add(nav)
        return
    for (pos, line), out in zip(job_pos, outs):
        label = _polish([out.strip().split("\n")[0]])[0][0]
        new_lines[pos] = _with_label(line, label)
    if untranslated_labels:
        print(f"  WARNING     {nav}  ({untranslated_labels} non-xref "
              "line(s) had no matching JA line and were left in EN)")
    removed = sum(max(0, len(occ) - seen.get(t, 0)) for t, occ in ja_by_target.items())
    text = "\n".join(new_lines) + "\n"
    changed = created or new_lines != ja_lines
    if not changed and managed:
        # 日本語は同じでも、管理対象のスナップショットが古いか、ブロックの状態が
        # 日本語と合わなければ (check が記録した欠けを手で戻した、など) 確定する。
        # 英語も状態も変わらなければ書かない
        result = finalize_file(
            run.manifest, nav, upstream_path=up_path, target_sha=run.sha,
            old_text=old_en, new_text=up_nav, ja_text=ja_text, now=_now(),
            skip_unchanged=True, dry_run=run.dry_run,
            checkpoint=lambda name, path: _checkpoint(name, path))
        if not result.unchanged:
            print(f"NAV SYNC    {nav}: manifest updated (Japanese unchanged)")
            run.stats["nav_updated"] += 1
        return
    # 作った nav.adoc と、マニフェストにない nav.adoc は、新規ページと同じく登録する
    # (登録しないと、check が NEW PAGE と報告し続ける)
    if not run.dry_run:
        _write_and_finalize(run, nav, text, upstream_path=up_path,
                            new_text=up_nav, pairs=None, new_page=not managed)
    if created:
        print(f"NAV SYNC    {nav}: created (new module)")
    elif not changed:
        print(f"NAV SYNC    {nav}: registered in the manifest")
    else:
        parts = []
        if added:
            parts.append(f"+{added} xref lines added")
        if removed:
            parts.append(f"-{removed} xref lines removed")
        if jobs and not parts:
            parts.append(f"{_plural(len(jobs), 'label', 'labels')} translated")
        if not parts:
            parts.append("reordered to match upstream")
        print(f"NAV SYNC    {nav}: {', '.join(parts)}")
    run.stats["nav_updated"] += 1


# ---------------------------------------------------------------------------
# アセットの同期 (7.4 ステップ 9a、9.11)
# ---------------------------------------------------------------------------

# CI (.github/workflows/main.yml) が main への push ごとに生成してコミットする
# 日本語版の PDF。upstream には存在しないが、同期で削除してはいけない。
_JA_GENERATED_ASSETS = frozenset({
    "modules/appendix/attachments/ocp-virt-cookbook_ja.pdf",
})


def _sync_module_assets(run: _Run, module: str) -> None:
    """モジュールの ``attachments/`` と ``images/`` を対象 SHA と比べて同期する。"""
    files = run.manifest["files"]
    # sync-init.py で登録した attachments/ の .adoc などは訳すファイルなので、
    # 英語で上書きも削除もしない
    managed = set(files) | {e.get("upstream_path", rel) for rel, e in files.items()}
    for sub in ("attachments", "images"):
        prefix = f"{module}/{sub}"
        # 範囲はファイルごとに比べる (images/x.png のように、ディレクトリの中の
        # ファイルだけを指定することもある)
        if not in_scope(prefix, run.scopes) and not any(
                scope.startswith(prefix + "/") for scope in run.scopes):
            continue
        up_files = sorted(p for p in run.tree
                          if p.startswith(prefix + "/") and in_scope(p, run.scopes)
                          and p not in managed)
        if os.path.islink(prefix) or _under_symlink(prefix):
            # リンク先 (リポジトリの外かもしれない) に書き込んだり、消したりしない
            print(f"WARNING     {prefix} is a symbolic link or under one; not synced")
            continue
        local: set[str] = set()
        if os.path.isdir(prefix):
            for root, _dirs, names in os.walk(prefix):
                for name in names:
                    path = os.path.join(root, name).replace(os.sep, "/")
                    if in_scope(path, run.scopes) and path not in managed:
                        local.add(path)
        label = "IMAGE SYNC" if sub == "images" else "ASSET SYNC"
        copied: list[str] = []
        updated: list[str] = []
        deleted: list[str] = []
        read_failed = False
        for path in up_files:
            if os.path.islink(path) or _under_symlink(path):
                # リンク先に書き込まない (リンク自体を upstream の内容で置き換えもしない)
                print(f"WARNING     {path} is a symbolic link or under one; not synced")
                continue
            data = git_show_binary(run.sha, path)
            if data is None:
                print(f"ERROR       {path} (cannot read at {run.sha}; not synced)")
                run.errors.add(path)
                read_failed = True
                continue
            if os.path.exists(path):
                with open(path, "rb") as fh:
                    if fh.read() == data:
                        continue
                updated.append(path)
            else:
                copied.append(path)
            if not run.dry_run:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as fh:
                    fh.write(data)
        if not read_failed:
            for path in sorted(local - set(up_files)):
                if os.path.normpath(path) in _JA_GENERATED_ASSETS or _under_symlink(path):
                    continue
                if not run.dry_run:
                    os.remove(path)
                deleted.append(path)
        for path in copied:
            print(f"{label}  {path}: copied from upstream")
        for path in updated:
            print(f"{label}  {path}: updated from upstream")
        for path in deleted:
            print(f"{label}  {path}: deleted (not in upstream)")
        count = len(copied) + len(updated) + len(deleted)
        run.stats["images" if sub == "images" else "attachments"] += count


# ---------------------------------------------------------------------------
# antora.yml の同期 (7.4 ステップ 10、9.14)
# ---------------------------------------------------------------------------

def _antora_nav_entries(text: str) -> list[str]:
    entries: list[str] = []
    in_nav = False
    for line in text.split("\n"):
        stripped = line.strip()
        if line.startswith("nav:"):        # 最上位のキーだけ (入れ子の nav は別のもの)
            in_nav = True
            continue
        if in_nav:
            if stripped.startswith("- "):
                entries.append(stripped[2:].strip())
            elif stripped:
                break
    return entries


_RE_ANTORA_NAV_KEY = re.compile(r"^nav:(.*)$")   # 最上位 (字下げなし) のキーだけ


def _antora_nav_is_block(text: str) -> bool:
    """``nav:`` がブロックの形のリスト (``nav:`` の後の行に ``- `` の項目) か。

    ``nav: [modules/m/nav.adoc]`` のようなインラインの形は読まない (同期しない)。
    ``nav:`` がなければ True。
    """
    for line in text.split("\n"):
        m = _RE_ANTORA_NAV_KEY.match(line)
        if m:
            value = m.group(1).strip()
            return value == "" or value.startswith("#")
    return True


def _antora_module(entry: str) -> str:
    parts = entry.split("/")
    return parts[1] if len(parts) > 1 else entry


def _sync_antora_yml(run: _Run) -> None:
    up_content = git_show(run.sha, "antora.yml") if "antora.yml" in run.tree else None
    if not up_content or not up_content.strip():
        print(f"WARNING     antora.yml not found or empty at {run.sha}; not synced")
        return
    ja_content = read_text("antora.yml")
    if ja_content is None:
        print("WARNING     antora.yml not found in the JA repository; not synced")
        return

    # 別の場所の英語に対応づけた nav.adoc (9.13) は、日本語のパスで載せる
    # (同期はその英語のパスに nav.adoc を作らないため)
    files = run.manifest["files"]
    nav_map = {e.get("upstream_path", rel): rel for rel, e in files.items()
               if _is_module_nav(rel) and e.get("upstream_path", rel) != rel
               and e.get("upstream_path", rel) not in files}
    up_nav = list(dict.fromkeys(nav_map.get(e, e) for e in _antora_nav_entries(up_content)))
    ja_nav = _antora_nav_entries(ja_content)
    if run.full_run:
        new_nav = list(up_nav)
    else:
        def covered(e: str) -> bool:
            module = _module_of(e)
            return module is not None and in_scope(module, run.scopes)
        new_nav = ([e for e in up_nav if covered(e) or e in ja_nav]
                   + [e for e in ja_nav if e not in up_nav and not covered(e)])

    has_nav = any(line.startswith("nav:") for line in ja_content.split("\n"))
    inline = [name for name, text in (("upstream", up_content), ("JA", ja_content))
              if not _antora_nav_is_block(text)]
    if not has_nav:
        print("WARNING     antora.yml has no nav: section; nav not synced")
    elif inline:
        # インラインの形を空のリストとして読むと、nav を消してしまう
        print(f"WARNING     antora.yml nav: is not a block list ({', '.join(inline)}); "
              "nav not synced")
    sync_nav = has_nav and not inline

    def upstream_line(key: str) -> str | None:
        # 最上位のキーだけを見る (asciidoc.attributes.version などの入れ子は別のもの)
        for ul in up_content.split("\n"):
            if ul.startswith(key):
                return ul
        return None

    new_lines: list[str] = []
    in_nav = False
    blanks: list[str] = []   # nav の中の空行 (項目の間なら捨て、nav の後なら残す)
    for line in ja_content.split("\n"):
        stripped = line.strip()
        if line.startswith("nav:") and sync_nav:
            in_nav = True
            new_lines.append("nav:")
            new_lines.extend(f"- {e}" for e in new_nav)
            continue
        if in_nav:
            # _antora_nav_entries と同じく、空行をはさんでも nav の項目として読む
            if stripped.startswith("- "):
                blanks = []
                continue
            if not stripped:
                blanks.append(line)
                continue
            in_nav = False
            new_lines.extend(blanks)
            blanks = []
        if line.startswith(("title:", "version:")):
            key = line.split(":", 1)[0] + ":"
            new_lines.append(upstream_line(key) or line)
            continue
        new_lines.append(line)
    new_lines.extend(blanks)
    new_text = "\n".join(new_lines)
    if not new_text.endswith("\n"):
        new_text += "\n"
    if new_text == ja_content:
        return
    if not run.dry_run:
        atomic_write_text("antora.yml", new_text)
    added = [e for e in new_nav if e not in ja_nav] if sync_nav else []
    removed = [e for e in ja_nav if e not in new_nav] if sync_nav else []
    for e in added:
        print(f"ANTORA      antora.yml: +1 module added ({_antora_module(e)})")
    for e in removed:
        print(f"ANTORA      antora.yml: -1 module removed ({_antora_module(e)})")
    if sync_nav and not added and not removed and new_nav != ja_nav:
        print("ANTORA      antora.yml: nav reordered to match upstream")
    if not added and not removed and (not sync_nav or new_nav == ja_nav):
        print("ANTORA      antora.yml: updated from upstream")
    run.antora_updated = True


# ---------------------------------------------------------------------------
# 既存翻訳の事後補正 (7.4 ステップ 11、9.20)
# ---------------------------------------------------------------------------

def _heading_glossary_issues(ja_text: str, en_text: str | None) -> list[tuple[int, str, str]]:
    """EN の見出しが用語集にあるのに、同じ位置の JA が用語集の訳語と異なるもの。

    見出しの数が EN と同じ場合だけ、位置で比べる。``(行番号, JA, 用語集の訳語)``。
    """
    if en_text is None:
        return []
    ja_heads = _headings(ja_text)
    en_heads = _headings(en_text)
    if len(ja_heads) != len(en_heads):
        return []
    issues = []
    for (line_no, ja_title, _), (_, en_title, _) in zip(ja_heads, en_heads):
        expected = _heading_glossary_lookup(en_title)
        if expected is not None and ja_title != expected:
            issues.append((line_no + 1, ja_title, expected))
    return issues


def _postfix_page(path: str, en_content: str | None) -> bool:
    """今回処理しなかったページの構文の補修 (9.20)。書き換えたら True。"""
    with open(path, encoding="utf-8") as fh:
        content = fh.read()
    blocks = parse_blocks(content)
    en_blocks = parse_blocks(en_content) if en_content is not None else []
    en_headers = [list(b.lines) for b in en_blocks if b.block_type == "section_header"]
    admon_plan = _admonition_case_plan(en_blocks, blocks) if en_blocks else {}
    headers_aligned = (
        sum(1 for b in blocks if b.block_type == "section_header") == len(en_headers)
    )
    new_contents: list[tuple[str, list[str]]] = []
    sources: list[int] = []
    header_idx = 0
    levels_fixed = False
    for bi, block in enumerate(blocks):
        original = list(block.lines)
        btype = block.block_type
        lines = original
        if btype in ("admonition_inline", "prose"):
            if btype == "admonition_inline":
                lines = _ensure_admonition_prefix(original, list(original))
            else:
                restored = _fix_translated_admonition(original)
                if restored is not None:
                    lines, btype = restored, "admonition_inline"
            kw = admon_plan.get(bi)
            if kw is not None and lines:
                lines = _set_admonition_keyword(lines, kw)
                btype = "admonition_inline" if kw.isupper() else "prose"
        elif btype == "section_header":
            if headers_aligned and header_idx < len(en_headers):
                lines = _ensure_heading_level(en_headers[header_idx], original)
                levels_fixed = levels_fixed or lines != original
            header_idx += 1
        new_contents.append((btype, lines))
        sources.append(bi)
    if en_headers:
        remove = _dedup_section_indices(new_contents, en_blocks)
        if remove:
            new_contents = [e for i, e in enumerate(new_contents) if i not in remove]
            sources = [s for i, s in enumerate(sources) if i not in remove]
    before = [(b.block_type, list(b.lines)) for b in blocks]
    if new_contents == before:
        return False
    corrected = sum(
        1 for i, e in zip(sources, new_contents) if before[i] != e
    ) + (len(blocks) - len(new_contents))
    ja_gaps = _block_gaps(blocks)
    text = _reconstruct_file(new_contents, [ja_gaps[s] for s in sources])
    text, added, unsure = _guard_setext_titles(text, en_content)
    atomic_write_text(path, text)
    print(f"POSTFIX     {path} ({_plural(corrected, 'block', 'blocks')} corrected)")
    if levels_fixed:
        print(f"HEADFIX     {path}: heading levels enforced to match EN")
    for n in unsure:
        print(f"WARNING     {path}:{n} (this line may be read as a heading; "
              "the English page has a heading of the same shape and its code "
              f"blocks could not be matched, so {SETEXT_GUARD_ATTR} was not "
              "added. Check it by hand)")
    for n in added:
        print(f"SETEXT      {path}:{n} ({SETEXT_GUARD_ATTR} added so that "
              "the line above the code block is not read as a heading)")
    return True


def _finalized_in_run(run: _Run) -> set[str]:
    """この実行 (中断する前の起動を含む) で書いて確定したファイル。"""
    return run.done | {rel for rel, rec in run.files.items()
                       if isinstance(rec, dict) and rec.get("stage") == "finalized"}


def _postfix_and_report(run: _Run) -> None:
    # 中断する前の起動で確定したファイルも、ステップ 5・8 で書いたファイルとして扱う
    # (中断しなかった場合と同じ結果にするため)
    written = _finalized_in_run(run)
    skip = written | run.recovered | run.incomplete | run.held | run.errors
    pages = sorted(p for p in _ja_page_files() if in_scope(p, run.scopes))
    issues = 0
    for path in pages:
        en = read_text(snapshot_path(path))
        # マニフェストにないページ (UNTRACKED の手訳など) は書き換えない
        if path not in skip and path in run.manifest["files"]:
            _postfix_page(path, en)
        if path in run.incomplete or path in run.held or path in run.errors:
            continue
        ja = read_text(path)
        for line, found, expected in _heading_glossary_issues(ja or "", en):
            issues += 1
            print(f"TERMCHECK   {path}:{line} 「{found}」→ {expected} (heading)")
    processed = sorted(p for p in written if p.endswith(".adoc") and os.path.exists(p)
                       and not _is_module_nav(p))
    if run.formatted:
        print(f"FORMATTED   {_plural(len(run.formatted), 'file', 'files')} "
              "(fullwidth parens, JA/Latin spacing, link: macro)")
    _report_term_issues(processed)
    if issues:
        print(f"TERMCHECK   {issues} heading(s) differ from the heading glossary; "
              "fix them by hand if needed")


_RE_JA_ADMONITION_PREFIX = re.compile(
    r"^(" + "|".join(re.escape(k) for k in _TRANSLATED_ADMONITION_MAP) + r"):\s"
)


def _fix_translated_admonition(lines: list[str]) -> list[str] | None:
    """prose ブロックの先頭が日本語アドモニションの場合、英語に復元する。

    修正があれば新しい行リストを返す。なければ None。
    """
    if not lines:
        return None
    m = _RE_JA_ADMONITION_PREFIX.match(lines[0])
    if not m:
        return None
    ja_kw = m.group(1)
    en_kw = _TRANSLATED_ADMONITION_MAP.get(ja_kw)
    if not en_kw:
        return None
    rest = lines[0][m.end():]
    return [f"{en_kw}: {rest}"] + lines[1:]


_RE_CALLOUT = re.compile(r"\s<(\d+)>$")


_RE_XREF_LABEL = re.compile(r"(xref:[^\[]+\[)([^\]]*)(\])")
_RE_NAV_MARKER = re.compile(r"^\s*([*.]*)")
# 訳した表示を持つ、xref でない nav の行 (リスト項目とブロックタイトル)
_RE_NAV_LABEL = re.compile(r"^\s*(\*+\s+|\.(?!\.)\S)")


def _nav_line_with_ja_label(up_line: str, ja_line: str) -> str:
    """EN の nav の xref 行に、JA の行の表示名 (``[]`` の中) を入れる。"""
    um = _RE_XREF_LABEL.search(up_line)
    jm = _RE_XREF_LABEL.search(ja_line)
    if not um or not jm:
        return ja_line
    return up_line[:um.start(2)] + jm.group(2) + up_line[um.end(2):]


def _nav_label_key(lines: list[str], i: int) -> tuple[str, str] | None:
    """xref でない nav の行を、JA の行と対応させるための手がかり。

    行頭の記号 (``*`` や ``.``) と、その後の最初の xref の参照先の組。
    後ろに xref がなければ None。
    """
    for line in lines[i + 1:]:
        t = _extract_xref_target(line)
        if t:
            return _RE_NAV_MARKER.match(lines[i]).group(1), t
    return None


def _nav_labels_by_key(lines: list[str]) -> dict[tuple[str, str], str]:
    """xref でない見出しの行を ``_nav_label_key`` ごとに返す (重複する手がかりは除く)。"""
    found: dict[tuple[str, str], list[str]] = {}
    for i, line in enumerate(lines):
        if _RE_NAV_LABEL.match(line) and not _extract_xref_target(line):
            key = _nav_label_key(lines, i)
            if key is not None:
                found.setdefault(key, []).append(line)
    return {k: v[0] for k, v in found.items() if len(v) == 1}


# ---------------------------------------------------------------------------
# antora.yml sync  (step 9)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# antora-playbook.yml sync  (step 9a)
# ---------------------------------------------------------------------------


def _sync_antora_playbook_yml(
    upstream_ref: str,
    stats: dict,
    dry_run: bool,
) -> None:
    """対象版の antora-playbook.yml をもとに、JA 固有のフィールドだけを保って同期する (9.14.1)。

    ``upstream_ref`` は固定した対象 SHA。書き換えたら ``stats["playbook_updated"]``。
    """
    up_content = git_show(upstream_ref, "antora-playbook.yml")
    if not up_content:
        print("WARNING     antora-playbook.yml not found upstream; not synced")
        return

    ja_name: str | None = None
    if os.path.exists("antora.yml"):
        with open("antora.yml", encoding="utf-8") as fh:
            for raw_line in fh:
                if raw_line.strip().startswith("name:"):
                    ja_name = raw_line.strip().split(":", 1)[1].strip()
                    break
    if not ja_name:
        print("WARNING     cannot read name from antora.yml; "
              "antora-playbook.yml not synced")
        return

    lines = up_content.rstrip("\n").split("\n")
    result: list[str] = []
    build_date_found = False

    in_asciidoc = False
    in_attrs = False
    attrs_key_indent = 0     # ``attributes:`` の行の字下げ
    child_indent: int | None = None  # 属性の行の字下げ (最初の子で決める)
    attr_indent = "    "
    last_attr_idx = -1       # attributes の最後の行 (子がなければ attributes: の行)

    def close_attrs() -> None:
        """attributes の終わりで、build-date がなければ最後の属性の後に足す。"""
        nonlocal build_date_found, in_attrs
        if in_attrs and not build_date_found:
            result.insert(last_attr_idx + 1, f"{attr_indent}build-date: '@'")
            build_date_found = True
        in_attrs = False

    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip()) if stripped else -1

        if stripped.startswith("start_page:") and "::" in stripped:
            comp = stripped.split(":", 1)[1].strip().split("::")[0]
            if comp != ja_name:
                line = line.replace(f"{comp}::", f"{ja_name}::")

        result.append(line)

        if not stripped or stripped.startswith("#"):
            continue
        if indent == 0:
            close_attrs()
            in_asciidoc = stripped.startswith("asciidoc:")
            continue
        if in_attrs and indent <= attrs_key_indent:
            # asciidoc の下の、attributes と同じ階層のキー (extensions: など)
            close_attrs()
        if in_asciidoc and not in_attrs and stripped.split("#", 1)[0].strip() == "attributes:":
            in_attrs = True
            attrs_key_indent = indent
            child_indent = None
            attr_indent = " " * (indent + 2)
            last_attr_idx = len(result) - 1
            continue

        if in_attrs:
            if child_indent is None:
                child_indent = indent
                attr_indent = " " * indent
            last_attr_idx = len(result) - 1
            if indent == child_indent and stripped.startswith("build-date:"):
                if stripped != "build-date: '@'":
                    result[-1] = f"{attr_indent}build-date: '@'"
                build_date_found = True

    close_attrs()
    if not build_date_found:
        print("WARNING     antora-playbook.yml has no asciidoc.attributes section "
              "upstream; build-date was not added")

    new_content = "\n".join(result)
    if not new_content.endswith("\n"):
        new_content += "\n"

    current = ""
    if os.path.exists("antora-playbook.yml"):
        with open("antora-playbook.yml", encoding="utf-8") as fh:
            current = fh.read()

    if new_content != current:
        if not dry_run:
            atomic_write_text("antora-playbook.yml", new_content)
        print("PLAYBOOK    antora-playbook.yml: updated from upstream")
        stats["playbook_updated"] = True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _valid_pair(pair) -> bool:
    """プログレスファイルの組 ``[旧インデックス, 新インデックス, unchanged | edited]`` か。"""
    return (isinstance(pair, list) and len(pair) == 3
            and all(isinstance(i, int) and not isinstance(i, bool) and i >= 0
                    for i in pair[:2])
            and pair[2] in ("unchanged", "edited"))


def _load_resume_progress() -> dict:
    """``--resume`` のプログレスファイルを読む (7.4「エラー処理」)。"""
    try:
        data = load_progress()
    except ProgressError as e:
        _error(str(e))
    if not data:
        _error("Progress file not found. The previous run may have completed successfully.")
    if (any(k in data for k in _LEGACY_PROGRESS_KEYS)
            and ("target_sha" not in data or "files" not in data)):
        _error("the progress file was written by the previous tool version. "
               "Finish that run with the previous version, or delete "
               f"{PROGRESS_PATH} to start over.")
    checks = (("branch", str), ("target_sha", str), ("paths", list),
              ("full_run", bool), ("files", dict))
    for key, kind in checks:
        if not isinstance(data.get(key), kind):
            _error(f"{PROGRESS_PATH}: '{key}' is missing or invalid")
    if not isinstance(data.setdefault("cache", {}), dict):
        _error(f"{PROGRESS_PATH}: 'cache' is invalid")
    # ファイルごとの記録も、ブランチを切り替える前に確かめる (復旧が途中で落ちないように)
    for rel, rec in data["files"].items():
        where = f"{PROGRESS_PATH}: files['{rel}']"
        if not isinstance(rec, dict):
            _error(f"{where} is not a record")
        if rec.get("stage") not in ("pending", "writing", "finalized"):
            _error(f"{where}: 'stage' is missing or invalid")
        if rec["stage"] != "writing":
            continue
        for key, ok in (("output_hash", lambda v: isinstance(v, str)),
                        ("finalize_time", lambda v: isinstance(v, str)),
                        ("upstream_path", lambda v: isinstance(v, str)),
                        ("pairs", lambda v: v is None or (
                            isinstance(v, list) and all(_valid_pair(p) for p in v))),
                        ("failed_ids", lambda v: isinstance(v, list)
                         and all(isinstance(i, str) for i in v))):
            if key not in rec or not ok(rec[key]):
                _error(f"{where}: '{key}' is missing or invalid")
    return data


def _print_summary(run: _Run) -> None:
    items = (
        ("new_files", "new file translated", "new files translated"),
        ("files_updated", "file updated", "files updated"),
        ("files_incomplete", "file incomplete", "files incomplete"),
        ("files_on_hold", "file on hold", "files on hold"),
        ("blocks_translated", "block translated", "blocks translated"),
        ("code_comments", "code block comments translated", "code block comments translated"),
        ("blocks_removed", "block removed", "blocks removed"),
        ("blocks_kept", "block kept", "blocks kept"),
        ("images", "images copied", "images copied"),
        ("attachments", "attachments updated", "attachments updated"),
        ("nav_updated", "nav files updated", "nav files updated"),
    )
    run.stats["files_incomplete"] = len(run.incomplete)
    run.stats["files_on_hold"] = len(run.held)
    parts = [_plural(run.stats[key], one, many) for key, one, many in items if run.stats[key]]
    if run.antora_updated:
        parts.append("antora.yml updated")
    if run.playbook_updated:
        parts.append("playbook updated")
    if parts:
        print()
        print(", ".join(parts))


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="翻訳対象のファイルまたはディレクトリ (省略時: 全管理対象ファイル)",
    )
    parser.add_argument(
        "--upstream-ref",
        default=None,
        help="翻訳する upstream の版 (ref またはコミット SHA。デフォルト: "
        "upstream/main)。開始時に完全な SHA に固定する",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="翻訳対象のブロックを API で翻訳するが、ファイルへの書き込み・"
        "ブランチ作成・マークを行わない。訳文は表示せず、処理したブロック ID "
        "だけを表示する (API の料金はかかる)",
    )
    parser.add_argument(
        "--model",
        default=None,
        help=f"Gemini モデル (デフォルト: {_DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--thinking-level",
        choices=["low", "medium", "high", "none"],
        default=None,
        help="Gemini の thinking level (デフォルト: "
        f"{_DEFAULT_THINKING_LEVEL})。none で thinkingConfig を送らない "
        "(thinking level に対応していないモデル用)",
    )
    parser.add_argument(
        "--branch",
        default=None,
        help="作成するブランチ名 (デフォルト: translate/YYYY-MM-DD)",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="中断した翻訳を再開する。記録したブランチに切り替え、記録した版と"
        "範囲で続行する",
    )
    args = parser.parse_args()
    if args.resume and args.branch:
        parser.error("--resume cannot be used with --branch "
                     "(the run continues on the recorded branch)")
    if args.resume and args.dry_run:
        parser.error("--resume cannot be used with --dry-run")

    global _thinking_level
    api_key, _ = _validate_gemini(None)
    dry_run = args.dry_run

    # ---- 1. 起動 ----
    progress: dict
    branch: str | None = None
    try:
        if args.resume:
            progress = _load_resume_progress()
            sha = progress["target_sha"]
            scopes = progress["paths"]
            full_run = progress["full_run"]
            requested_sha = sha
            if args.upstream_ref is not None:
                requested_sha = git_resolve_commit(args.upstream_ref)
            requested_paths = [repo_relative(p) for p in args.paths] or scopes
            if requested_sha != sha or requested_paths != scopes:
                _error(f"--resume continues the recorded run ({sha}, "
                       f"{' '.join(scopes)}). Do not pass different paths or "
                       "--upstream-ref.")
            branch = progress["branch"]
            if not git_branch_exists(branch):
                _error(f"Branch '{branch}' not found. Run without --resume to "
                       "start a new translation.")
            if git_current_branch() != branch:
                # 関係のない未コミットの変更を翻訳ブランチに持ち込まない
                # (プログレスファイルは .gitignore の対象で、切り替えても残る)
                if not git_status_clean(ignore=(PROGRESS_PATH,)):
                    _error(f"Working directory has uncommitted changes. Commit or "
                           f"stash them before --resume switches to '{branch}'.")
                git_switch(branch)
            finalized = sum(1 for r in progress["files"].values()
                            if isinstance(r, dict) and r.get("stage") == "finalized")
            print(f"RESUME      Resuming on branch '{branch}' "
                  f"({_plural(finalized, 'file', 'files')} already finalized)")
            model = progress.get("model") or _DEFAULT_MODEL
            thinking = progress.get("thinking_level") or _DEFAULT_THINKING_LEVEL
            if args.model and args.model != model:
                print(f"NOTE        model {args.model} is used instead of the "
                      f"recorded {model}; cached results are not reused")
                model = args.model
            if args.thinking_level and args.thinking_level != thinking:
                print(f"NOTE        thinking level {args.thinking_level} is used "
                      f"instead of the recorded {thinking}; cached results are "
                      "not reused")
                thinking = args.thinking_level
            progress["model"], progress["thinking_level"] = model, thinking
        else:
            if not dry_run and not git_status_clean():
                _error("Working directory has uncommitted changes. Commit or "
                       "stash them first.")
            if not os.path.exists(MANIFEST_PATH):
                _error("manifest.json not found. Run sync-init.py first.")
            model = args.model or _DEFAULT_MODEL
            thinking = args.thinking_level or _DEFAULT_THINKING_LEVEL
            scopes = [repo_relative(p) for p in args.paths] or ["modules"]
            full_run = not args.paths
            # 対象版の固定 (ステップ 3)。fetch はブランチを作る前に行い、
            # 範囲の誤り (新規モジュールの中のページだけの指定) でブランチを
            # 作らずに終わるようにする
            if not git_remote_exists("upstream"):
                _error("remote 'upstream' not found. Run: git remote add upstream "
                       "https://github.com/RedHatQuickCourses/ocp-virt-cookbook.git")
            git_fetch("upstream")
            ref = args.upstream_ref or "upstream/main"
            sha = git_resolve_commit(ref)
            progress = {"model": model, "thinking_level": thinking, "target_sha": sha,
                        "paths": scopes, "full_run": full_run, "files": {}, "cache": {},
                        "started_at": _now()}
    except GitError as e:
        _error(str(e))
    _thinking_level = None if thinking == "none" else thinking
    gemini_info = (api_key, model)

    try:
        tree = set(git_ls_tree_checked(sha))
    except GitError as e:
        _error(f"cannot list files at {sha} ({e})")

    up_modules = {m for p in tree if (m := _module_of(p))}
    local_modules = {
        f"modules/{d}" for d in (os.listdir("modules") if os.path.isdir("modules") else [])
        if os.path.isdir(os.path.join("modules", d))
    }
    new_modules = sorted(up_modules - local_modules)
    for module in new_modules:
        if in_scope(module, scopes):
            continue        # ほかの範囲がモジュール全体を含む
        for scope in scopes:
            if scope.startswith(module + "/"):
                _error(f"{module} is a new module; pass {module} to create it")

    # ---- 2. ブランチの作成 ----
    if not args.resume and not dry_run:
        try:
            branch = args.branch or f"translate/{datetime.date.today().isoformat()}"
            if git_branch_exists(branch):
                _error(f"Branch '{branch}' already exists. Use --resume to "
                       "continue, or --branch to specify a different name.")
            start = git_current_branch()
            git_switch_create_branch(branch, start)
        except GitError as e:
            _error(str(e))
        print(f"BRANCH      Created branch '{branch}' from {start}")
    progress["branch"] = branch
    if args.resume:
        print(f"TARGET      {sha} (recorded)")
        try:
            head = git_resolve_commit("upstream/main")
        except GitError:
            head = None
        if head and head != sha:
            print(f"NOTE        upstream/main is now {head[:12]}; this run "
                  f"continues with {sha[:12]}")
    else:
        print(f"TARGET      {args.upstream_ref or 'upstream/main'} = {sha}")
    if not dry_run:
        save_progress(progress)
        signal.signal(signal.SIGINT, _sigint_handler)

    # マニフェストはブランチの切り替えが済んでから読む
    if not os.path.exists(MANIFEST_PATH):
        _error("manifest.json not found. Run sync-init.py first.")
    try:
        raw_manifest = load_manifest_checked(MANIFEST_PATH)
        migrated = raw_manifest.get("version") == 1
        manifest = migrate_v1(raw_manifest)
    except (ManifestError, MigrationError) as e:
        _error(str(e))
    files = manifest["files"]

    # マニフェストとスナップショットの整合性 (6.4.2)
    in_scope_managed = select_targets(files, scopes)
    existing = [rel for rel in in_scope_managed
                if files[rel].get("upstream_path", rel) in tree]
    consistency = verify_snapshots(manifest, existing, git_show, write=not dry_run)
    for message in consistency.messages:
        print(message)
    if consistency.errors:
        for message in consistency.errors:
            print(f"Error: {message}", file=sys.stderr)
        sys.exit(1)
    snapshots = dict(consistency.snapshots)
    if migrated and not dry_run:
        # 移行した version 2 を、ほかの書き込み (削除するページのスナップショットの
        # 削除など) の前に保存する。version 1 のままで中断すると、再開時の移行が
        # 消えたスナップショットを確かめられずに失敗するため (6.4.1)
        save_manifest(manifest)
        print("NOTE        manifest.json migrated to version 2")

    run = _Run(dry_run=dry_run, progress=progress, manifest=manifest, sha=sha,
               tree=tree, scopes=scopes, full_run=full_run)
    run.snapshots = snapshots
    run.translator = _Translator(gemini_info, sha, progress["cache"], run.save)

    # ---- 3a. 中断した書き込みの復旧 ----
    if args.resume:
        _recover(run)
        for rel in run.recovered:
            if rel in files:
                snapshots[rel] = read_text(snapshot_path(rel))
        # 復旧で登録を取り消した新規ページ (9.16) は、新規ページとして処理し直す
        in_scope_managed = [rel for rel in in_scope_managed if rel in files]
        existing = [rel for rel in existing if rel in files]

    # ---- 4. インライン check (監査の結果だけを書く) ----
    analyses: dict[str, tuple[FileAnalysis, str, str, str | None]] = {}
    audit_changes = 0
    files_with_changes = 0
    for rel in existing:
        if rel in run.errors:
            continue
        entry = files[rel]
        snapshot = snapshots.get(rel)
        if snapshot is None:
            print(f"ERROR       {rel} (snapshot not found)")
            run.errors.add(rel)
            continue
        upstream_path = entry.get("upstream_path", rel)
        upstream = git_show(sha, upstream_path)
        if upstream is None:
            _error(f"cannot read {upstream_path} at {sha}")
        ja = read_text(rel)
        if ja is None and not _is_module_nav(rel):
            # 英語の変化の有無によらず報告する (監査も更新もできない)
            print(f"ERROR       {rel} (JA file not found)")
            run.errors.add(rel)
            continue
        fa = analyze_file(rel, entry, snapshot, upstream, ja)
        if not dry_run and not fa.duplicates:
            audit_changes += write_audit(entry, fa)
        analyses[rel] = (fa, snapshot, upstream, ja)
        if fa.lines or fa.notes():
            files_with_changes += 1
            # sync-check.py と同じ表示 (この実行で反映するものと、監査で
            # 見つけた訳の欠けの記録)
            for text in fa.report():
                print(text)
    if audit_changes and not dry_run:
        save_manifest(manifest)

    managed_upstream = {e.get("upstream_path", rel) for rel, e in files.items()}
    # 別の英語に対応づけた管理対象のページで、その英語が消え、日本語のパスに英語が
    # 現れたもの (upstream で対応づけた英語をそのパスへ移した、など)。消しも新規ページ
    # にもせず、対応づけを直すよう求める
    collisions = sorted(
        rel for rel in in_scope_managed
        if files[rel].get("upstream_path", rel) != rel
        and files[rel].get("upstream_path", rel) not in tree and rel in tree)
    for rel in collisions:
        run.held.add(rel)
        print(f"HOLD        {rel} (mapped to {files[rel]['upstream_path']}, which was "
              f"removed upstream, and {rel} now exists upstream; register it again "
              f"with sync-init.py --force {rel})")
    new_pages: list[str] = []
    for path in sorted(tree):
        if (not is_sync_target(path) or _is_module_nav(path)
                or path in managed_upstream or not in_scope(path, scopes)
                or path in run.errors or path in collisions):
            continue
        if os.path.exists(path):
            print(f"UNTRACKED   {path} (JA exists; register it with sync-init.py)")
            continue
        new_pages.append(path)
    print(f"CHECKED     {_plural(files_with_changes, 'file', 'files')} with changes, "
          f"{_plural(len(new_pages), 'new page', 'new pages')}")
    print()

    # ---- 5. upstream 新規ページ・モジュール ----
    # ここから先は書き込む。中断したら、再開で (残りの差分がなくても) 事後補正
    # (ステップ 11) を行えるように記録する (アセットや antora.yml だけの変更もある)
    postfix_pending = bool(args.resume and progress.get("postfix_pending"))
    if not dry_run:
        progress["postfix_pending"] = True
        run.save()
    created_modules = [m for m in new_modules if in_scope(m, scopes)]
    if not dry_run:
        for module in created_modules:
            for sub in ("pages", "attachments", "images"):
                os.makedirs(os.path.join(module, sub), exist_ok=True)
    for path in new_pages:
        _translate_new_page(run, path)

    # ---- 6. upstream で削除されたページ・モジュール ----
    # 別の場所の英語に対応づけた (upstream_path が異なる) 管理対象のページで、
    # 英語が残るものがあるモジュールは、モジュールごとは削除しない
    surviving = {_module_of(rel) for rel, e in files.items()
                 if e.get("upstream_path", rel) in tree}
    deleted_modules = sorted(
        m for m in local_modules - up_modules - surviving
        if in_scope(m, scopes)
        and not (_only_generated_assets(m) and not any(k.startswith(m + "/") for k in files)))
    # upstream にモジュールが残るなら、upstream で消えた nav.adoc も JA では残す (9.13)。
    # モジュールのディレクトリを消した後で中断した場合は、ここでエントリを片付ける
    deleted_pages = [rel for rel in in_scope_managed
                     if files[rel].get("upstream_path", rel) not in tree
                     and _module_of(rel) not in deleted_modules
                     and not (_is_module_nav(rel) and _module_of(rel) in up_modules)
                     and rel not in collisions]
    ja_only = sorted(
        p for p in _ja_page_files()
        if p not in tree and p not in files and in_scope(p, scopes)
        and _module_of(p) not in deleted_modules
    )
    deletions = _delete_pages(run, deleted_pages, ja_only, deleted_modules)

    # ---- 7-8. 既存ページの更新 ----
    targets: list[str] = []
    for rel, (fa, snapshot, upstream, ja) in analyses.items():
        if (_is_module_nav(rel) or rel in run.recovered or rel in run.errors
                or rel not in files):
            continue
        needs = snapshot != upstream or any(
            fa.states.get(p.old, SYNCED) != SYNCED for p in fa.comp.pairs)
        if needs:
            targets.append(rel)
        elif run.files.get(rel, {}).get("stage") == "finalized":
            print(f"SKIP        {rel} (already finalized)")
    for rel in targets:
        fa, snapshot, upstream, ja = analyses[rel]
        _process_page(run, rel, fa, snapshot, upstream, ja)

    # ---- 9. nav.adoc ----
    # 別の場所の英語に対応づけた管理対象の nav.adoc は、日本語のモジュールが
    # upstream になくても同期する。対応づけた英語の nav.adoc は、同じパスの日本語の
    # nav.adoc を管理していなければ、もう一度作って登録しない (新規ページの
    # managed_upstream と同じ)
    mapped_navs = {e.get("upstream_path", rel) for rel, e in files.items()
                   if _is_module_nav(rel) and e.get("upstream_path", rel) != rel}
    nav_modules = sorted(
        {m for m in up_modules
         if in_scope(f"{m}/nav.adoc", scopes)
         and (os.path.isdir(m) or m in created_modules)
         and (f"{m}/nav.adoc" in files or f"{m}/nav.adoc" not in mapped_navs)}
        | {m for rel in in_scope_managed
           if _is_module_nav(rel) and rel in files
           and os.path.isdir(m := _module_of(rel))}
    )
    asset_modules = sorted(m for m in up_modules if os.path.isdir(m) or m in created_modules)
    for module in nav_modules:
        _sync_nav(run, module)

    # ---- 9a. アセット ----
    for module in asset_modules:
        _sync_module_assets(run, module)

    # ---- 10. antora.yml / 10a. antora-playbook.yml ----
    _sync_antora_yml(run)
    if full_run:
        playbook_stats: dict = {}
        _sync_antora_playbook_yml(sha, playbook_stats, dry_run)
        run.playbook_updated = bool(playbook_stats.get("playbook_updated"))

    # 再開時は、前の起動が書き込みを始めていれば (postfix_pending)、事後補正
    # (ステップ 11) を終える前に中断したかもしれないため、ステップ 11 を行う
    has_work = bool(
        targets or new_pages or deletions or run.recovered
        or run.stats["nav_updated"] or run.stats["images"] or run.stats["attachments"]
        or run.antora_updated or run.playbook_updated or _finalized_in_run(run)
        or postfix_pending
    )
    if not has_work and not run.problems():
        print("No changes found. Nothing to translate.")
        if not dry_run:
            delete_progress()
        return

    # ---- 11. 既存翻訳の事後補正と、残った用語の問題 ----
    if not dry_run:
        _postfix_and_report(run)

    # ---- 12-13. 終わり方 ----
    if run.failed_blocks:
        print(f"\nFailed blocks ({len(run.failed_blocks)}):")
        for path, bid in run.failed_blocks:
            print(f"  {path}: {bid}")
    _print_summary(run)
    if run.problems():
        if run.incomplete:
            print(f"{_plural(len(run.incomplete), 'file', 'files')} incomplete. "
                  "Successful translations are saved; rerun with --resume to "
                  "retry the failed blocks.")
        if run.held:
            print(f"{_plural(len(run.held), 'file', 'files')} on hold. Resolve "
                  "the reported blocks by hand, then rerun with --resume.")
        if run.errors:
            print(f"{_plural(len(run.errors), 'error', 'errors')}: "
                  f"{', '.join(sorted(run.errors))}. Fix them, then rerun with --resume.")
        new_failed = {p for p, _ in run.failed_blocks} - run.incomplete
        if new_failed:
            print("Failed blocks of new pages were written in English and "
                  "registered as untranslated; rerun with --resume to translate them.")
    elif not dry_run:
        delete_progress()
    if not dry_run:
        print()
        print("Review your changes:")
        print("  git diff")
        print("  git diff --stat")
        print("When satisfied, commit and push manually.")
    if run.problems():
        sys.exit(1)


if __name__ == "__main__":
    main()
