#!/usr/bin/env python3
"""AI による自動翻訳スクリプト。

sync-check.py で検知された outdated / new ブロックを Gemini API で自動翻訳し、
日本語ファイルに直接適用する。翻訳作業は現在のブランチから作成した新規ローカル
ブランチ上で行い、人間がレビューできる状態で停止する (git add / git commit /
git push は行わない)。

使い方:
  # 全管理対象ファイルの outdated/new ブロックを翻訳
  # (デフォルト: モデル gemini-4-hydrogen、thinking level low)
  python3 tools/translation/sync-translate.py

  # モデルを指定
  python3 tools/translation/sync-translate.py --model gemini-4-neon

  # thinking level を指定 (none で thinkingConfig を送らない)
  python3 tools/translation/sync-translate.py --thinking-level none

  # dry-run (翻訳対象のブロックを API で翻訳するが、ファイルには書き込まず、ブランチも作成しない。訳文は表示されず、ブロック ID だけが表示される)
  python3 tools/translation/sync-translate.py --dry-run

  # ブランチ名を指定
  python3 tools/translation/sync-translate.py --branch translate/2026-08-12

  # 中断した翻訳を再開
  python3 tools/translation/sync-translate.py --resume
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import json
import os
import re
import signal
import glob
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request

sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

from _lib.anchor_matching import (
    classify_unmatched_en_blocks,
    extract_fingerprint,
    match_blocks,
    split_absorbed_blocks,
)
from _lib.block_parser import (
    Block,
    compute_block_hash,
    generate_block_ids,
    parse_blocks,
)
from _lib.git_utils import (
    git_branch_exists,
    git_current_branch,
    git_fetch,
    git_ls_tree,
    git_rev_parse,
    git_show,
    git_show_binary,
    git_remote_exists,
    git_status_clean,
    git_switch_create_branch,
)
from _lib.coverage import (
    audit_file_entry,
    audit_stale_blocks,
    find_missing_block_ids,
    stale_refs,
)
from _lib.formatting import format_paths
from _lib.terms import _scan_comment, find_issues, fix_paths
from _lib.manifest import (
    MANIFEST_PATH,
    add_file_entry,
    get_file_entry,
    load_manifest,
    remove_block_entry,
    remove_file_entry,
    save_manifest,
    update_block_status,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ORIGINALS_DIR = "tools/translation/originals"
UPSTREAM_REF = "upstream/main"
PROGRESS_FILE = "tools/translation/.translate-progress.json"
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
# Progress file for --resume
# ---------------------------------------------------------------------------

_interrupted = False


def _sigint_handler(signum, frame):
    global _interrupted
    _interrupted = True
    print("\n\nInterrupted. To resume later:\n"
          "  python3 tools/translation/sync-translate.py --resume\n",
          file=sys.stderr, flush=True)
    sys.exit(130)


def _load_progress() -> dict:
    if os.path.exists(PROGRESS_FILE):
        with open(PROGRESS_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def _save_progress(progress: dict) -> None:
    with open(PROGRESS_FILE, "w", encoding="utf-8") as fh:
        json.dump(progress, fh, ensure_ascii=False, indent=2)


def _init_progress(branch: str, model: str) -> dict:
    progress = {
        "branch": branch,
        "model": model,
        "started_at": datetime.datetime.now().isoformat(),
        "sync_check_done": False,
        "completed_files": [],
        "completed_nav": [],
        "completed_modules": [],
        "completed_assets": [],
    }
    _save_progress(progress)
    return progress


def _delete_progress() -> None:
    if os.path.exists(PROGRESS_FILE):
        os.remove(PROGRESS_FILE)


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
    """Thread-safe rate limit state from Gemini response headers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.rpm_limit: int = 0
        self.tpm_limit: int = 0
        self.remaining_rpm: int = 0
        self.remaining_tpm: int = 0
        self.request_count: int = 0
        self.batch_size: int = 5  # default until first response

    def update_from_headers(self, headers: dict[str, str]) -> None:
        with self._lock:
            for key, val in headers.items():
                lk = key.lower()
                if lk == "x-ratelimit-limit-requests":
                    self.rpm_limit = int(val)
                elif lk == "x-ratelimit-limit-tokens":
                    self.tpm_limit = int(val)
                elif lk == "x-ratelimit-remaining-requests":
                    self.remaining_rpm = int(val)
                elif lk == "x-ratelimit-remaining-tokens":
                    self.remaining_tpm = int(val)
            self.request_count += 1
            if self.rpm_limit and self.tpm_limit and self.request_count == 1:
                self.batch_size = max(1, min(
                    self.rpm_limit // 2,
                    self.tpm_limit // 4000,
                    15,
                ))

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


def _call_ai(
    gemini_info: tuple[str, str], prompt: str
) -> str | None:
    """Call Gemini REST API with timeout and retries.

    Returns translated text, or ``None`` on failure.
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

    for attempt in range(3):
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
                data = json.loads(resp.read().decode("utf-8"))
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text")
                )
                if _rate_state.request_count % 10 == 0:
                    status = _rate_state.status_line()
                    if status:
                        print(f"RATE LIMIT  {status}", flush=True)
                return text
        except urllib.error.HTTPError as exc:
            code = exc.code
            if code == 429:
                consecutive_429 += 1
                retry_after = exc.headers.get("Retry-After")
                if retry_after:
                    wait_s = float(retry_after)
                else:
                    wait_s = 4 * 2 ** attempt
                if consecutive_429 >= 3:
                    _rate_state.halve_batch()
                    print(
                        f"    429 x{consecutive_429}, batch halved to "
                        f"{_rate_state.batch_size}",
                        file=sys.stderr, flush=True,
                    )
                print(
                    f"    Rate limited (429), waiting {wait_s:.0f}s... "
                    f"(attempt {attempt + 1}/3)",
                    file=sys.stderr, flush=True,
                )
                time.sleep(wait_s)
            elif code in (500, 503):
                wait_s = 4 * 2 ** attempt
                print(
                    f"    Server error ({code}), retrying in {wait_s}s...",
                    file=sys.stderr, flush=True,
                )
                time.sleep(wait_s)
            else:
                err_body = exc.read().decode("utf-8", errors="replace")[:200]
                print(
                    f"    API error ({code}): {err_body}",
                    file=sys.stderr, flush=True,
                )
                return None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            wait_s = 4 * 2 ** attempt
            print(
                f"    Network error: {exc}, retrying in {wait_s}s... "
                f"(attempt {attempt + 1}/3)",
                file=sys.stderr, flush=True,
            )
            time.sleep(wait_s)

    print("    Failed after 3 retries", file=sys.stderr, flush=True)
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
) -> str:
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
    """翻訳結果の見出しレベルを EN と一致させる。"""
    if not en_lines or not ja_lines:
        return ja_lines
    en_m = re.match(r"^(={1,5})\s", en_lines[0])
    ja_m = re.match(r"^(={1,5})\s", ja_lines[0])
    if en_m and ja_m and en_m.group(1) != ja_m.group(1):
        ja_lines = [en_m.group(1) + ja_lines[0][len(ja_m.group(1)):]] + ja_lines[1:]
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
                if any(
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
    ja_text = _HEADING_GLOSSARY.get(text)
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


def _guard_setext_titles_in_file(
    path: str, en_text: str | None = None
) -> list[int]:
    """``_guard_setext_titles`` をファイルに当て、補った行を表示する。"""
    with open(path, encoding="utf-8", newline="") as fh:
        raw = fh.read()
    text, added, unsure = _guard_setext_titles(raw, en_text)
    for n in unsure:
        print(f"WARNING     {path}:{n} (this line may be read as a heading; "
              "the English page has a heading of the same shape and its code "
              f"blocks could not be matched, so {SETEXT_GUARD_ATTR} was not "
              "added. Check it by hand)")
    if not added:
        return []
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    for n in added:
        print(f"SETEXT      {path}:{n} ({SETEXT_GUARD_ATTR} added so that "
              "the line above the code block is not read as a heading)")
    return added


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


def _ja_only_anchor_blocks(
    ja_blocks: list[Block], matched_ja: set[int]
) -> dict[int, list[str]]:
    """EN に対応しないアンカーだけのブロックを、直後の JA ブロックに対応づける。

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
        out.setdefault(j + 1, [])
        out[j + 1] = list(b.lines) + out[j + 1]
    return out


def _auto_id(title: str) -> str:
    """Asciidoctor が見出しに付ける自動 ID (idprefix / idseparator は ``_``)。"""
    text = re.sub(r"<[^>]+>", "", title).lower()
    text = re.sub(r"&[a-z][a-z]+\d{0,2};|&#\d+;|[^\w\s.-]", "", text)
    return "_" + re.sub(r"[\s.-]+", "_", text.strip()).strip("_")


def _headings(text: str) -> list[tuple[int, str, str | None]]:
    """``(行番号, 見出しテキスト, 末尾アンカー)`` のリスト (コードブロック外)。"""
    out: list[tuple[int, str, str | None]] = []
    in_code = False
    delim = ""
    for n, line in enumerate(text.split("\n")):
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
        if ja_anchor and ja_anchor != target and target != ref:
            target = ja_anchor
        elif ja_anchor != target:
            add_anchor.setdefault(line_no, target)
        if target != ref:
            rename[ref] = target

    for line_no, anchor in add_anchor.items():
        line = lines[line_no]
        lines[line_no] = _RE_TRAILING_ANCHOR.sub("", line).rstrip() + f" [[{anchor}]]"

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


def _find_adjacent_ja(
    upstream_blocks: list[Block],
    up_idx: int,
    direction: int,
    snap_id_to_idx: dict[str, int],
    match_map: dict[int, int],
    ja_blocks: list[Block],
) -> str:
    """Find the nearest translated JA block in *direction* for style ref."""
    idx = up_idx + direction
    while 0 <= idx < len(upstream_blocks):
        sid = snap_id_to_idx.get(upstream_blocks[idx].block_id)
        if sid is not None:
            jid = match_map.get(sid)
            if jid is not None and 0 <= jid < len(ja_blocks):
                return "\n".join(ja_blocks[jid].lines)
        idx += direction
    return "(なし)"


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


def _sync_check_inline(manifest: dict, upstream_ref: str) -> int:
    """Fetch upstream, compare manifest with upstream, update statuses.

    Returns the number of files with changes.
    """
    remote = upstream_ref.split("/")[0]
    git_fetch(remote)

    files_with_changes = 0

    for rel_path in sorted(manifest["files"]):
        entry = manifest["files"][rel_path]
        upstream_path = entry.get("upstream_path", rel_path)

        snap_file = os.path.join(ORIGINALS_DIR, rel_path)
        if not os.path.exists(snap_file):
            continue
        with open(snap_file, encoding="utf-8") as fh:
            snap_content = fh.read()

        up_content = git_show(upstream_ref, upstream_path)
        if up_content is None:
            for bid in list(entry["blocks"]):
                update_block_status(entry, bid, "removed")
            files_with_changes += 1
            continue

        snap_blocks = parse_blocks(snap_content)
        generate_block_ids(snap_blocks)
        up_blocks = parse_blocks(up_content)
        generate_block_ids(up_blocks)

        up_by_id = {b.block_id: b for b in up_blocks}
        changed = False

        for bid in list(entry["blocks"]):
            if bid in up_by_id:
                h = compute_block_hash(up_by_id[bid].lines)
                # 未翻訳 (new) のブロックは outdated に格下げしない
                if (
                    h != entry["blocks"][bid]["en_hash"]
                    and entry["blocks"][bid]["status"] != "new"
                ):
                    update_block_status(entry, bid, "outdated")
                    changed = True
            else:
                update_block_status(entry, bid, "removed")
                changed = True

        # synced なのに JA ファイルに存在しないブロック (訳漏れ) を new に戻す
        ja_content = None
        if os.path.exists(rel_path):
            with open(rel_path, encoding="utf-8") as fh:
                ja_content = fh.read()
        missing = audit_file_entry(entry, snap_content, ja_content)
        if missing:
            print(
                f"MISSING     {rel_path}: {len(missing)} blocks not found "
                "in JA -> new"
            )
            changed = True
        # synced なのに訳が英語より古いブロック (英語にある属性参照や URL が
        # 訳にない) を new に戻す。_process_file が現在の訳をもとに更新する
        stale = audit_stale_blocks(entry, snap_content, ja_content)
        if stale:
            print(
                f"STALE       {rel_path}: {len(stale)} blocks lack EN "
                "attribute/URL in JA -> new"
            )
            changed = True

        for b in up_blocks:
            if b.block_id not in entry["blocks"]:
                entry["blocks"][b.block_id] = {
                    "type": b.block_type,
                    "en_hash": compute_block_hash(b.lines),
                    "status": "new",
                    "synced_at": None,
                }
                changed = True

        if changed:
            files_with_changes += 1

    return files_with_changes


# ---------------------------------------------------------------------------
# Inline sync-init (single file)
# ---------------------------------------------------------------------------


def _init_file_inline(
    manifest: dict,
    rel_path: str,
    upstream_ref: str,
    upstream_commit: str,
    *,
    force: bool = False,
) -> int:
    """Register a single file in the manifest. Returns block count."""
    if get_file_entry(manifest, rel_path) is not None and not force:
        return 0
    en_content = git_show(upstream_ref, rel_path)
    if en_content is None:
        return 0

    blocks = parse_blocks(en_content)
    generate_block_ids(blocks)
    block_data = [
        (b.block_id, b.block_type, compute_block_hash(b.lines))
        for b in blocks
    ]

    # JA ファイルにない (まだ翻訳していない) ブロックは new で登録する。
    # 新規ファイルは翻訳前に登録するため全ブロックが new になり、
    # 翻訳に成功したブロックだけを後から synced にする。
    ja_content = None
    if os.path.exists(rel_path):
        with open(rel_path, encoding="utf-8") as fh:
            ja_content = fh.read()
    missing_ids = find_missing_block_ids(en_content, ja_content)

    orig = os.path.join(ORIGINALS_DIR, rel_path)
    os.makedirs(os.path.dirname(orig), exist_ok=True)
    with open(orig, "w", encoding="utf-8") as fh:
        fh.write(en_content)
    add_file_entry(
        manifest, rel_path, rel_path, upstream_commit, block_data,
        missing_ids=missing_ids,
    )
    return len(block_data)


# ---------------------------------------------------------------------------
# Inline sync-mark
# ---------------------------------------------------------------------------


def _sync_mark_inline(
    manifest: dict, upstream_ref: str, only: set[str] | None = None
) -> None:
    """Mark outdated/new blocks as synced and update snapshots.

    ``only`` を指定した場合は、そのファイルだけを対象にする。今回の実行で
    翻訳を完了したファイルだけを渡すこと。対象外のファイル (パス指定の
    範囲外や、翻訳に失敗したブロックを含むファイル) まで synced にすると、
    未翻訳のまま同期済み扱いになり、以後の sync-check で検出できなくなる。
    """
    upstream_commit = git_rev_parse(upstream_ref)

    for rel_path in sorted(manifest["files"]):
        if only is not None and rel_path not in only:
            continue
        entry = manifest["files"][rel_path]
        upstream_path = entry.get("upstream_path", rel_path)

        en_content = git_show(upstream_ref, upstream_path)
        if en_content is None:
            continue

        blocks = parse_blocks(en_content)
        generate_block_ids(blocks)
        new_hashes = {
            b.block_id: compute_block_hash(b.lines) for b in blocks
        }

        to_remove: list[str] = []
        for bid, info in list(entry["blocks"].items()):
            if info["status"] == "removed":
                to_remove.append(bid)
            elif info["status"] in ("outdated", "new"):
                h = new_hashes.get(bid)
                if h:
                    update_block_status(entry, bid, "synced", en_hash=h)

        for bid in to_remove:
            remove_block_entry(entry, bid)

        snap = os.path.join(ORIGINALS_DIR, rel_path)
        os.makedirs(os.path.dirname(snap), exist_ok=True)
        with open(snap, "w", encoding="utf-8") as fh:
            fh.write(en_content)
        entry["upstream_commit"] = upstream_commit


# ---------------------------------------------------------------------------
# Section rename detection (spec 9.6)
# ---------------------------------------------------------------------------


def _detect_section_renames(
    file_entry: dict,
    snapshot_blocks: list[Block],
    upstream_blocks: list[Block],
) -> dict[str, str]:
    """Return ``{new_section_path: old_section_path}`` for renames."""
    info = file_entry["blocks"]

    removed_secs: dict[str, list[str]] = {}
    new_secs: dict[str, list[str]] = {}
    for bid, bi in info.items():
        parts = bid.rsplit("/", 2)
        if len(parts) < 3:
            continue
        sec = parts[0]
        if bi["status"] == "removed":
            removed_secs.setdefault(sec, []).append(bid)
        elif bi["status"] == "new":
            new_secs.setdefault(sec, []).append(bid)

    if not removed_secs or not new_secs:
        return {}

    snap_by_id = {b.block_id: b for b in snapshot_blocks}
    up_by_id = {b.block_id: b for b in upstream_blocks}

    def _fps(bids: list[str], lookup: dict[str, Block]) -> frozenset | None:
        fps = []
        for bid in bids:
            b = lookup.get(bid)
            if not b:
                continue
            fp = extract_fingerprint(b)
            if fp and fp[0] in ("code", "attr", "table"):
                fps.append(fp)
        return frozenset(fps) if fps else None

    renames: dict[str, str] = {}
    used_old: set[str] = set()
    for new_sec, new_bids in new_secs.items():
        nfp = _fps(new_bids, up_by_id)
        if not nfp:
            continue
        for old_sec, old_bids in removed_secs.items():
            if old_sec in used_old:
                continue
            if _fps(old_bids, snap_by_id) == nfp:
                renames[new_sec] = old_sec
                used_old.add(old_sec)
                break
    return renames


# ---------------------------------------------------------------------------
# Process existing file with changes  (step 7)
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


def _restore_kept_code(block: Block, ja_lines: list[str]) -> list[str]:
    """AI を通さずに引き継ぐ JA の訳で、ブロック内のコードを EN に戻す。

    セクション名が変わったブロックで、旧セクションの訳を引き継ぐときに使う
    (EN の内容も変わっている可能性がある)。EN が前回の同期から変わって
    いない ``synced`` のブロックには使わない (JA をそのまま残す)。
    """
    if block.block_type in ("code_block", "section_header"):
        return ja_lines
    restored = _restore_embedded_code(list(block.lines), ja_lines)
    if restored is None:
        print(f"  WARNING     {block.block_id}  (code inside the block "
              "did not match EN; review needed)")
        return ja_lines
    if restored != list(ja_lines):
        print(f"  CODEFIX     {block.block_id}  "
              "(code inside the block restored from EN)")
    return restored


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


def _process_file(
    rel_path: str,
    file_entry: dict,
    upstream_ref: str,
    gemini_info: tuple,
    stats: dict,
    skipped: list,
    dry_run: bool,
) -> bool:
    """既存ファイルの変更ブロックを翻訳して書き戻す。

    Returns:
        処理できた場合は True。スナップショット・upstream・JA ファイルの
        いずれかがなく処理できなかった場合は False (完了扱いにしないこと)。
    """
    upstream_path = file_entry.get("upstream_path", rel_path)

    # 7a — read three versions
    snap_file = os.path.join(ORIGINALS_DIR, rel_path)
    if not os.path.exists(snap_file):
        print(f"SKIP        {rel_path} (snapshot not found: {snap_file})")
        return False
    with open(snap_file, encoding="utf-8") as fh:
        snap_content = fh.read()
    up_content = git_show(upstream_ref, upstream_path)
    if up_content is None:
        print(f"SKIP        {rel_path} (upstream file not found)")
        return False
    if not os.path.exists(rel_path):
        print(f"SKIP        {rel_path} (JA file not found)")
        return False
    with open(rel_path, encoding="utf-8") as fh:
        ja_content = fh.read()

    snap_blocks = parse_blocks(snap_content)
    generate_block_ids(snap_blocks)
    up_blocks = parse_blocks(up_content)
    generate_block_ids(up_blocks)
    ja_blocks = parse_blocks(ja_content)
    generate_block_ids(ja_blocks)

    # 7b — anchor matching  (snapshot EN <-> JA)
    matches = match_blocks(snap_blocks, ja_blocks)
    match_map: dict[int, int] = dict(matches)
    snap_id_to_idx = {b.block_id: i for i, b in enumerate(snap_blocks)}
    # JA で隣の段落に統合済みのブロック。行の境界で分割できるものは分割して
    # EN と同じブロック構成に戻し、分割できないものは何も出力しない
    # (翻訳して挿入すると重複する)
    _, absorbed_list = classify_unmatched_en_blocks(
        snap_blocks, ja_blocks, matches
    )
    split_map = split_absorbed_blocks(snap_blocks, ja_blocks, matches)
    absorbed = set(absorbed_list) - set(split_map)
    for i in sorted(set(absorbed_list) & set(split_map)):
        print(f"  SPLIT       {snap_blocks[i].block_id}  "
              "(merged JA block split to match EN)")

    def ja_for(snap_idx: int | None) -> list[str] | None:
        """スナップショットのブロックに対応する JA の行。"""
        if snap_idx is None:
            return None
        if snap_idx in split_map:
            return list(split_map[snap_idx])
        j = match_map.get(snap_idx)
        if j is not None and 0 <= j < len(ja_blocks):
            return list(ja_blocks[j].lines)
        return None

    # 7c — section rename detection
    renames = _detect_section_renames(file_entry, snap_blocks, up_blocks)
    renames_consumed = set(renames.values())

    print(f"{rel_path}:")

    # 7d-7g — iterate upstream blocks and build new file
    new_contents: list[tuple[str, list[str]] | None] = []
    nc_up: list[int] = []          # new_contents[i] の元の upstream ブロック
    nc_gaps: list[int] = []        # new_contents[i] の直前の空行数
    up_gaps = _block_gaps(up_blocks)
    ja_anchors = _ja_only_anchor_blocks(ja_blocks, set(match_map.values()))
    nc_ja_ref: dict[int, list[str]] = {}
    # Deferred translation requests: (idx_in_new_contents, up_block, prompt, prefix)
    pending_translate: list[tuple[int, Block, str, str]] = []
    # コードブロックのタイトル: (idx_in_new_contents, EN のタイトル)
    pending_titles: list[tuple[int, str]] = []
    stale_nc: set[int] = set()     # 古い訳を更新する new_contents の位置
    # JA にだけ属性行があるコードブロック: new_contents の位置 -> (EN, JA)
    nc_code_ref: dict[int, tuple[list[str], list[str]]] = {}

    def emit(up_idx: int, entry: tuple[str, list[str]] | None,
             gap: int | None = None) -> int:
        new_contents.append(entry)
        nc_up.append(up_idx)
        nc_gaps.append(up_gaps[up_idx] if gap is None else gap)
        return len(new_contents) - 1

    def defer(up_idx: int, block: Block, prompt: str, prefix: str,
              ja_ref: list[str] | None = None) -> None:
        nc_idx = emit(up_idx, None)
        if ja_ref:
            nc_ja_ref[nc_idx] = ja_ref
        pending_translate.append((nc_idx, block, prompt, prefix))

    def new_prompt(up_idx: int, block: Block) -> tuple[str, str]:
        prefix, en_lines = _strip_prefix_for_prompt(block)
        prompt = _build_new_prompt(
            _get_section_title(up_blocks, block), "\n".join(en_lines),
            _find_adjacent_ja(up_blocks, up_idx, -1,
                              snap_id_to_idx, match_map, ja_blocks),
            _find_adjacent_ja(up_blocks, up_idx, 1,
                              snap_id_to_idx, match_map, ja_blocks),
        )
        return prompt, prefix

    for up_idx, up_block in enumerate(up_blocks):
        up_id = up_block.block_id
        section_path = up_block.section_path
        bi = file_entry["blocks"].get(up_id, {})
        status = bi.get("status", "new")
        snap_idx = snap_id_to_idx.get(up_id)

        # JA にだけある直前のアンカー行 ([[id]]) を引き継ぐ。日本語の見出しは
        # 自動 ID が EN と異なるため、JA ではアンカーを付けて参照している
        anchor_lines = ja_anchors.get(match_map.get(snap_idx, -1))
        if anchor_lines:
            emit(up_idx, ("block_attribute", list(anchor_lines)))
            up_gaps[up_idx] = 0     # ブロック本体はアンカー行の直後に続ける

        # ---- immutable types (literal_block, block_attribute) ----
        # literal_block も code_block と同じく、EN が前回の同期から変わって
        # いなければ JA をそのまま残す (図で訳した本文や、JA で直した桁揃え。
        # 9.33)。EN が変わったものは EN の行にする (訳し直しは手で行う)
        if up_block.block_type in _IMMUTABLE_TYPES:
            lines = list(up_block.lines)
            if up_block.block_type == "literal_block" and status == "synced":
                ja_ref = ja_for(snap_idx)
                if ja_ref is not None and _is_literal_block_lines(ja_ref):
                    lines = ja_ref
            emit(up_idx, (up_block.block_type, lines))
            continue

        # ---- code_block: synced keeps JA; otherwise code from EN, ----
        # ---- title and comments from JA / AI                     ----
        if up_block.block_type == "code_block":
            en_lines = list(up_block.lines)
            ja_ref = ja_for(snap_idx) if status != "new" else None
            keep_title = (
                snap_idx is not None
                and _code_title(snap_blocks[snap_idx].lines) == _code_title(en_lines)
            )
            translatable = _comments_translatable(en_lines)
            result = None
            if (ja_ref is not None and status == "synced"
                    and _split_code_block(ja_ref) is not None):
                # EN が前回の同期から変わっていないため、JA をそのまま残す
                # (EN の行に戻さない。EN とのずれは check-code.py で調べる)
                result = list(ja_ref)
            elif (ja_ref is not None and status != "synced"
                    and _drops_ja_text(en_lines, ja_ref)):
                print(f"  WARNING     {up_id}  (EN changed, so the Japanese "
                      "text in the code block was replaced with EN; "
                      "translate it again by hand if needed)")
            if (result is None and ja_ref is not None
                    and (status == "synced" or not translatable)):
                result = _merge_code_block(
                    en_lines, ja_ref, translatable, keep_title
                )
            if result is None and translatable:
                header, body, footer = _split_code_block(en_lines)
                cur_ja_code = None
                if ja_ref is not None:
                    ja_parts = _split_code_block(ja_ref)
                    cur_ja_code = "\n".join(ja_parts[1] if ja_parts else ja_ref)
                prompt = _build_code_comment_prompt("\n".join(body), cur_ja_code)
                translated = _call_ai(gemini_info, prompt)
                if translated:
                    candidate = header + translated.strip().split("\n") + footer
                    if ja_ref is not None and keep_title:
                        ja_title = _code_title(ja_ref)
                        if ja_title:
                            candidate = _set_code_title(candidate, ja_title)
                    result = _merge_code_block(en_lines, candidate, True)
                    if result is None:
                        print(f"  WARNING     {up_id}  (translated code did not "
                              "match EN; comments left in English)")
                    else:
                        print(f"  TRANSLATED  {up_id}  "
                              "(code block comments translated)")
                        stats["blocks_translated"] += 1
                else:
                    skipped.append((rel_path, up_id))
            if result is None and ja_ref is not None:
                # コメントは英語のまま、タイトルの訳だけは引き継ぐ
                result = _merge_code_block(en_lines, ja_ref, False, keep_title)
            if result is None:
                result = en_lines
            nc_idx = emit(up_idx, ("code_block", result))
            if ja_ref is not None and _has_ja_guard(en_lines, ja_ref):
                # 直前の行が決まってから、JA の属性行を残すか決める
                nc_code_ref[nc_idx] = (en_lines, ja_ref)
            en_title = _code_title(en_lines)
            if (en_title is not None and _code_title(result) == en_title
                    and _title_needs_translation(en_title)):
                pending_titles.append((nc_idx, en_title[1:]))
            continue

        # ---- section_header: apply heading glossary ----
        if up_block.block_type == "section_header":
            glossary_lines = _apply_heading_glossary(up_block.lines)
            if glossary_lines is not None:
                glossary_lines = _ensure_heading_level(
                    list(up_block.lines), glossary_lines
                )
                glossary_lines = _keep_ja_heading_anchor(
                    ja_for(snap_idx), glossary_lines, list(up_block.lines)
                )
                emit(up_idx, ("section_header", glossary_lines))
                if status in ("outdated", "new"):
                    print(f"  GLOSSARY    {up_id}  (heading from glossary)")
                    stats["blocks_translated"] += 1
                continue

        # ---- block exists in snapshot (synced / outdated) ----
        # status "new" のブロックはスナップショットにあっても JA に訳がない
        # (訳漏れ、または前回の翻訳失敗で英語のまま残っている) か、訳が
        # 英語より古い (STALE) ため、新規ブロックとして訳す。
        if snap_idx is not None and status != "new":
            cur_ja_lines = ja_for(snap_idx)

            if status == "outdated":
                snap_block = snap_blocks[snap_idx]
                if cur_ja_lines is not None and not _ja_reference_fits(
                    snap_block.lines, cur_ja_lines
                ):
                    # 照合の取り違え: 別の項目の訳を参考にすると重複する
                    print(f"  REFSKIP     {up_id}  "
                          "(JA reference does not match EN; translating from EN)")
                    prompt, prefix = new_prompt(up_idx, up_block)
                    defer(up_idx, up_block, prompt, prefix)
                    continue
                old_en = "\n".join(snap_block.lines)
                new_en = "\n".join(up_block.lines)
                cur_ja = "\n".join(cur_ja_lines) if cur_ja_lines else ""
                adm_prefix = ""
                if up_block.block_type == "admonition_inline":
                    kw, stripped = _strip_admonition_prefix(
                        list(snap_block.lines)
                    )
                    old_en = "\n".join(stripped)
                    kw2, stripped2 = _strip_admonition_prefix(
                        list(up_block.lines)
                    )
                    new_en = "\n".join(stripped2)
                    adm_prefix = kw2 or kw
                    if cur_ja:
                        _, ja_stripped = _strip_admonition_prefix(
                            cur_ja.split("\n")
                        )
                        cur_ja = "\n".join(ja_stripped)
                if up_block.block_type == "list_item":
                    lp, stripped = _strip_list_prefix(
                        list(snap_block.lines)
                    )
                    old_en = "\n".join(stripped)
                    lp2, stripped2 = _strip_list_prefix(
                        list(up_block.lines)
                    )
                    new_en = "\n".join(stripped2)
                    adm_prefix = lp2 or lp
                    if cur_ja:
                        _, ja_stripped = _strip_list_prefix(
                            cur_ja.split("\n")
                        )
                        cur_ja = "\n".join(ja_stripped)
                sec_title = _get_section_title(up_blocks, up_block)
                prompt = _build_outdated_prompt(
                    sec_title, old_en, new_en, cur_ja
                )
                defer(up_idx, up_block, prompt, adm_prefix, cur_ja_lines)
            else:
                # synced — keep JA
                if cur_ja_lines is not None:
                    kept_lines = cur_ja_lines
                    if up_block.block_type == "section_header":
                        kept_lines = _ensure_heading_level(
                            list(up_block.lines), kept_lines
                        )
                        ja_text = re.sub(
                            r"^={1,5}\s+", "", kept_lines[0]
                        ).strip() if kept_lines else ""
                        en_text = re.sub(
                            r"^={1,5}\s+", "", up_block.lines[0]
                        ).strip() if up_block.lines else ""
                        expected_ja = _HEADING_GLOSSARY.get(en_text)
                        if (expected_ja is None
                                and ja_text in _HEADING_GLOSSARY.values()):
                            prompt = _build_new_file_prompt(
                                "\n".join(up_block.lines)
                            )
                            translated = _call_ai(gemini_info, prompt)
                            if translated:
                                kept_lines = _finalize_translation(
                                    up_block, translated, "", cur_ja_lines
                                )
                                print(
                                    f"  RETRANSLATE {up_id}  "
                                    "(synced heading was mismatched)"
                                )
                                stats["blocks_translated"] += 1
                    # ブロックの中のコードも、EN が変わっていないため
                    # EN の行に戻さない
                    emit(up_idx, (up_block.block_type, kept_lines))
                elif snap_idx in absorbed:
                    # 隣の JA ブロックに統合済み → 何も出力しない (重複防止)
                    print(
                        f"  MERGED      {up_id}  "
                        "(already merged into adjacent JA block)"
                    )
                else:
                    # structure mismatch: block missing from JA → defer
                    prefix, en_lines = _strip_prefix_for_prompt(up_block)
                    prompt = _build_new_file_prompt("\n".join(en_lines))
                    defer(up_idx, up_block, prompt, prefix)
            continue

        # ---- stale translation (EN unchanged, JA out of date) ----
        if snap_idx is not None:
            cur_ja_lines = ja_for(snap_idx)
            if cur_ja_lines and stale_refs(up_block.lines, cur_ja_lines):
                prefix, en_lines = _strip_prefix_for_prompt(up_block)
                cur_ja = cur_ja_lines
                if prefix:
                    cur_ja = (
                        _strip_admonition_prefix(cur_ja_lines)[1]
                        if up_block.block_type == "admonition_inline"
                        else _strip_list_prefix(cur_ja_lines)[1]
                    )
                prompt = _build_refresh_prompt(
                    _get_section_title(up_blocks, up_block),
                    "\n".join(en_lines), "\n".join(cur_ja),
                )
                print(f"  STALE       {up_id}  (JA lacks EN attribute/URL; "
                      "updating to match EN)")
                defer(up_idx, up_block, prompt, prefix, cur_ja_lines)
                stale_nc.add(len(new_contents) - 1)
                continue

        # ---- new block (not in snapshot) ----
        # check section rename first
        if section_path in renames:
            old_sec = renames[section_path]
            if up_block.block_type == "section_header":
                prompt = _build_new_file_prompt("\n".join(up_block.lines))
                defer(up_idx, up_block, prompt, "")
            else:
                # reuse JA from old section
                suffix = up_id[len(section_path):]  # /type/ordinal
                old_id = old_sec + suffix
                old_lines = ja_for(snap_id_to_idx.get(old_id))
                if old_lines is not None:
                    old_lines = _restore_kept_code(up_block, old_lines)
                    emit(up_idx, (up_block.block_type, old_lines))
                else:
                    prompt, prefix = new_prompt(up_idx, up_block)
                    defer(up_idx, up_block, prompt, prefix)
            continue

        # regular new block
        prompt, prefix = new_prompt(up_idx, up_block)
        defer(up_idx, up_block, prompt, prefix)

    # ---- batch translate pending blocks (gaps 3, 4, 5) ----
    def run_batches(items: list[tuple[int, Block, str, str]]) -> None:
        batch_size = _rate_state.batch_size
        for batch_start in range(0, len(items), batch_size):
            batch = items[batch_start:batch_start + batch_size]
            results = _call_ai_batch_full(
                gemini_info, [prompt for _, _, prompt, _ in batch]
            )
            for (nc_idx, block, _prompt, pfx), translated in zip(batch, results):
                if translated:
                    new_contents[nc_idx] = (
                        block.block_type,
                        _finalize_translation(
                            block, translated, pfx, nc_ja_ref.get(nc_idx)
                        ),
                    )
                    print(f"  TRANSLATED  {block.block_id}")
                    stats["blocks_translated"] += 1
                    left = (
                        stale_refs(block.lines, new_contents[nc_idx][1])
                        if nc_idx in stale_nc else None
                    )
                    if left:
                        print(f"  WARNING     {block.block_id}  (still lacks "
                              f"{', '.join(sorted(left))}; review needed)")
                else:
                    new_contents[nc_idx] = (block.block_type, list(block.lines))
                    skipped.append((rel_path, block.block_id))

    if pending_translate:
        run_batches(pending_translate)

    # ---- code block titles ----
    if pending_titles:
        results = _call_ai_batch_full(
            gemini_info,
            [_build_new_file_prompt(title) for _, title in pending_titles],
        )
        for (nc_idx, _title), translated in zip(pending_titles, results):
            if translated:
                btype, lines = new_contents[nc_idx]
                new_contents[nc_idx] = (btype, _set_code_title(lines, translated))
                stats["blocks_translated"] += 1

    # fill any remaining None placeholders (shouldn't happen)
    new_contents = [
        entry if entry is not None
        else ("prose", [])
        for entry in new_contents
    ]

    # ---- 異なる EN が同じ訳になったブロックを EN から訳し直す ----
    nc_blocks = [up_blocks[u] for u in nc_up]
    dup_idx = _find_conflicting_duplicates(new_contents, nc_blocks)
    if dup_idx:
        retry: list[tuple[int, Block, str, str]] = []
        for i in dup_idx:
            block = nc_blocks[i]
            prefix, en_lines = _strip_prefix_for_prompt(block)
            prompt = _build_new_prompt(
                _get_section_title(up_blocks, block), "\n".join(en_lines),
                "(なし)", "(なし)",
            )
            print(f"  RETRANSLATE {block.block_id}  "
                  "(same translation as a different EN block)")
            retry.append((i, block, prompt, prefix))
        run_batches(retry)

    # ---- JA にだけある属性行を、組み立て直したコードブロックに残す ----
    # EN の行で組み立て直すと JA の [source,text] が消え、直前の短い行が
    # setext 形式の見出しになることがある (SYNC-SPEC 9.36)
    for i, (en_lines, ja_ref) in nc_code_ref.items():
        btype, lines = new_contents[i]
        prev = new_contents[i - 1][1] if i > 0 else []
        prev_line = prev[-1] if prev and nc_gaps[i] == 0 else None
        attrs = _keeps_ja_attrs(en_lines, ja_ref, prev_line)
        if attrs and not _code_attr_lines(lines):
            new_contents[i] = (btype, attrs + lines)

    # report removed blocks
    for bid, bi in file_entry["blocks"].items():
        if bi["status"] == "removed":
            sec = bid.rsplit("/", 2)[0]
            if sec not in renames_consumed:
                print(
                    f"  REMOVED     {bid}  (removed from upstream)"
                )
                stats["blocks_removed"] += 1

    # deduplicate sections before writing
    remove = _dedup_section_indices(new_contents, up_blocks)
    if remove:
        new_contents = [e for i, e in enumerate(new_contents) if i not in remove]
        nc_up = [u for i, u in enumerate(nc_up) if i not in remove]
        nc_gaps = [g for i, g in enumerate(nc_gaps) if i not in remove]

    # enforce heading structure (position-based level correction)
    new_contents = _enforce_heading_structure(new_contents, up_blocks)

    # 7k — write (空行は EN の入れ方に合わせる)
    text = _reconstruct_file(new_contents, nc_gaps)
    text, notes = _repair_xref_anchors(text, up_content)
    for note in notes:
        print(f"  WARNING     unresolved reference {note}")
    if not dry_run and new_contents:
        with open(rel_path, "w", encoding="utf-8") as fh:
            fh.write(text)

    stats["files_updated"] += 1
    return True


# ---------------------------------------------------------------------------
# Translate entirely new file  (step 4 per-file)
# ---------------------------------------------------------------------------


def _translate_new_file(
    rel_path: str,
    upstream_ref: str,
    upstream_commit: str,
    manifest: dict,
    gemini_info: tuple,
    stats: dict,
    skipped: list,
    dry_run: bool,
) -> bool:
    """upstream の新規ファイルを全文翻訳して JA ファイルを作成する。

    マニフェストには翻訳前に全ブロックを ``new`` で登録し、翻訳に成功した
    ブロックだけを ``synced`` にする。失敗したブロックは英語のまま書き出され
    ``new`` のまま残るため、次回の実行 (``--resume`` を含む) で再翻訳される。

    Returns:
        ファイルを作成できた場合は True (失敗ブロックの有無は ``skipped``
        で判断する)。upstream にファイルがない場合は False。
    """
    en_content = git_show(upstream_ref, rel_path)
    if en_content is None:
        return False

    # init in manifest + snapshot
    if not dry_run:
        _init_file_inline(manifest, rel_path, upstream_ref, upstream_commit)
    skipped_before = len(skipped)

    blocks = parse_blocks(en_content)
    generate_block_ids(blocks)
    translatable = [b for b in blocks if b.block_type not in _IMMUTABLE_TYPES]
    total_t = len(translatable)
    short = os.path.basename(rel_path)
    print(f"  TRANSLATING {short} ({total_t} blocks)...", end="", flush=True)

    new_contents: list[tuple[str, list[str]]] = []
    translated_count = 0
    warnings: list[str] = []

    # Phase 1: handle non-batchable blocks immediately, collect batchable ones
    pending: list[tuple[int, Block, str, str]] = []
    # (index_in_new_contents, block, stripped_text, prefix_or_keyword)
    # prefix が _TITLE_MARK のものはコードブロックのタイトル

    for block in blocks:
        idx = len(new_contents)
        if block.block_type in _IMMUTABLE_TYPES:
            new_contents.append((block.block_type, list(block.lines)))
        elif block.block_type == "code_block":
            # コード・属性行・デリミタは EN のまま。訳すのはコメントとタイトル
            en_lines = list(block.lines)
            result = en_lines
            if _comments_translatable(en_lines):
                header, body, footer = _split_code_block(en_lines)
                prompt = _build_code_comment_prompt("\n".join(body))
                translated = _call_ai(gemini_info, prompt)
                if translated:
                    merged = _merge_code_block(
                        en_lines,
                        header + translated.strip().split("\n") + footer,
                        True,
                    )
                    if merged is None:
                        warnings.append(
                            f"  WARNING     {block.block_id}  (translated code "
                            "did not match EN; comments left in English)"
                        )
                    else:
                        result = merged
                        translated_count += 1
                else:
                    skipped.append((rel_path, block.block_id))
            new_contents.append(("code_block", result))
            title = _code_title(en_lines)
            if title is not None and _title_needs_translation(title):
                pending.append((idx, block, title[1:], _TITLE_MARK))
            print(".", end="", flush=True)
        elif block.block_type == "section_header":
            glossary_lines = _apply_heading_glossary(block.lines)
            if glossary_lines is not None:
                new_contents.append(("section_header", glossary_lines))
                translated_count += 1
                print(".", end="", flush=True)
            else:
                new_contents.append(("section_header", list(block.lines)))
                pending.append(
                    (idx, block, "\n".join(block.lines), "")
                )
        else:
            prefix, content_lines = _strip_prefix_for_prompt(block)
            new_contents.append((block.block_type, list(block.lines)))
            pending.append(
                (idx, block, "\n".join(content_lines), prefix)
            )

    # Phase 2: batch translate pending blocks
    batch_size = _rate_state.batch_size
    base_rules = (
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

    for batch_start in range(0, len(pending), batch_size):
        batch = pending[batch_start:batch_start + batch_size]
        texts = [text for _, _, text, _ in batch]
        results = _call_ai_batch(gemini_info, texts, base_rules)

        for (idx, block, _text, prefix), translated in zip(batch, results):
            if prefix == _TITLE_MARK:
                # タイトルの訳に失敗しても、次回の処理で英語のタイトルを
                # 訳し直すため、ブロックは失敗扱いにしない
                if translated:
                    btype, lines = new_contents[idx]
                    new_contents[idx] = (btype, _set_code_title(lines, translated))
                continue
            if translated:
                new_contents[idx] = (
                    block.block_type,
                    _finalize_translation(
                        block, translated, prefix, warnings=warnings
                    ),
                )
                translated_count += 1
            else:
                skipped.append((rel_path, block.block_id))
        print("." * len(batch), end="", flush=True)

    print()  # newline after dots
    for w in warnings:
        print(w)

    gaps = _block_gaps(blocks)
    remove = _dedup_section_indices(new_contents, blocks)
    if remove:
        new_contents = [e for i, e in enumerate(new_contents) if i not in remove]
        gaps = [g for i, g in enumerate(gaps) if i not in remove]
    new_contents = _enforce_heading_structure(new_contents, blocks)

    if not dry_run and new_contents:
        text = _reconstruct_file(new_contents, gaps)
        text, notes = _repair_xref_anchors(text, en_content)
        for note in notes:
            print(f"  WARNING     unresolved reference {note}")
        os.makedirs(os.path.dirname(rel_path), exist_ok=True)
        with open(rel_path, "w", encoding="utf-8") as fh:
            fh.write(text)

        # 翻訳に成功したブロックだけを synced にする
        failed_ids = {bid for _, bid in skipped[skipped_before:]}
        entry = manifest["files"].get(rel_path)
        if entry is not None:
            for bid, info in entry["blocks"].items():
                if bid not in failed_ids and info["status"] == "new":
                    update_block_status(entry, bid, "synced")

    print(f"NEW FILE    {rel_path} ({translated_count} blocks translated)")
    stats["new_files"] += 1
    return True


# ---------------------------------------------------------------------------
# Post-processing — fix admonition keywords and heading glossary in all files
# ---------------------------------------------------------------------------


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


def _postprocess_admonitions_and_headings(
    upstream_ref: str | None = None,
    current_files: dict[str, str] | None = None,
) -> int:
    """Walk all JA .adoc files, fix admonition keywords and heading glossary.

    EN の比較対象は、今回の実行で処理したファイル (``current_files``:
    JA のパス → upstream のパス) では upstream の現在の内容、それ以外では
    originals/ のスナップショット。この後段の sync-mark でスナップショットが
    更新されるため、処理したファイルをスナップショットと比べると、古い EN
    と比べることになる。

    - アドモニションキーワード: 日本語に訳されたものを英語に戻し、
      ``NOTE`` (アドモニション) と ``Note`` (通常の段落) の表記は EN の同じ
      位置のものに合わせる
    - 見出し: EN のレベルと見出し用語集に合わせる
    - 内容を失わない重複セクションを除去する

    コードブロックは変えない。EN が変わったコードブロックは step 7 で EN の
    行に組み立て直してあり、変わっていないものは JA をそのまま残す
    (SYNC-SPEC 9.19)。EN とのずれは ``check-code.py`` で調べる。

    ブロック間の空行は JA ファイルのものをそのまま使う。

    Returns the number of files modified.
    """
    current_files = current_files or {}
    files_fixed = 0
    for adoc_path in sorted(glob.glob("modules/*/pages/*.adoc")):
        with open(adoc_path, encoding="utf-8") as fh:
            content = fh.read()
        blocks = parse_blocks(content)

        en_content: str | None = None
        is_current = bool(upstream_ref) and adoc_path in current_files
        if is_current:
            en_content = git_show(upstream_ref, current_files[adoc_path])
        if en_content is None:
            is_current = False
            snap_path = os.path.join(ORIGINALS_DIR, adoc_path)
            if os.path.exists(snap_path):
                with open(snap_path, encoding="utf-8") as fh:
                    en_content = fh.read()
        en_blocks = parse_blocks(en_content) if en_content is not None else []

        en_headers = [
            list(b.lines) for b in en_blocks if b.block_type == "section_header"
        ]
        en_doc_header = next(
            (list(b.lines) for b in en_blocks
             if b.block_type == "document_header"),
            [],
        )
        admon_plan = _admonition_case_plan(en_blocks, blocks) if en_blocks else {}

        ja_header_count = sum(
            1 for b in blocks if b.block_type == "section_header"
        )
        headers_aligned = ja_header_count == len(en_headers)

        new_contents: list[tuple[str, list[str]]] = []
        sources: list[int] = []          # new_contents[i] の元の JA ブロック
        header_idx = 0
        doc_header_attrs: set[str] = set()

        def add(src: int, btype: str, lines: list[str]) -> None:
            new_contents.append((btype, lines))
            sources.append(src)

        for bi, block in enumerate(blocks):
            original = list(block.lines)
            if block.block_type in ("admonition_inline", "prose"):
                if block.block_type == "admonition_inline":
                    fixed = _ensure_admonition_prefix(original, list(original))
                    btype = "admonition_inline"
                else:
                    restored = _fix_translated_admonition(original)
                    fixed = restored if restored is not None else original
                    btype = "admonition_inline" if restored is not None else "prose"
                kw = admon_plan.get(bi)
                if kw is not None and fixed:
                    fixed = _set_admonition_keyword(fixed, kw)
                    btype = "admonition_inline" if kw.isupper() else "prose"
                add(bi, btype, fixed)
            elif block.block_type == "section_header":
                result = original
                en_head = (
                    en_headers[header_idx]
                    if headers_aligned and header_idx < len(en_headers)
                    else None
                )
                if en_head is not None:
                    result = _ensure_heading_level(en_head, result)
                glossary = _apply_heading_glossary(result)
                if glossary is not None:
                    result = glossary
                elif en_head is not None:
                    en_glossary = _apply_heading_glossary(en_head)
                    ja_text = re.sub(
                        r"^={1,5}\s+", "", result[0]
                    ).strip() if result else ""
                    if (
                        en_glossary is not None
                        and ja_text not in _HEADING_GLOSSARY.values()
                    ):
                        result = _keep_ja_heading_anchor(
                            original, en_glossary, en_head
                        )
                add(bi, "section_header", result)
                header_idx += 1
            elif block.block_type == "document_header" and en_doc_header:
                fixed = _ensure_doc_header_attrs(en_doc_header, original)
                doc_header_attrs = set()
                for line in fixed:
                    m = _RE_ATTR_LINE.match(line)
                    if m:
                        doc_header_attrs.add(m.group(1))
                add(bi, "document_header", fixed)
            elif block.block_type == "attribute_entry" and block.lines:
                m = _RE_ATTR_LINE.match(block.lines[0])
                if not (m and m.group(1) in doc_header_attrs):
                    add(bi, block.block_type, original)
            else:
                add(bi, block.block_type, original)

        # Section dedup in postprocess pass (spec 9.22 対策 3)
        # 内容を失わない重複だけを除去する (本文が異なる同名セクションは残す)
        if en_headers:
            remove = _dedup_section_indices(new_contents, en_blocks)
            if remove:
                new_contents = [
                    e for i, e in enumerate(new_contents) if i not in remove
                ]
                sources = [s for i, s in enumerate(sources) if i not in remove]

        before = [(b.block_type, list(b.lines)) for b in blocks]
        if new_contents == before:
            continue
        blocks_corrected = sum(
            1 for i, entry in zip(sources, new_contents) if before[i] != entry
        ) + (len(blocks) - len(new_contents))
        ja_gaps = _block_gaps(blocks)
        with open(adoc_path, "w", encoding="utf-8") as fh:
            fh.write(_reconstruct_file(new_contents, [ja_gaps[s] for s in sources]))
        print(
            f"POSTFIX     {adoc_path} "
            f"({blocks_corrected} blocks corrected)"
        )
        files_fixed += 1

    return files_fixed


# ---------------------------------------------------------------------------
# Detection — new / deleted files and modules
# ---------------------------------------------------------------------------


def _upstream_page_files(upstream_ref: str) -> list[str]:
    """List all .adoc page files (and nav.adoc) in upstream."""
    all_files = git_ls_tree(upstream_ref, "modules/")
    return [
        f
        for f in all_files
        if f.endswith(".adoc") and ("/pages/" in f or f.endswith("/nav.adoc"))
    ]


def _upstream_modules(upstream_ref: str) -> set[str]:
    files = git_ls_tree(upstream_ref, "modules/")
    mods: set[str] = set()
    for f in files:
        parts = f.split("/")
        if len(parts) >= 2:
            mods.add(f"modules/{parts[1]}")
    return mods


def _ja_modules() -> set[str]:
    mods: set[str] = set()
    if os.path.isdir("modules"):
        for d in os.listdir("modules"):
            if os.path.isdir(os.path.join("modules", d)):
                mods.add(f"modules/{d}")
    return mods


def _detect_new(
    manifest: dict, upstream_ref: str
) -> tuple[list[str], list[str]]:
    """Return ``(new_page_files, new_module_paths)``."""
    up_pages = [
        f for f in _upstream_page_files(upstream_ref) if "/pages/" in f
    ]
    up_mods = _upstream_modules(upstream_ref)
    ja_mods = _ja_modules()
    new_modules = sorted(up_mods - ja_mods)

    managed = set(manifest["files"])
    new_files: list[str] = []
    for f in sorted(up_pages):
        mod = "/".join(f.split("/")[:2])
        if mod not in new_modules and f not in managed and not os.path.exists(f):
            new_files.append(f)
    return new_files, new_modules


def _detect_deleted(
    manifest: dict, upstream_ref: str
) -> tuple[list[str], list[str]]:
    """Return ``(deleted_files, deleted_module_paths)``."""
    up_files_set = set(git_ls_tree(upstream_ref, "modules/"))
    up_mods = _upstream_modules(upstream_ref)
    ja_mods = _ja_modules()

    deleted_modules = sorted(ja_mods - up_mods)

    # JA page files not in upstream (excluding modules being deleted entirely)
    deleted_files: list[str] = []
    for root, _dirs, files in os.walk("modules"):
        for fname in files:
            if not fname.endswith(".adoc"):
                continue
            path = os.path.join(root, fname)
            if "/pages/" not in path:
                continue
            mod = "/".join(path.split("/")[:2])
            if mod in deleted_modules:
                continue
            if path not in up_files_set:
                deleted_files.append(path)
    return sorted(deleted_files), deleted_modules


# ---------------------------------------------------------------------------
# Delete helpers
# ---------------------------------------------------------------------------


def _delete_file(
    rel_path: str, manifest: dict, stats: dict, dry_run: bool
) -> None:
    if not dry_run:
        if os.path.exists(rel_path):
            os.remove(rel_path)
        snap = os.path.join(ORIGINALS_DIR, rel_path)
        if os.path.exists(snap):
            os.remove(snap)
        remove_file_entry(manifest, rel_path)
    print(f"DELETED     {rel_path} (no upstream counterpart)")
    stats["deleted_files"] += 1


def _delete_module(
    module_path: str, manifest: dict, stats: dict, dry_run: bool
) -> None:
    if not dry_run:
        if os.path.isdir(module_path):
            shutil.rmtree(module_path)
        snap_dir = os.path.join(ORIGINALS_DIR, module_path)
        if os.path.isdir(snap_dir):
            shutil.rmtree(snap_dir)
        for key in list(manifest["files"]):
            if key.startswith(module_path + "/"):
                remove_file_entry(manifest, key)
    mod_name = module_path.split("/")[-1]
    print(f"DELETED     {module_path}/ (entire module, no upstream counterpart)")
    stats["deleted_modules"] += 1


# ---------------------------------------------------------------------------
# Create new module  (step 4 per-module)
# ---------------------------------------------------------------------------


def _create_new_module(
    module_path: str,
    upstream_ref: str,
    upstream_commit: str,
    manifest: dict,
    gemini_info: tuple,
    stats: dict,
    skipped: list,
    dry_run: bool,
    completed_files: set | None = None,
    progress: dict | None = None,
) -> None:
    if not dry_run:
        for sub in ("pages", "attachments", "images"):
            os.makedirs(os.path.join(module_path, sub), exist_ok=True)

    # nav.adoc
    nav_path = os.path.join(module_path, "nav.adoc")
    up_nav = git_show(upstream_ref, nav_path)
    if up_nav:
        _translate_and_write_nav(
            nav_path, up_nav, gemini_info, skipped, dry_run
        )
        print(f"NAV SYNC    {nav_path}: created (new module)")
        stats["nav_synced"] += 1

    # page files
    pages = [
        f
        for f in git_ls_tree(upstream_ref, module_path + "/pages/")
        if f.endswith(".adoc")
    ]
    for page in sorted(pages):
        if completed_files and page in completed_files:
            print(f"SKIP        {page} (already translated)")
            continue
        skipped_before = len(skipped)
        ok = _translate_new_file(
            page, upstream_ref, upstream_commit, manifest,
            gemini_info, stats, skipped, dry_run,
        )
        if (
            not dry_run and completed_files is not None and progress is not None
            and ok and len(skipped) == skipped_before
        ):
            completed_files.add(page)
            progress["completed_files"] = sorted(completed_files)
            save_manifest(manifest)
            _save_progress(progress)

    # attachments + images
    _copy_upstream_assets(module_path, upstream_ref, stats, dry_run)


def _copy_upstream_assets(
    module_path: str,
    upstream_ref: str,
    stats: dict,
    dry_run: bool,
) -> None:
    for sub in ("attachments", "images"):
        prefix = os.path.join(module_path, sub)
        for fpath in git_ls_tree(upstream_ref, prefix + "/"):
            content = git_show_binary(upstream_ref, fpath)
            if content is None:
                continue
            if not dry_run:
                os.makedirs(os.path.dirname(fpath), exist_ok=True)
                with open(fpath, "wb") as fh:
                    fh.write(content)
            print(f"COPIED      {fpath}")
            stats["assets_copied"] += 1


# ---------------------------------------------------------------------------
# Nav.adoc sync  (step 8)
# ---------------------------------------------------------------------------


def _translate_and_write_nav(
    nav_path: str,
    upstream_content: str,
    gemini_info: tuple,
    skipped: list,
    dry_run: bool,
) -> None:
    """Translate display text of xref lines and write nav.adoc."""
    new_lines: list[str] = []
    for line in upstream_content.rstrip("\n").split("\n"):
        display = _extract_xref_display(line)
        target = _extract_xref_target(line)
        if target and display:
            translated = _call_ai(gemini_info, _build_new_file_prompt(display))
            if translated:
                new_lines.append(
                    line.replace(f"[{display}]", f"[{translated.strip()}]")
                )
            else:
                new_lines.append(line)
                skipped.append((nav_path, f"nav: {display}"))
        else:
            new_lines.append(line)
    if not dry_run:
        os.makedirs(os.path.dirname(nav_path), exist_ok=True)
        with open(nav_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(new_lines) + "\n")


def _sync_nav(
    module_path: str,
    upstream_ref: str,
    gemini_info: tuple,
    stats: dict,
    skipped: list,
    dry_run: bool,
) -> None:
    """Sync a module's nav.adoc with upstream (step 8).

    行の順序と構成 (リスト記号の階層を含む) は upstream に合わせ、項目の
    追加・削除がなくても、内容が違えば書き直す。

    - xref の行: JA で同じ参照先を持つ行の表示名 (訳) を、EN の行に入れる。
      同じページを 2 か所から参照する nav があるため、参照先ごとに出現順で
      対応させる。JA より多い分は、新しい xref として表示名を訳す
    - xref でない見出しの行 (``*`` のリスト項目、``.`` のタイトル): 行頭の
      記号と、その後の最初の xref の参照先が同じ JA の行を使う。順番では
      対応させない (upstream でセクションを入れ替えると、見出しが別の
      セクションに付くため)。この手がかりが EN か JA で重複している場合や、
      対応する JA の行がない場合は、EN の行を使って警告する
    - それ以外の行 (``ifdef::`` などの指示、コメント) は EN の行をそのまま使う
    """
    nav_path = os.path.join(module_path, "nav.adoc")
    up_nav = git_show(upstream_ref, nav_path)
    if up_nav is None:
        return

    # JA の xref 行を、参照先ごとに出現順で持つ
    ja_by_target: dict[str, list[str]] = {}
    ja_lines: list[str] = []
    if os.path.exists(nav_path):
        with open(nav_path, encoding="utf-8") as fh:
            ja_lines = fh.read().rstrip("\n").split("\n")
        for line in ja_lines:
            t = _extract_xref_target(line)
            if t:
                ja_by_target.setdefault(t, []).append(line)
    ja_labels = _nav_labels_by_key(ja_lines)

    up_lines = up_nav.rstrip("\n").split("\n")
    up_labels = _nav_labels_by_key(up_lines)
    up_seen: dict[str, int] = {}
    new_lines: list[str] = []
    added = 0
    untranslated_labels = 0

    for i, up_line in enumerate(up_lines):
        t = _extract_xref_target(up_line)
        k = up_seen.get(t, 0) if t else 0
        if t:
            up_seen[t] = k + 1
        if t and k < len(ja_by_target.get(t, [])):
            new_lines.append(
                _nav_line_with_ja_label(up_line, ja_by_target[t][k])
            )
        elif t:
            # JA にない xref (同じ参照先の 2 つ目以降が増えた場合を含む)
            # new xref — translate display text
            display = _extract_xref_display(up_line)
            if display:
                translated = _call_ai(
                    gemini_info, _build_new_file_prompt(display)
                )
                if translated:
                    new_lines.append(
                        up_line.replace(
                            f"[{display}]", f"[{translated.strip()}]"
                        )
                    )
                else:
                    new_lines.append(up_line)
                    skipped.append((nav_path, f"nav: {display}"))
            else:
                new_lines.append(up_line)
            added += 1
        elif _RE_NAV_LABEL.match(up_line):
            key = _nav_label_key(up_lines, i)
            ja_label = ja_labels.get(key) if key in up_labels else None
            if ja_label is None:
                untranslated_labels += 1
                new_lines.append(up_line)
            else:
                new_lines.append(ja_label)
        else:
            new_lines.append(up_line)

    if untranslated_labels:
        print(f"  WARNING     {nav_path}  ({untranslated_labels} non-xref "
              "line(s) had no matching JA line and were left in EN)")
    removed = sum(
        max(0, len(occ) - up_seen.get(t, 0)) for t, occ in ja_by_target.items()
    )

    if new_lines != ja_lines:
        if not dry_run:
            with open(nav_path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(new_lines) + "\n")
        parts = []
        if added:
            parts.append(f"+{added} xref lines added")
        if removed:
            parts.append(f"-{removed} removed")
        if not parts:
            parts.append("reordered to match upstream")
        print(f"NAV SYNC    {nav_path}: {', '.join(parts)}")
        stats["nav_synced"] += 1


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


def _sync_antora_yml(
    upstream_ref: str,
    stats: dict,
    dry_run: bool,
) -> None:
    up_content = git_show(upstream_ref, "antora.yml")
    if not up_content:
        return
    if not os.path.exists("antora.yml"):
        return

    with open("antora.yml", encoding="utf-8") as fh:
        ja_content = fh.read()

    # extract nav lists
    def _nav_entries(text: str) -> list[str]:
        entries: list[str] = []
        in_nav = False
        for line in text.split("\n"):
            stripped = line.strip()
            if stripped == "nav:" or stripped.startswith("nav:"):
                in_nav = True
                continue
            if in_nav:
                if stripped.startswith("- "):
                    entries.append(stripped[2:].strip())
                elif stripped:
                    break
        return entries

    up_nav = _nav_entries(up_content)
    ja_nav = _nav_entries(ja_content)

    if up_nav == ja_nav:
        return

    # rebuild antora.yml keeping JA name, using upstream nav
    new_lines: list[str] = []
    in_nav = False
    nav_written = False
    for line in ja_content.split("\n"):
        stripped = line.strip()
        if stripped == "nav:" or stripped.startswith("nav:"):
            in_nav = True
            new_lines.append("nav:")
            for entry in up_nav:
                new_lines.append(f"- {entry}")
            nav_written = True
            continue
        if in_nav:
            if stripped.startswith("- "):
                continue
            in_nav = False
        # update title/version from upstream
        if stripped.startswith("title:"):
            for ul in up_content.split("\n"):
                if ul.strip().startswith("title:"):
                    new_lines.append(ul)
                    break
            else:
                new_lines.append(line)
            continue
        if stripped.startswith("version:"):
            for ul in up_content.split("\n"):
                if ul.strip().startswith("version:"):
                    new_lines.append(ul)
                    break
            else:
                new_lines.append(line)
            continue
        new_lines.append(line)

    new_text = "\n".join(new_lines)
    # ensure trailing newline, no double
    if not new_text.endswith("\n"):
        new_text += "\n"

    if new_text != ja_content:
        if not dry_run:
            with open("antora.yml", "w", encoding="utf-8") as fh:
                fh.write(new_text)
        added = set(up_nav) - set(ja_nav)
        removed = set(ja_nav) - set(up_nav)
        for a in sorted(added):
            mod = a.split("/")[1] if "/" in a else a
            print(f"ANTORA      antora.yml: +1 module added ({mod})")
        for r in sorted(removed):
            mod = r.split("/")[1] if "/" in r else r
            print(f"ANTORA      antora.yml: -1 module removed ({mod})")
        stats["antora_updated"] = True


# ---------------------------------------------------------------------------
# antora-playbook.yml sync  (step 9a)
# ---------------------------------------------------------------------------


def _sync_antora_playbook_yml(
    upstream_ref: str,
    stats: dict,
    dry_run: bool,
) -> None:
    up_content = git_show(upstream_ref, "antora-playbook.yml")
    if not up_content:
        return

    ja_name: str | None = None
    if os.path.exists("antora.yml"):
        with open("antora.yml", encoding="utf-8") as fh:
            for raw_line in fh:
                if raw_line.strip().startswith("name:"):
                    ja_name = raw_line.strip().split(":", 1)[1].strip()
                    break
    if not ja_name:
        return

    lines = up_content.rstrip("\n").split("\n")
    result: list[str] = []
    build_date_found = False

    in_asciidoc = False
    in_attrs = False
    attr_indent = "    "
    last_attr_idx = -1

    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip()) if stripped else -1

        if stripped.startswith("start_page:") and "::" in stripped:
            comp = stripped.split(":", 1)[1].strip().split("::")[0]
            if comp != ja_name:
                line = line.replace(f"{comp}::", f"{ja_name}::")

        result.append(line)

        if indent == 0 and stripped:
            if stripped == "asciidoc:" or stripped.startswith("asciidoc:"):
                in_asciidoc = True
                in_attrs = False
            else:
                if in_attrs and not build_date_found:
                    result.insert(last_attr_idx + 1, f"{attr_indent}build-date: '@'")
                    build_date_found = True
                in_asciidoc = False
                in_attrs = False
            continue

        if in_asciidoc and not in_attrs and stripped.startswith("attributes:"):
            in_attrs = True
            continue

        if in_attrs and stripped and indent > 0:
            attr_indent = " " * indent
            last_attr_idx = len(result) - 1
            if stripped.startswith("build-date:"):
                if stripped != "build-date: '@'":
                    result[-1] = f"{attr_indent}build-date: '@'"
                build_date_found = True

    if in_attrs and not build_date_found:
        result.insert(last_attr_idx + 1, f"{attr_indent}build-date: '@'")

    new_content = "\n".join(result)
    if not new_content.endswith("\n"):
        new_content += "\n"

    current = ""
    if os.path.exists("antora-playbook.yml"):
        with open("antora-playbook.yml", encoding="utf-8") as fh:
            current = fh.read()

    if new_content != current:
        if not dry_run:
            with open("antora-playbook.yml", "w", encoding="utf-8") as fh:
                fh.write(new_content)
        print("PLAYBOOK    antora-playbook.yml: updated from upstream")
        stats["playbook_updated"] = True


# ---------------------------------------------------------------------------
# Module asset sync  (step 7i/7j)
# ---------------------------------------------------------------------------


# CI (.github/workflows/main.yml) が main への push ごとに生成してコミットする
# 日本語版の PDF。upstream には存在しないが、同期で削除してはいけない。
_JA_GENERATED_ASSETS = frozenset({
    "modules/appendix/attachments/ocp-virt-cookbook_ja.pdf",
})


def _sync_module_assets(
    module_path: str,
    upstream_ref: str,
    stats: dict,
    dry_run: bool,
) -> None:
    """Compare attachments/ and images/ with upstream and sync."""
    for sub in ("attachments", "images"):
        prefix = os.path.join(module_path, sub)

        up_files = set(git_ls_tree(upstream_ref, prefix + "/"))

        local_files: set[str] = set()
        if os.path.isdir(prefix):
            for root, _dirs, files in os.walk(prefix):
                for fname in files:
                    local_files.add(os.path.join(root, fname))

        label = "IMAGE SYNC" if sub == "images" else "ASSET SYNC"

        # copy / update from upstream
        for fpath in sorted(up_files):
            up_bytes = git_show_binary(upstream_ref, fpath)
            if up_bytes is None:
                continue
            if os.path.exists(fpath):
                with open(fpath, "rb") as fh:
                    if fh.read() == up_bytes:
                        continue
                action = "updated from upstream"
            else:
                action = "copied from upstream"
            if not dry_run:
                os.makedirs(os.path.dirname(fpath), exist_ok=True)
                with open(fpath, "wb") as fh:
                    fh.write(up_bytes)
            print(f"{label}  {fpath}: {action}")
            stats["assets_updated"] += 1

        # delete local files absent from upstream (JA で生成するファイルは除く)
        for fpath in sorted(local_files):
            if fpath not in up_files and os.path.normpath(fpath) not in _JA_GENERATED_ASSETS:
                if not dry_run:
                    os.remove(fpath)
                print(f"{label}  {fpath}: deleted (not in upstream)")
                stats["assets_deleted"] += 1


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="翻訳対象のブロックを API で翻訳するが、ファイルへの書き込み・"
        "ブランチ作成・sync-mark の実行を行わない。訳文は表示せず、"
        "処理したブロック ID だけを表示する (API の料金はかかる)",
    )
    parser.add_argument(
        "--model",
        default=None,
        help=f"Gemini モデル (デフォルト: {_DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--thinking-level",
        choices=["low", "medium", "high", "none"],
        default=_DEFAULT_THINKING_LEVEL,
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
        help="中断した翻訳を再開する。既存のブランチに切り替え、"
        "翻訳済みファイルをスキップして続行する",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=[],
        help="処理対象のファイルまたはディレクトリ (省略時: 全管理ファイル)",
    )
    args = parser.parse_args()

    # ---- validate Gemini ----
    global _thinking_level
    _thinking_level = None if args.thinking_level == "none" else args.thinking_level
    gemini_info = _validate_gemini(args.model)

    # ---- check manifest ----
    if not os.path.exists(MANIFEST_PATH):
        print(
            "Error: manifest.json not found. Run sync-init.py first.",
            file=sys.stderr,
        )
        sys.exit(1)

    # ---- install SIGINT handler ----
    if not args.dry_run:
        signal.signal(signal.SIGINT, _sigint_handler)

    # ---- resume or fresh start ----
    progress: dict = {}
    if args.resume:
        progress = _load_progress()
        if not progress:
            print(
                "Error: Progress file not found. "
                "The previous run may have completed successfully.",
                file=sys.stderr,
            )
            sys.exit(1)
        branch = progress["branch"]
        if not git_branch_exists(branch):
            print(
                f"Error: Branch '{branch}' not found. "
                "Run without --resume to start a new translation.",
                file=sys.stderr,
            )
            sys.exit(1)
        subprocess.run(
            ["git", "switch", branch],
            capture_output=True, check=True,
        )
        completed_count = len(progress.get("completed_files", []))
        print(
            f"RESUME      Resuming on branch '{branch}' "
            f"({completed_count} files already completed)"
        )
    else:
        # ---- step 1: working directory clean ----
        if not args.dry_run:
            if not git_status_clean():
                print(
                    "Error: Working directory has uncommitted changes. "
                    "Commit or stash them first.",
                    file=sys.stderr,
                )
                sys.exit(1)

        # ---- step 2: create branch ----
        branch = args.branch or f"translate/{datetime.date.today().isoformat()}"
        if not args.dry_run:
            if git_branch_exists(branch):
                print(
                    f"Error: Branch '{branch}' already exists. "
                    "Use --resume to continue, or --branch to specify "
                    "a different name.",
                    file=sys.stderr,
                )
                sys.exit(1)
            start = git_current_branch()
            git_switch_create_branch(branch, start)
            print(f"BRANCH      Created branch '{branch}' from {start}")

    # manifest は再開先・新規ブランチへの切り替えが済んでから読み込む。
    # 切り替え前に読むと、起動時のブランチ (例: main) の古い manifest で
    # 翻訳ブランチの記録を上書きしてしまう。
    manifest = load_manifest()

    # ---- step 3: inline sync-check ----
    if args.resume and progress.get("sync_check_done"):
        print("CHECKED     sync-check skipped (already done)")
        files_changed = 0
    else:
        files_changed = _sync_check_inline(manifest, UPSTREAM_REF)
        print(
            f"CHECKED     sync-check.py executed "
            f"(fetched upstream, {files_changed} files with changes)"
        )
        if not args.dry_run:
            progress = progress or _init_progress(branch, gemini_info[1])
            progress["sync_check_done"] = True
            _save_progress(progress)

    if not args.dry_run:
        save_manifest(manifest)
        if not progress:
            progress = _init_progress(branch, gemini_info[1])

    # ---- path filter helper ----
    def _in_scope(fpath: str) -> bool:
        if not args.paths:
            return True
        for p in args.paths:
            p_norm = p.rstrip("/")
            if fpath == p_norm or fpath.startswith(p_norm + "/"):
                return True
        return False

    # ---- prepare stats ----
    stats: dict = {
        "new_files": 0,
        "new_modules": 0,
        "deleted_files": 0,
        "deleted_modules": 0,
        "files_updated": 0,
        "blocks_translated": 0,
        "code_copied": 0,
        "blocks_removed": 0,
        "assets_copied": 0,
        "assets_updated": 0,
        "assets_deleted": 0,
        "nav_synced": 0,
        "antora_updated": False,
    }
    skipped: list[tuple[str, str]] = []

    upstream_commit = git_rev_parse(UPSTREAM_REF)

    # ---- step 4: new files / modules ----
    new_files, new_modules = _detect_new(manifest, UPSTREAM_REF)
    if args.paths:
        new_files = [f for f in new_files if _in_scope(f)]
        new_modules = [m for m in new_modules if _in_scope(m)]

    completed_files = set(progress.get("completed_files", []))
    completed_modules = set(progress.get("completed_modules", []))
    # 今回の実行で書き出したファイル (翻訳に失敗したブロックがあっても含む)
    processed_files: set[str] = set()

    for mod in new_modules:
        if mod in completed_modules:
            print(f"SKIP        {mod}/ (already translated)")
            continue
        _create_new_module(
            mod, UPSTREAM_REF, upstream_commit, manifest,
            gemini_info, stats, skipped, args.dry_run,
            completed_files=completed_files,
            progress=progress,
        )
        if not args.dry_run:
            completed_modules.add(mod)
            progress["completed_modules"] = sorted(completed_modules)
            save_manifest(manifest)
            _save_progress(progress)

    for fpath in new_files:
        if fpath in completed_files:
            print(f"SKIP        {fpath} (already translated)")
            continue
        skipped_before = len(skipped)
        ok = _translate_new_file(
            fpath, UPSTREAM_REF, upstream_commit, manifest,
            gemini_info, stats, skipped, args.dry_run,
        )
        if ok:
            processed_files.add(fpath)
        if not args.dry_run:
            # 翻訳に失敗したブロックがあるファイルは完了扱いにしない
            # (--resume で再処理される。失敗ブロックは new のまま残る)
            if ok and len(skipped) == skipped_before:
                completed_files.add(fpath)
            progress["completed_files"] = sorted(completed_files)
            save_manifest(manifest)
            _save_progress(progress)

    # ---- step 5: deleted files / modules ----
    del_files, del_modules = _detect_deleted(manifest, UPSTREAM_REF)
    if args.paths:
        del_files = [f for f in del_files if _in_scope(f)]
        del_modules = [m for m in del_modules if _in_scope(m)]

    for fpath in del_files:
        _delete_file(fpath, manifest, stats, args.dry_run)

    for mod in del_modules:
        _delete_module(mod, manifest, stats, args.dry_run)

    if not args.dry_run:
        save_manifest(manifest)

    # ---- step 6: find files with changes ----
    # ブロックの状態に変化がなくても、upstream がスナップショットと異なる
    # ファイル (空行の増減などレイアウトだけの変更) も処理する。JA の空行を
    # EN に合わせ直し、sync-mark でスナップショットを更新するため。
    def _has_changes(path: str) -> bool:
        entry = manifest["files"][path]
        if any(
            b["status"] in ("outdated", "new", "removed")
            for b in entry["blocks"].values()
        ):
            return True
        if "/pages/" not in path:
            return False
        snap_file = os.path.join(ORIGINALS_DIR, path)
        if not os.path.exists(snap_file) or not os.path.exists(path):
            return False
        up = git_show(UPSTREAM_REF, entry.get("upstream_path", path))
        if up is None:
            return False
        with open(snap_file, encoding="utf-8") as fh:
            return fh.read() != up

    files_to_process = [
        (path, manifest["files"][path])
        for path in sorted(manifest["files"])
        if _in_scope(path) and _has_changes(path)
    ]

    has_work = bool(
        files_to_process
        or new_files
        or new_modules
        or del_files
        or del_modules
    )
    if not has_work:
        print("\nNo outdated or new blocks found. Nothing to translate.")
        return

    # ---- step 7: process each file with changes ----
    for rel_path, file_entry in files_to_process:
        if rel_path in completed_files:
            print(f"SKIP        {rel_path} (already translated)")
            continue
        skipped_before = len(skipped)
        ok = _process_file(
            rel_path, file_entry, UPSTREAM_REF,
            gemini_info, stats, skipped, args.dry_run,
        )
        if ok:
            processed_files.add(rel_path)
        if not args.dry_run:
            # 処理できなかったファイルや翻訳に失敗したブロックがある
            # ファイルは完了扱いにしない (--resume で再処理される)
            if ok and len(skipped) == skipped_before:
                completed_files.add(rel_path)
            progress["completed_files"] = sorted(completed_files)
            save_manifest(manifest)
            _save_progress(progress)

    # ---- step 7i/7j: asset sync for all managed modules ----
    all_mods = _upstream_modules(UPSTREAM_REF) & _ja_modules()
    for mod in sorted(all_mods):
        _sync_module_assets(mod, UPSTREAM_REF, stats, args.dry_run)

    # ---- step 8: nav.adoc sync ----
    for mod in sorted(all_mods):
        _sync_nav(
            mod, UPSTREAM_REF, gemini_info, stats, skipped, args.dry_run,
        )

    # ---- step 9: antora.yml sync ----
    _sync_antora_yml(UPSTREAM_REF, stats, args.dry_run)

    # ---- step 9a: antora-playbook.yml sync ----
    _sync_antora_playbook_yml(UPSTREAM_REF, stats, args.dry_run)

    # ---- step 10: 用語の自動修正と format (順序は _lib/formatting.py で定義) ----
    # 用語の自動修正 (_TERM_FIXES) は今回翻訳したファイルだけに当てる。
    # 置き換えた英語の前後のスペースは、続く format で入る。
    if not args.dry_run:
        term_targets = sorted(
            p for p in (completed_files | processed_files)
            if os.path.exists(p)
        )
        term_fixed = fix_paths(term_targets, _TERM_FIXES, _COMMENT_LANGS)
        for path, count in sorted(term_fixed.items()):
            print(f"TERMFIX     {path} ({count} replaced)")
        formatted = format_paths(["modules"])
        print(
            f"FORMATTED   {len(formatted)} files "
            "(fullwidth parens, JA/Latin spacing)"
        )
        _report_term_issues(term_targets)

    # ---- step 10a: postprocess admonition/heading fixes ----
    if not args.dry_run:
        current = {
            path: manifest["files"][path].get("upstream_path", path)
            for path in (completed_files | processed_files)
            if path in manifest["files"]
        }
        fixed_count = _postprocess_admonitions_and_headings(
            UPSTREAM_REF, current
        )
        if fixed_count:
            print(
                f"POSTFIX     {fixed_count} files corrected "
                "(admonition/heading glossary)"
            )

    # ---- step 10b: setext 形式の見出しになる行の後に [source,text] を補う ----
    # 行の長さで決まるため、書式整形と見出しの補正の後に行う (SYNC-SPEC 9.36)
    if not args.dry_run:
        for path in sorted(completed_files | processed_files):
            if os.path.exists(path):
                up_path = manifest["files"].get(path, {}).get("upstream_path", path)
                _guard_setext_titles_in_file(path, git_show(UPSTREAM_REF, up_path))

    # ---- step 11: sync-mark ----
    # 今回 (と --resume 前の実行) で翻訳を完了したファイルだけを synced にする。
    # 範囲外のファイルや、翻訳に失敗したブロックを含むファイルは未反映のまま
    # 残し、次回の sync-check で再検出されるようにする。
    files_with_skips = {path for path, _ in skipped}
    mark_targets = completed_files - files_with_skips
    if not args.dry_run:
        _sync_mark_inline(manifest, UPSTREAM_REF, only=mark_targets)
        save_manifest(manifest)
        print(f"MARKED      {len(mark_targets)} files marked as synced")
    if skipped:
        print(f"\nSkipped blocks ({len(skipped)}):")
        for path, bid in skipped:
            print(f"  {path}: {bid}")
        print(
            f"{len(files_with_skips)} files still have untranslated blocks "
            "(left as pending). Re-run with --resume to retry them."
        )
    elif not args.dry_run:
        _delete_progress()

    # ---- step 12: summary ----
    parts_list: list[str] = []
    if stats["new_files"]:
        parts_list.append(f"{stats['new_files']} new files translated")
    if stats["files_updated"]:
        parts_list.append(f"{stats['files_updated']} files updated")
    if stats["blocks_translated"]:
        parts_list.append(
            f"{stats['blocks_translated']} blocks translated"
        )
    if stats["code_copied"]:
        parts_list.append(f"{stats['code_copied']} code blocks copied")
    if stats["blocks_removed"]:
        parts_list.append(f"{stats['blocks_removed']} blocks removed")
    if stats["assets_copied"]:
        parts_list.append(f"{stats['assets_copied']} assets copied")
    if stats["assets_updated"]:
        parts_list.append(
            f"{stats['assets_updated']} attachments updated"
        )
    if stats["assets_deleted"]:
        parts_list.append(f"{stats['assets_deleted']} assets deleted")
    if stats["deleted_files"]:
        parts_list.append(f"{stats['deleted_files']} files deleted")
    if stats["deleted_modules"]:
        parts_list.append(f"{stats['deleted_modules']} modules deleted")

    if parts_list:
        print()
        print(", ".join(parts_list))

    if not args.dry_run:
        print()
        print("Review your changes:")
        print("  git diff")
        print("  git diff --stat")
        print("When satisfied, commit and push manually.")


if __name__ == "__main__":
    main()
