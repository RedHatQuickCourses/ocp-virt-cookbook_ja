#!/usr/bin/env python3
"""用語の自動修正と検査、text 系コードブロックの訳の保持、nav.adoc の順序のテスト。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOL_ROOT not in sys.path:
    sys.path.insert(0, _TOOL_ROOT)

from _lib.terms import apply_fixes, find_issues  # noqa: E402

from .test_sync_e2e import EN, PAGE, _FakeAI, _Repos, _run_main  # noqa: E402
from .test_sync_e2e import JA_FULL as JA  # noqa: E402


def _load_sync_translate():
    spec = importlib.util.spec_from_file_location(
        "sync_translate", os.path.join(_TOOL_ROOT, "sync-translate.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


st = _load_sync_translate()


def _fix(text: str) -> str:
    return apply_fixes(text, st._TERM_FIXES, st._COMMENT_LANGS)[0]


def _issues(text: str):
    return find_issues(text, st._TERM_FIXES, st._TERM_CHECKS, st._COMMENT_LANGS)


def _init(r: _Repos, en: str, ja: str) -> None:
    r.commit(r.up, {PAGE: en})
    r.commit(r.ja, {PAGE: ja})
    r.run_script("sync-init.py", PAGE)
    r.commit(r.ja, {}, "init manifest")


class TestTermFixes(unittest.TestCase):
    """_TERM_FIXES: 日本語の本文だけを直す。"""

    def test_katakana_terms_in_prose(self):
        self.assertEqual(
            _fix("コントロールプレーンノードとワーカーノードを確認します。"),
            "Control Plane Node と Worker Node を確認します。",
        )
        self.assertEqual(_fix("レイヤー 2 のネットワーク"), "Layer 2 のネットワーク")
        self.assertEqual(_fix("仮想化 Operator を入れます。"),
                         "Virtualization Operator を入れます。")
        self.assertEqual(_fix("VM がエビクトされます。エビクション戦略を見ます。"),
                         "VM が Evict されます。Eviction Strategy を見ます。")
        self.assertEqual(_fix("名前空間を作成し、プローブを削除します。"),
                         "namespace を作成し、Probe を削除します。")

    def test_rules_that_depend_on_each_other_settle_in_one_call(self):
        # 「オペレーター」の規則が先に当たっても Virtualization Operator になる
        self.assertEqual(_fix("仮想化オペレーターを入れます。"),
                         "Virtualization Operator を入れます。")
        self.assertEqual(_fix("virtualization オペレーターを入れます。"),
                         "Virtualization Operator を入れます。")

    def test_english_forms_in_japanese_lines(self):
        self.assertEqual(
            _fix("control plane nodes と worker nodes を見ます。"),
            "Control Plane Node と Worker Node を見ます。",
        )
        self.assertEqual(_fix("Namespaces を一覧します。"), "namespaces を一覧します。")
        # ロール名の Namespace Admin は小文字にしない
        text = "* **Namespace Admin**: 特定の namespace 内の VM を管理できる"
        self.assertEqual(_fix(text), text)
        self.assertEqual(_issues(text), [])
        self.assertEqual(_fix("reclaim policies を確認します。"),
                         "Reclaim Policy を確認します。")

    def test_names_that_stay_as_written(self):
        for text in (
            "OpenShift Virtualization Operator を入れます。",
            "クラスタリングを使います。",
        ):
            self.assertEqual(_fix(text), text)

    def test_pod_affinity(self):
        for text in ("PodAffinity ルール", "pod affinity ルール", "Pod affinity ルール",
                     "Pod アフィニティー ルール", "ポッドアフィニティ ルール"):
            self.assertEqual(_fix(text), "Pod Affinity ルール", text)
        self.assertEqual(_fix("NodeAffinity、PodAffinity/Anti-Affinity rule を説明します"),
                         "Node Affinity、Pod Affinity/Anti-Affinity rule を説明します")
        # フィールド名と Pod Anti-Affinity は別のもの
        for text in ("podAffinity を使います", "PodAffinityTerm を使います",
                     "Pod Anti-Affinity を使います"):
            self.assertEqual(_fix(text), text)

    def test_pod_anti_affinity(self):
        for text in ("PodAnti-Affinity を使います", "pod anti-affinity を使います",
                     "Pod anti-affinity を使います", "PodAntiAffinity を使います",
                     "Pod アンチアフィニティーを使います", "ポッドアンチアフィニティを使います"):
            self.assertEqual(_fix(text), "Pod Anti-Affinity を使います", text)
        # フィールド名とファイル名は直さない
        for text in ("podAntiAffinity を使います",
                     "vm-pod-anti-affinity.yaml をダウンロードします"):
            self.assertEqual(_fix(text), text)

    def test_namespace_selector(self):
        for text in ("namespace セレクターはネットワークをまたげません",
                     "Namespace セレクターはネットワークをまたげません",
                     "名前空間セレクターはネットワークをまたげません",
                     "namespace selector はネットワークをまたげません",
                     "Namespace selectors はネットワークをまたげません",
                     "Namespace Selector はネットワークをまたげません",
                     "namespace Selector はネットワークをまたげません",
                     "NamespaceSelector はネットワークをまたげません",
                     "ネームスペースセレクタはネットワークをまたげません"):
            self.assertEqual(_fix(text), "namespace selector はネットワークをまたげません", text)
        # namespace も小文字。フィールド名は直さない
        self.assertEqual(_fix("Namespace を作成します"), "namespace を作成します")
        for text in ("namespaceSelector を使います", "namespace を選択します",
                     "namespace selector はネットワークをまたげません"):
            self.assertEqual(_fix(text), text)

    def test_node_selector(self):
        for text in ("NodeSelector の使用方法", "node selector の使用方法",
                     "Node selectors の使用方法", "ノードセレクターの使用方法",
                     "ノードセレクタの使用方法"):
            self.assertEqual(_fix(text), "Node Selector の使用方法", text)
        self.assertEqual(_fix("# NNCP NodeSelectorを確認"), "# NNCP Node Selector を確認")
        # フィールド名とハイフンでつないだ形は直さない
        for text in ("nodeSelector を追加します", "nodeSelectorTerms を使います",
                     "NodeSelectorTerms を使います",
                     "openshift.io/node-selector を確認します"):
            self.assertEqual(_fix(text), text)

    def test_anti_affinity(self):
        for text, expected in (
            ("アンチアフィニティールールを考慮します", "Anti-Affinity ルールを考慮します"),
            ("anti-affinity ルールを使います", "Anti-Affinity ルールを使います"),
            ("Anti-affinity を使用したノード配置", "Anti-Affinity を使用したノード配置"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # Pod Anti-Affinity とフィールド名は別のもの
        for text in ("Pod Anti-Affinity を使います", "podAntiAffinity を使います"):
            self.assertEqual(_fix(text), text)

    def test_affinity(self):
        for text, expected in (
            ("ノード配置とアフィニティ", "ノード配置と Affinity"),
            ("affinity ルールを使います", "Affinity ルールを使います"),
            ("Selector、Affinity、Anti-Affinity を使います",
             "Selector、Affinity、Anti-Affinity を使います"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # カーネルの affinity mask とフィールド名は別のもの
        for text in ("IRQ アフィニティマスクを確認します", "IRQ affinity mask を確認します",
                     "spec.affinity を確認します"):
            self.assertEqual(_fix(text), text)

    def test_node_affinity(self):
        for text in ("NodeAffinity を使います", "node affinity を使います",
                     "Node affinity を使います", "ノードアフィニティーを使います",
                     "ノードアフィニティを使います", "Node アフィニティーを使います"):
            self.assertEqual(_fix(text), "Node Affinity を使います", text)
        self.assertEqual(_fix("# virt-controller の NodeAffinity を表示"),
                         "# virt-controller の Node Affinity を表示")
        # フィールド名は直さない
        for text in ("nodeAffinity を使います", "NodeAffinityTerm を使います"):
            self.assertEqual(_fix(text), text)

    def test_selector(self):
        for text, expected in (
            ("Service のセレクターが VM のラベルと一致していない",
             "Service の Selector が VM のラベルと一致していない"),
            ("Pod のラベルがポリシーセレクターと一致しています",
             "Pod のラベルがポリシー Selector と一致しています"),
            ("Service selector が一致していることを確認します",
             "Service Selector が一致していることを確認します"),
            ("selectors を確認します", "Selector を確認します"),
            ("Selectors を確認します", "Selector を確認します"),
            ("セレクタを確認します", "Selector を確認します"),
            # 複合語は専用の規則で直す
            ("ノードセレクターを確認します", "Node Selector を確認します"),
            ("namespace セレクターを確認します", "namespace selector を確認します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # フィールド名とオプションは直さない
        for text in ("deviceSelector を確認します", "--selector を指定します"):
            self.assertEqual(_fix(text), text)

    def test_device_selector(self):
        for text in ("デバイスセレクターが一致しません", "デバイス Selector が一致しません",
                     "デバイスセレクタが一致しません", "Device selector が一致しません",
                     "device selectors が一致しません", "DeviceSelector が一致しません"):
            self.assertEqual(_fix(text), "Device Selector が一致しません", text)
        # フィールド名は直さない
        for text in ("deviceSelector パスを確認します", "pciDeviceSelector を確認します",
                     "deviceSelector.paths を確認します"):
            self.assertEqual(_fix(text), text)

    def test_label_selector(self):
        for text in ("ラベルセレクターを確認します", "ラベル Selector を確認します",
                     "label selector を確認します", "Label selectors を確認します",
                     "LabelSelector を確認します"):
            self.assertEqual(_fix(text), "Label Selector を確認します", text)
        self.assertEqual(_fix("Anti-Affinity のラベル Selector が VM ラベルと一致していない"),
                         "Anti-Affinity の Label Selector が VM ラベルと一致していない")
        # フィールド名、ハイフンでつないだ形、別の語が続くものは直さない
        for text in ("labelSelector を確認します", "--label-selector を指定します",
                     "ラベル SelectorTerms を確認します"):
            self.assertEqual(_fix(text), text)

    def test_pod_selector(self):
        for text in ("Pod セレクターを確認します", "ポッドセレクタを確認します",
                     "pod selector を確認します", "Pod selectors を確認します",
                     "PodSelector を確認します"):
            self.assertEqual(_fix(text), "Pod Selector を確認します", text)
        self.assertEqual(_fix("podSelector を確認します"), "podSelector を確認します")

    def test_eviction_policy(self):
        for text in ("退避ポリシーを確認します", "エビクションポリシーを確認します",
                     "エビクション ポリシーを確認します", "eviction policy を確認します",
                     "Eviction policies を確認します", "Eviction ポリシーを確認します"):
            self.assertEqual(_fix(text), "Eviction Policy を確認します", text)
        self.assertEqual(_fix("VM のデフォルトの退避ポリシーであり、VM を退避させません。"),
                         "VM のデフォルトの Eviction Policy であり、VM を退避させません。")
        # Eviction Strategy と Eviction はこれまでどおり
        self.assertEqual(_fix("エビクション戦略とエビクションを確認します"),
                         "Eviction Strategy と Eviction を確認します")

    def test_single_worker_cluster(self):
        self.assertEqual(_fix("シングルワーカークラスターでは `None` です。"),
                         "単一の Worker Node を持つクラスターでは `None` です。")
        self.assertEqual(_fix("シングル ワーカー クラスタの場合"),
                         "単一の Worker Node を持つクラスターの場合")

    def test_multi_worker_cluster(self):
        self.assertEqual(_fix("マルチワーカークラスターでは `LiveMigrate` です。"),
                         "複数の Worker Node を持つクラスターでは `LiveMigrate` です。")
        self.assertEqual(_fix("マルチ ワーカー クラスタの場合"),
                         "複数の Worker Node を持つクラスターの場合")

    def test_export_pod(self):
        for text in ("エクスポート Pod を起動します", "エクスポートPodを起動します",
                     "エクスポートポッドを起動します", "export pod を起動します",
                     "Export pods を起動します", "エクスポート Pods を起動します"):
            self.assertEqual(_fix(text), "Export Pod を起動します", text)
        # 動詞のエクスポート、ほかの語、ハイフンでつないだ名前は直さない
        for text in ("VM をエクスポートします", "エクスポートコントローラーが起動します",
                     "virt-export-pod を確認します", "エクスポート PodSpec を確認します"):
            self.assertEqual(_fix(text), text)

    def test_launcher_stays_in_english(self):
        self.assertEqual(_fix("既存のランチャー Pod を確認します。"),
                         "既存の launcher Pod を確認します。")
        self.assertEqual(_fix("VM ランチャーのイベントを調査します。"),
                         "VM launcher のイベントを調査します。")
        self.assertEqual(_fix("ランチャーの `network-status` アノテーション"),
                         "launcher の `network-status` アノテーション")

    def test_cross_cluster_migration(self):
        for text in ("クラスター間マイグレーションのワークフロー",
                     "クラスター間のマイグレーションのワークフロー",
                     "クラスタ間マイグレーションのワークフロー",
                     "クロス クラスター マイグレーションのワークフロー",
                     "cross-cluster migration のワークフロー",
                     "Cross-Cluster Migration のワークフロー"):
            self.assertEqual(_fix(text), "クロスクラスターマイグレーションのワークフロー", text)
        self.assertEqual(_fix("分散ライブマイグレーション (クラスター間マイグレーション) を有効にします"),
                         "分散ライブマイグレーション (クロスクラスターマイグレーション) を有効にします")
        # 間にほかの語があるもの、ライブマイグレーション、移行は直さない
        for text in ("異なるクラスター間での VMI のマイグレーションを有効にします",
                     "クラスター間ライブマイグレーションを有効にします",
                     "クラスター間の移行を確認します",
                     "クロスクラスターマイグレーションのワークフロー"):
            self.assertEqual(_fix(text), text)

    def test_cross_cluster_mobility(self):
        for text in ("クラスター間モビリティのために使います", "クラスター間のモビリティのために使います",
                     "クラスター間の移動性のために使います", "クラスタ間モビリティーのために使います",
                     "クロスクラスターモビリティのために使います",
                     "cross-cluster mobility のために使います",
                     "Cross-Cluster Mobility のために使います"):
            self.assertEqual(_fix(text), "クラスター間での VM の移動のために使います", text)
        self.assertEqual(_fix("VM を Cross-Cluster Mobility のためにエクスポートします"),
                         "VM をクラスター間での VM の移動のためにエクスポートします")
        # ほかの mobility は別のもの
        for text in ("ネットワークが MAC モビリティをサポートしている必要があります",
                     "ワークロードのモビリティを必要とするシナリオ",
                     "クラスター間での VM の移動のために使います"):
            self.assertEqual(_fix(text), text)

    def test_expected_output(self):
        """Expected output は「出力例」と意訳する。"""
        self.assertEqual(_fix(".想定される出力"), ".出力例")
        self.assertEqual(_fix("期待される出力:"), "出力例:")
        self.assertEqual(_fix("**期待される出力:**"), "**出力例:**")
        self.assertEqual(_fix(".Intel での期待される出力"), ".Intel での出力例")
        self.assertEqual(_fix("初回適用時の想定出力:"), "初回適用時の出力例:")
        self.assertEqual(_fix("成功した場合に期待される出力:"), "成功した場合の出力例:")
        self.assertEqual(_fix("期待される出力には `Running` が表示されます。"),
                         "出力例には `Running` が表示されます。")
        self.assertEqual(_fix("想定される出力例:"), "出力例:")
        self.assertEqual(_fix("出力例:"), "出力例:")

    def test_long_vowel_style(self):
        self.assertEqual(_fix("クラスタ内のサーバとユーザ"), "クラスター内のサーバーとユーザー")
        self.assertEqual(_fix("メモリーとプライマリーのインタフェース"),
                         "メモリとプライマリのインターフェース")

    def test_lines_without_japanese_are_untouched(self):
        text = "The control plane nodes run here.\n"
        self.assertEqual(_fix(text), text)

    def test_code_and_references_are_untouched(self):
        text = (
            "`名前空間` と link:https://example.com/コントロールプレーン[説明] と "
            "xref:ワーカーノード.adoc[ワーカーノード] と「control plane」\n"
            "\n"
            "[source,text]\n"
            "----\n"
            "## ワーカーノード一覧\n"
            "----\n"
            "\n"
            "[source,bash]\n"
            "----\n"
            "echo コントロールプレーン  # ワーカーノードで実行\n"
            "----\n"
        )
        self.assertEqual(
            _fix(text),
            text.replace("[ワーカーノード]", "[Worker Node]")
                .replace("# ワーカーノードで実行", "# Worker Node で実行"),
        )

    def test_shorthand_anchor_is_untouched(self):
        # [#id] は [[id]] と同じアンカーの宣言。直すと <<id>> のリンクが切れる
        text = "[#ワーカーノード]\n== 見出し\n\nワーカーノードの説明。<<ワーカーノード>> を参照。\n"
        self.assertEqual(_fix(text), text.replace("ワーカーノードの説明", "Worker Node の説明"))
        self.assertEqual([i.found for i in _issues(text)], ["ワーカーノード"])

    def test_double_backtick_code_is_untouched(self):
        self.assertEqual(_fix("``kind: Namespace`` を名前空間に作成します。"),
                         "``kind: Namespace`` を namespace に作成します。")

    def test_hash_inside_quotes_is_not_a_comment(self):
        text = (
            "[source,bash]\n----\n"
            'echo "status # ワーカーノード"\n'
            'echo "say \\"hello # 名前空間\\""\n'
            "echo \\# 名前空間\n"
            "echo 'a # コントロールプレーン'  # ワーカーノードで実行\n"
            "----\n"
        )
        self.assertEqual(_fix(text), text.replace(
            "# ワーカーノードで実行", "# Worker Node で実行"))

    def test_heading_is_reported_not_fixed(self):
        text = "== ワーカーノードの確認\n\nワーカーノードを見ます。\n"
        self.assertEqual(_fix(text), "== ワーカーノードの確認\n\nWorker Node を見ます。\n")
        kinds = [(i.line, i.kind) for i in _issues(text)]
        self.assertEqual(kinds, [(1, "heading"), (3, "fix")])
        self.assertEqual([(i.line, i.kind) for i in _issues(_fix(text))], [(1, "heading")])

    def test_fixing_twice_changes_nothing(self):
        once, count = apply_fixes("ワーカーノードとレイヤー 3", st._TERM_FIXES, st._COMMENT_LANGS)
        self.assertEqual(count, 2)
        self.assertEqual(apply_fixes(once, st._TERM_FIXES, st._COMMENT_LANGS)[1], 0)


class TestTermChecks(unittest.TestCase):
    """_TERM_CHECKS: 直さずに報告する。"""

    def test_reported(self):
        issues = _issues("マルチネットワークポリシーとストレージクラスを使います。")
        self.assertEqual([(i.found, i.kind) for i in issues],
                         [("マルチネットワークポリシー", "check"), ("ストレージクラス", "check")])

    def test_access_mode_and_volume_mode(self):
        for text, expected in (
            ("PVC のアクセスモードを確認します", "PVC の Access Mode を確認します"),
            ("RWX アクセスモードをサポートします", "RWX Access Mode をサポートします"),
            ("access modes を確認します", "Access Mode を確認します"),
            ("Access mode を確認します", "Access Mode を確認します"),
            ("ボリュームモードとアクセスモードの組み合わせ", "Volume Mode と Access Mode の組み合わせ"),
            ("`Block` ボリュームモードのみ", "`Block` Volume Mode のみ"),
            ("volume modes を確認します", "Volume Mode を確認します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # フィールド名と英語だけの引用は直さない
        for text in ("accessModes と volumeMode を指定します",
                     "イベントに「DataVolume.storage spec is missing accessMode and volumeMode, "
                     "cannot get access mode from StorageProfile」と表示されます"):
            self.assertEqual(_fix(text), text)

    def test_vm_and_vmi_spec(self):
        for text, expected in (
            ("VM の仕様にパッチを適用します", "VM spec にパッチを適用します"),
            ("VMの仕様が `policy: require` を使用しています", "VM spec が `policy: require` を使用しています"),
            ("VM 仕様を手動で書き直します", "VM spec を手動で書き直します"),
            ("VM スペックの CPU セクション", "VM spec の CPU セクション"),
            ("VM のスペックを確認します", "VM spec を確認します"),
            ("VMI 仕様に反映されています", "VMI spec に反映されています"),
            ("VMI の仕様を確認します", "VMI spec を確認します"),
            ("VMI スペックを確認します", "VMI spec を確認します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # 仕様書、英語の表記 (見出しの VM Spec を含む)、ほかの仕様、別の語は直さない
        for text in ("VM の仕様書を確認します", "VM specs を確認します",
                     "Model Context Protocol 仕様", "VM spec を確認します",
                     "VMI spec を確認します", "VM のリソース仕様を確認します",
                     "KubeVMI 仕様", "VM Spec を確認します"):
            self.assertEqual(_fix(text), text)

    def test_template_pod_and_hyperconverged_spec(self):
        for text, expected in (
            ("VM テンプレートスペック内の `networks`", "VM template spec 内の `networks`"),
            ("VM テンプレートの仕様を確認します", "VM template spec を確認します"),
            ("Pod スペック (`spec.template.spec`) で設定します",
             "Pod spec (`spec.template.spec`) で設定します"),
            ("virt-launcher Pod の仕様を確認します", "virt-launcher Pod spec を確認します"),
            ("ポッドのスペックを確認します", "Pod spec を確認します"),
            ("pod spec を確認します", "Pod spec を確認します"),
            ("最小限の HyperConverged スペックは", "最小限の HyperConverged spec は"),
            ("HyperConverged の仕様を確認します", "HyperConverged spec を確認します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # ほかのテンプレート、Pod の spec、英語の複数形、ハードウェアのスペックは直さない
        for text in ("テンプレートの仕様を確認します", "Pod の spec を確認します",
                     "pod specs を確認します", "CPU や RAM スペック",
                     "VM template spec を確認します", "HyperConverged spec を確認します"):
            self.assertEqual(_fix(text), text)

    def test_guest_agent(self):
        for text, expected in (
            ("QEMU guest agent をインストールします", "QEMU Guest Agent をインストールします"),
            ("guest agent が実行されていません", "Guest Agent が実行されていません"),
            ("Guest agent のステータス:", "Guest Agent のステータス:"),
            ("guest agents を確認します", "Guest Agent を確認します"),
            ("QEMU ゲストエージェントをインストールします", "QEMU Guest Agent をインストールします"),
            ("ゲスト エージェントの接続", "Guest Agent の接続"),
            ("xref:getting-started:installing-qemu-guest-agent.adoc[QEMU guest agent のインストール] を参照",
             "xref:getting-started:installing-qemu-guest-agent.adoc[QEMU Guest Agent のインストール] を参照"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # パッケージ名、サービス名、インラインコード、フィールド名は直さない
        for text in ("qemu-guest-agent パッケージをインストールします",
                     "`systemctl status qemu-guest-agent` を実行します",
                     "`guest agent` と表示されます",
                     "guestAgent フィールドを確認します",
                     "QEMU Guest Agent を使います"):
            self.assertEqual(_fix(text), text)

    def test_service_account(self):
        for text, expected in (
            ("サービスアカウントを作成します", "Service Account を作成します"),
            ("`pipeline` サービスアカウントに付与します", "`pipeline` Service Account に付与します"),
            ("default サービスアカウントにバインドします", "default Service Account にバインドします"),
            ("2 つのドライバーサービスアカウント", "2 つのドライバー Service Account"),
            ("サービス・アカウントを使用します", "Service Account を使用します"),
            ("service accounts を使用します", "Service Account を使用します"),
            ("ServiceAccounts を作成します", "ServiceAccount を作成します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # リソース種別、フィールド名、CLI の引数、インラインコードは直さない
        for text in ("コントローラーの ServiceAccount を作成します",
                     "`serviceAccount.create=false` 設定により",
                     "serviceAccountName を指定します",
                     "system:serviceaccount:ns:default として確認します",
                     "`service account` と表示されます",
                     "Service Account を使います"):
            self.assertEqual(_fix(text), text)

    def test_toleration(self):
        for text, expected in (
            ("VM に toleration を追加します", "VM に Toleration を追加します"),
            ("* Exists: toleration は同じキーを持つ任意の taint に一致します。",
             "* Exists: Toleration は同じキーを持つ任意の Taint に一致します。"),
            ("tolerations を追加します", "Toleration を追加します"),
            ("Tolerations を確認します", "Toleration を確認します"),
            ("トレレーションを追加します", "Toleration を追加します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # フィールド名、フィールドのパス、xref の対象、動詞の「許容」は直さない
        for text in ("`tolerations` フィールドに追加します",
                     "spec.template.spec.tolerations に追加します",
                     "tolerations.key を確認します",
                     "xref:vm-configuration:scheduling-tolerations-taints.adoc[スケジューリング] を参照",
                     "Taint を許容しない Pod", "Toleration を使います"):
            self.assertEqual(_fix(text), text)
        # 「容認」は直さずに報告する
        self.assertEqual([(i.found, i.kind) for i in _issues("一致する容認を設定します。")],
                         [("容認", "check")])

    def test_lvm_volume_group_and_thin_provisioning_pool(self):
        for text, expected in (
            ("# ノードの volume group を確認", "# ノードの Volume Group を確認"),
            ("* **`name: vg1`**: Volume group 名", "* **`name: vg1`**: Volume Group 名"),
            ("既存の volume groups を削除します", "既存の Volume Group を削除します"),
            ("ボリュームグループを拡張します", "Volume Group を拡張します"),
            ("thin provisioning pool の使用量", "Thin Provisioning Pool の使用量"),
            ("thin-provisioning pools を確認します", "Thin Provisioning Pool を確認します"),
            ("シンプロビジョニングプールを拡張します", "Thin Provisioning Pool を拡張します"),
            ("# thin pool が作成されたことを確認", "# Thin Pool が作成されたことを確認"),
            ("| LVM thin pool (ローカル NVMe)", "| LVM Thin Pool (ローカル NVMe)"),
            ("Thin pools の管理", "Thin Pool の管理"),
            ("# LVM シンプールの使用状況を取得", "# LVM Thin Pool の使用状況を取得"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # 略称、名前やオプション、インラインコード、別のリソース、すでに正しい表記は直さない
        for text in ("VG に空きがある場合",
                     "| LVM thin pool (local NVMe)",  # 日本語を含まない行は直さない
                     "--type thin-pool を指定します",
                     "`thin-pool-1` がアクティブです",
                     "`volume group` と表示されます",
                     "VolumeGroupSnapshot を作成します",
                     "Volume Group、Thin Provisioning Pool、Thin Pool を確認します"):
            self.assertEqual(_fix(text), text)

    def test_linux_and_ovs_bridge(self):
        for text, expected in (
            ("UDN、Linux ブリッジ、localnet", "UDN、Linux bridge、localnet"),
            ("|Linux ブリッジセカンダリー", "|Linux bridge セカンダリー"),
            ("xref:networking:linux-bridges.adoc[Linux Bridges] を参照してください",
             "xref:networking:linux-bridges.adoc[Linux bridge] を参照してください"),
            ("**Linux Bridge**: VM 向けの従来のブリッジネットワーク",
             "**Linux bridge**: VM 向けの従来のブリッジネットワーク"),
            ("カスタム OVS ブリッジを作成します", "カスタム OVS bridge を作成します"),
            ("Worker Node 上に OVS ブリッジマッピングが必要です",
             "Worker Node 上に OVS bridge mapping が必要です"),
            ("複数の OVS bridges を確認します", "複数の OVS bridge を確認します"),
            ("OVS Bridge の検証", "OVS bridge の検証"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # 種類やファイル名、インラインコード、すでに正しい表記は直さない
        for text in ("`type: linux-bridge` を指定します",
                     "type が ovs-bridge のインターフェース",
                     "xref:networking:ovs-bridge-troubleshooting.adoc[検証] を参照",
                     "`linux bridge 0` の短縮形",
                     "OVS bridge と Linux bridge の違い"):
            self.assertEqual(_fix(text), text)

    def test_primary_udn(self):
        for text, expected in (
            ("Layer 2 プライマリ UDN の結果は次のようになります。",
             "Layer 2 Primary UDN の結果は次のようになります。"),
            ("プライマリー UDN を作成します", "Primary UDN を作成します"),
            ("プライマリUDN ラベルを使用して", "Primary UDN ラベルを使用して"),
            ("デフォルトのクラスターネットワークまたは primary UDN) 上のトラフィック",
             "デフォルトのクラスターネットワークまたは Primary UDN) 上のトラフィック"),
            ("複数の primary UDNs を確認します", "複数の Primary UDN を確認します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # ラベル名、role の値、UDN が続かない語、インラインコード、日本語を含まない行、
        # すでに正しい表記は直さない
        for text in ("k8s.ovn.org/primary-user-defined-network ラベルを付けます",
                     "role: Primary の UDN を作成します",
                     "プライマリネットワークとして UDN を使用します",
                     "`primary UDN` と表示されます",
                     "Configure a primary UDN",
                     "Primary UDN を使用したワークロードのデプロイ"):
            self.assertEqual(_fix(text), text)

    def test_network_policy(self):
        for text, expected in (
            ("CUDN、network policy、ライブマイグレーションの動作",
             "CUDN、Network Policy、ライブマイグレーションの動作"),
            ("このトラフィックを制限する network policies がある場合",
             "このトラフィックを制限する Network Policy がある場合"),
            ("* **Network policies** は namespace 間で異なる場合があります",
             "* **Network Policy** は namespace 間で異なる場合があります"),
            ("xref:networking:network-policies-vms.adoc[VM の Network Policies] で説明します",
             "xref:networking:network-policies-vms.adoc[VM の Network Policy] で説明します"),
            ("ネットワークポリシーを適用します", "Network Policy を適用します"),
            ("ネットワーク ポリシーを確認します", "Network Policy を確認します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # リソース種別、ファイル名、別の語の multi-network policy、インラインコード、
        # 日本語を含まない行、すでに正しい表記は直さない
        for text in ("NetworkPolicy を作成します",
                     "AdminNetworkPolicy または BaselineAdminNetworkPolicy を使用します",
                     "xref:networking:network-policies-vms.adoc[] を参照してください",
                     "OVN-Kubernetes multi-network policy API が必要です",
                     "|Multi-network policy のみ",
                     "マルチネットワークポリシーを使用します",
                     "`network policy` と表示されます",
                     "|Network policy",
                     "Primary UDN への Network Policy の適用"):
            self.assertEqual(_fix(text), text)

    def test_role_binding(self):
        for text, expected in (
            ("# ロールバインディングを確認", "# Role Binding を確認"),
            ("ロール バインディングを作成します", "Role Binding を作成します"),
            ("role binding を確認します", "Role Binding を確認します"),
            ("複数の role bindings があります", "複数の Role Binding があります"),
            ("クラスターロールバインディングを作成します", "Cluster Role Binding を作成します"),
            ("cluster role bindings を一覧表示します", "Cluster Role Binding を一覧表示します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # リソース種別、コマンド、インラインコード、日本語を含まない行、
        # すでに正しい表記は直さない
        for text in ("RoleBinding を作成します",
                     "ClusterRoleBinding を作成します",
                     "oc get rolebinding で確認します",
                     "`role binding` と表示されます",
                     "# Check role binding",
                     "Role Binding を確認します"):
            self.assertEqual(_fix(text), text)

    def test_restore(self):
        for text, expected in (
            ("スナップショットから VM を復元します。", "スナップショットから VM をリストアします。"),
            ("復元を行っても復元元のスナップショットは残ります",
             "リストアを行ってもリストア元のスナップショットは残ります"),
            ("復元ポイントが残らないという警告", "リストアポイントが残らないという警告"),
            ("VM が復元された状態で実行されていることを確認",
             "VM がリストアされた状態で実行されていることを確認"),
            ("OADP を使用した VM のバックアップと復元", "OADP を使用した VM のバックアップとリストア"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # すでに正しい表記、リソース種別、ボタン名、別の語の「リストアップ」は直さない
        for text in ("スナップショットからのリストア",
                     "VirtualMachineRestore を作成します",
                     "[Restore] をクリックします",
                     "NUMA ノードをリストアップします"):
            self.assertEqual(_fix(text), text)

    def test_persistent_volume_claim(self):
        for text, expected in (
            ("LVM ストレージのプロビジョニング、persistent volume claims の問題",
             "LVM ストレージのプロビジョニング、Persistent Volume Claim の問題"),
            ("Persistent Volume Claims (PVC) を作成します", "Persistent Volume Claim (PVC) を作成します"),
            ("永続ボリューム要求を作成します", "Persistent Volume Claim を作成します"),
            ("永続ボリュームクレームを削除します", "Persistent Volume Claim を削除します"),
            ("パーシステントボリュームクレームを確認します", "Persistent Volume Claim を確認します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # リソース種別、略称、フィールド名、PV、すでに正しい表記は直さない
        for text in ("PersistentVolumeClaim を作成します",
                     "PersistentVolumeClaims および DataVolumes に関する基本的な理解",
                     "`persistentVolumeClaim` フィールドに指定します",
                     "PVC を作成します", "永続ボリュームを作成します",
                     "Persistent Volume Claim を確認します"):
            self.assertEqual(_fix(text), text)

    def test_taint(self):
        for text, expected in (
            ("ノードに taint を追加します", "ノードに Taint を追加します"),
            ("taint と Toleration の一般的なユースケース", "Taint と Toleration の一般的なユースケース"),
            ("Node Selector と Taints/Toleration を組み合わせます", "Node Selector と Taint/Toleration を組み合わせます"),
            ("VM が許容しない NoExecute taint が設定されている場合", "VM が許容しない NoExecute Taint が設定されている場合"),
            ("taint が設定されたノード", "Taint が設定されたノード"),
            ("テイントを確認します", "Taint を確認します"),
            ("# ノードの taint を確認", "# ノードの Taint を確認"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # フィールド名とパス、コマンド、xref の対象、tainted、すでに正しい表記は直さない
        for text in ("`taints` フィールドを確認します",
                     "spec.taints を確認します",
                     "taints.key を確認します",
                     "oc adm taint nodes で追加します",
                     "kubectl taint nodes で追加します",
                     "xref:vm-configuration:scheduling-tolerations-taints.adoc[スケジューリング] を参照",
                     "tainted なノード",
                     "Taint と Toleration を使います"):
            self.assertEqual(_fix(text), text)

    def test_instancetype(self):
        for text, expected in (
            ("Instancetype と Preference は", "インスタンスタイプとプリファレンスは"),
            ("クラスタースコープの instancetype と preference のセット",
             "クラスタースコープのインスタンスタイプとプリファレンスのセット"),
            ("`u1.medium` instancetype と `fedora` preference を使用します",
             "`u1.medium` インスタンスタイプと `fedora` プリファレンスを使用します"),
            ("instancetype/preference で定義された VM", "インスタンスタイプ/プリファレンスで定義された VM"),
            ("* **instancetype** は、コンピュートサイズを定義します",
             "* **インスタンスタイプ** は、コンピュートサイズを定義します"),
            ("(CPU 割り当ては instancetypes または手動の編集により処理されます)",
             "(CPU 割り当てはインスタンスタイプまたは手動の編集により処理されます)"),
            ("VM の instance type を変更します", "VM のインスタンスタイプを変更します"),
            ("インスタンス タイプを確認します", "インスタンスタイプを確認します"),
            ("# 新しい instancetype を確認", "# 新しいインスタンスタイプを確認"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # リソース種別、フィールドのパス、API グループ、ハイフンでつないだ名前、
        # コンソールのメニューとダイアログ名、xref の対象、バッククォートの中は直さない
        for text in ("**VirtualMachineClusterInstancetype** -- クラスタースコープです",
                     "VirtualMachineInstancetype を作成します",
                     "spec.instancetype を確認します",
                     "instancetype.kubevirt.io/v1beta1 の API を使います",
                     "instancetype-change-demo プロジェクトを選択します",
                     "fedora-instancetype-change を開きます",
                     "**InstanceTypes** メニューを開きます",
                     "*Edit Instancetype* を開きます",
                     "xref:change-vm-instancetype.adoc[変更] を参照",
                     "`instancetype` フィールドを確認します"):
            self.assertEqual(_fix(text), text)

    def test_preference(self):
        for text, expected in (
            ("* **preference** は、OS 固有の動作を定義します",
             "* **プリファレンス** は、OS 固有の動作を定義します"),
            ("カスタム preference を適用します", "カスタムプリファレンスを適用します"),
            ("Preference の値は推奨される値です", "プリファレンスの値は推奨される値です"),
            ("命名された cluster preferences (`fedora`、`rhel9`) が同梱されています",
             "命名されたクラスタープリファレンス (`fedora`、`rhel9`) が同梱されています"),
            ("`windows.xp` Preference はこれを有効にします",
             "`windows.xp` プリファレンスはこれを有効にします"),
            ("事前定義された OS Preference はクラスタースコープです",
             "事前定義された OS プリファレンスはクラスタースコープです"),
            ("クラスター プリファレンスを確認します", "クラスタープリファレンスを確認します"),
            ("# fedora preference を確認", "# fedora プリファレンスを確認"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # リソース種別、フィールドのパス、続く語、ハイフンでつないだ名前、xref の対象、
        # バッククォートの中は直さない
        for text in ("**VirtualMachineClusterPreference** -- クラスタースコープです",
                     "VirtualMachinePreferences を作成します",
                     "spec.preference を確認します",
                     "VirtualMachine[Cluster]Preferences を参照してください",
                     "preferenceName パラメーターを渡します",
                     "custom-preference.yaml を適用します",
                     "xref:instancetype-preference.adoc[概要] を参照",
                     "`preference` フィールドを確認します"):
            self.assertEqual(_fix(text), text)

    def test_default_storage_class(self):
        for text, expected in (
            ("デフォルト Storage Class を設定します", "Default Storage Class を設定します"),
            ("デフォルトの Storage Class が存在することを確認します",
             "Default Storage Class が存在することを確認します"),
            ("複数のデフォルト Storage Classes", "複数の Default Storage Class"),
            ("default storage class を確認します", "Default Storage Class を確認します"),
            ("デフォルト StorageClass を確認します", "Default StorageClass を確認します"),
            ("デフォルトの StorageClass を使用します", "Default StorageClass を使用します"),
            ("**default StorageClass** が設定されていること",
             "**Default StorageClass** が設定されていること"),
            ("xref:getting-started:default-storage-class.adoc[デフォルト Storage Class の設定] を参照",
             "xref:getting-started:default-storage-class.adoc[Default Storage Class の設定] を参照"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # デフォルト以外、デフォルトで、インラインコード、すでに正しい表記は直さない
        for text in ("デフォルト以外の StorageClass を使用します",
                     "デフォルトで StorageClass が選ばれます",
                     "`default storage class` と表示されます",
                     "Default StorageClass と Default Storage Class を使います"):
            self.assertEqual(_fix(text), text)
        # カタカナはスペースの有無が分からないので報告だけする
        # (Default Storage のルールで「Default Storage クラス」にしない)
        self.assertEqual([(i.found, i.kind) for i in _issues("デフォルトストレージクラスを使います。")],
                         [("ストレージクラス", "check")])
        self.assertEqual([(i.found, i.kind) for i in _issues("デフォルトのストレージクラスを使います。")],
                         [("ストレージクラス", "check")])

    def test_default_storage(self):
        for text, expected in (
            ("xref:default-storage-class.adoc[デフォルトストレージの構成]",
             "xref:default-storage-class.adoc[Default Storage の構成]"),
            ("仮想マシンのデプロイ用にデフォルトのストレージを設定します",
             "仮想マシンのデプロイ用に Default Storage を設定します"),
            ("デフォルト ストレージを使用します", "Default Storage を使用します"),
            ("default storage を設定します", "Default Storage を設定します"),
            ("[デフォルトのストレージガイダンス] で確認します", "[Default Storage ガイダンス] で確認します"),
            # プロファイルが続くものは Default Storage Profile のルールで直す
            ("デフォルトのストレージプロファイルを使います", "Default Storage Profile を使います"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # デフォルトで、インラインコード、日本語を含まない行、すでに正しい表記は直さない
        for text in ("デフォルトでストレージが選ばれます",
                     "`default storage` と表示されます",
                     "Configure default storage",
                     "Default Storage Class と Default StorageClass と Default Storage Profile と "
                     "Default Storage を使います"):
            self.assertEqual(_fix(text), text)

    def test_storage_profile(self):
        for text, expected in (
            ("ストレージプロファイルを作成します", "Storage Profile を作成します"),
            ("既存のストレージ プロファイルにパッチを適用します", "既存の Storage Profile にパッチを適用します"),
            ("storage profiles を一覧表示します", "Storage Profile を一覧表示します"),
            ("Storage Classes と Storage Profiles の確認", "Storage Classes と Storage Profile の確認"),
            ("クローン戦略と StorageProfiles", "クローン戦略と StorageProfile"),
            ("デフォルトのストレージプロファイル設定", "Default Storage Profile 設定"),
            ("default storage profile を確認します", "Default Storage Profile を確認します"),
            ("デフォルトの StorageProfile が RWO 用に設定されている",
             "Default StorageProfile が RWO 用に設定されている"),
            ("default StorageProfile を使用します", "Default StorageProfile を使用します"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # アラート名、ファイル名、インラインコード、デフォルトが後ろにあるもの、
        # すでに正しい表記は直さない
        for text in ("CDIStorageProfilesIncomplete アラートが発生します",
                     "`oc get storageprofile` を実行します",
                     "xref:attachment$a/storageprofile-rwx.yaml[storageprofile-rwx.yaml をダウンロード]",
                     "StorageProfile のデフォルト値に依存します",
                     "StorageProfile、Storage Profile、Default StorageProfile、Default Storage Profile"):
            self.assertEqual(_fix(text), text)

    def test_volume_binding(self):
        for text, expected in (
            ("`WaitForFirstConsumer` ボリュームバインディングモードが使用されています",
             "`WaitForFirstConsumer` Volume Binding Mode が使用されています"),
            ("volume binding modes の違い", "Volume Binding Mode の違い"),
            ("Storage Class のバインディングモードを確認します", "Storage Class の Binding Mode を確認します"),
            ("|バインディングモード |動作", "|Binding Mode |動作"),
            ("binding mode を確認します", "Binding Mode を確認します"),
            ("ボリュームのバインディングをトリガーします", "Volume Binding をトリガーします"),
            ("volume binding をトリガーします", "Volume Binding をトリガーします"),
            ("PVC バインディングを即時に強制します", "PVC Binding を即時に強制します"),
            ("PVC binding の問題", "PVC Binding の問題"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # ネットワークのバインディング、フィールド名、すでに正しい表記は直さない
        # (RBAC のロールバインディングは Role Binding に直す。test_role_binding)
        for text in ("ブリッジバインディングを使用します", "l2bridge バインディングプラグイン",
                     "volumeBindingMode を確認します",
                     "WaitingForVolumeBinding と表示されます",
                     "Volume Binding Mode と Binding Mode と Volume Binding と PVC Binding"):
            self.assertEqual(_fix(text), text)

    def test_list_of_three_or_more(self):
        for text, expected in (
            ("CDI は importer、cloner、および uploader Pod を生成します",
             "CDI は importer、cloner、uploader Pod を生成します"),
            ("ネットワーク、ストレージ、およびその他の重要なコンポーネント",
             "ネットワーク、ストレージ、その他の重要なコンポーネント"),
            ("A、B、C、および D を使います", "A、B、C、D を使います"),
            ("このチュートリアルでは、A、B、および C を使います",
             "このチュートリアルでは、A、B、C を使います"),
            ("VM が停止していること、名前を確認すること、および最終確認が必要です",
             "VM が停止していること、名前を確認すること、最終確認が必要です"),
            ("起動順序、ブートソース (PVC、ContainerDisk、HTTP)、および UEFI のモード",
             "起動順序、ブートソース (PVC、ContainerDisk、HTTP)、UEFI のモード"),
            # 文頭の句の後の列挙は、句の後の項目から数える
            ("インストール後、A、B、および C を確認します。",
             "インストール後、A、B、C を確認します。"),
        ):
            self.assertEqual(_fix(text), expected, text)
        # 2 つをつなぐもの、文の区切りの読点のあとのもの、括弧の中の読点は直さない
        for text in ("OVS bridge と Linux bridge の違い、および出力の読み方",
                     "IOMMU が有効になっていること、およびカーネルログで確認できること",
                     "このチュートリアルでは、A、および B を使います",
                     "VM を停止し、ディスク、およびメモリを確認します",
                     "A (x、y)、および B を使います",
                     "ソースノードおよびターゲットノード",
                     # 「、および」の直前がひらがな (文をつなぐ「〜し、および」)
                     "A、B を作成し、および C を削除します。",
                     # 文頭の句 (「〜後、」「〜場合、」) は列挙の項目ではない
                     "インストール後、VM、および Pod を確認します。",
                     "この場合、VM、および Pod を確認します。",
                     "通常、ディスク、および NIC を確認します。"):
            self.assertEqual(_fix(text), text)

    def test_hosted_control_plane_and_cluster(self):
        for text in ("hosted control plane を使います", "Hosted Control Planes を使います",
                     "Hosted control planes を使います", "ホストされたコントロールプレーンを使います",
                     "ホステッドコントロールプレーンを使います",
                     "ホストされた Control Plane を使います"):
            self.assertEqual(_fix(text), "Hosted Control Plane を使います", text)
        for text in ("hosted cluster を作成します", "Hosted clusters を作成します",
                     "ホストされたクラスターを作成します", "ホステッドクラスタを作成します"):
            self.assertEqual(_fix(text), "Hosted Cluster を作成します", text)
        self.assertEqual(_fix("ホステッドコントロールプレーンノード"),
                         "Hosted Control Plane ノード")
        # Control Plane はこれまでどおり
        self.assertEqual(_fix("hosted cluster の control plane を確認します"),
                         "Hosted Cluster の Control Plane を確認します")
        # リソース種別、ハイフンでつないだ名前、ほかの意味の「ホスト型」は直さない
        for text in ("HostedCluster リソースを作成します", "HostedControlPlane を確認します",
                     "--hosted-cluster を指定します",
                     "オンプレミス、ホスト型、エッジの各クラスター間で VM を移動します"):
            self.assertEqual(_fix(text), text)

    def test_expected_result_reported(self):
        self.assertEqual([(i.found, i.kind) for i in _issues("想定される結果: VMI が表示されます。")],
                         [("想定される結果", "check")])

    def test_similar_words_not_reported(self):
        self.assertEqual(_issues("準仮想化 APIC を使います。"), [])
        self.assertEqual(_issues("ボンディングを設定します。"), [])


class TestCheckTermsCli(unittest.TestCase):
    def test_fix_formats_and_reports_what_is_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.adoc")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("== ワーカーノード\n\nワーカーノード（例）を使います。\n")
            r = subprocess.run(
                [sys.executable, os.path.join(_TOOL_ROOT, "check-terms.py"), "--fix", tmp],
                capture_output=True, text=True,
            )
            with open(path, encoding="utf-8") as fh:
                result = fh.read()
        self.assertEqual(r.returncode, 1)
        self.assertIn("TERMFIX", r.stdout)
        self.assertIn("見出しの中なので手で直す", r.stdout)
        self.assertEqual(result, "== ワーカーノード\n\nWorker Node (例) を使います。\n")

    def test_fix_guards_lines_that_become_setext_titles(self):
        # 「想定される出力：」が「出力例：」に縮むと、直後の ---- を下線にした
        # 見出しになる。直す前から見出しの形だった行 (末尾の Title) は変えない
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.adoc")
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write("= T\n\n想定される出力：\n----\nfoo\n----\n\n"
                         "Title\n-----\n")
            r = subprocess.run(
                [sys.executable, os.path.join(_TOOL_ROOT, "check-terms.py"), "--fix", tmp],
                capture_output=True, text=True,
            )
            with open(path, encoding="utf-8", newline="") as fh:
                result = fh.read()
        self.assertIn("SETEXT", r.stdout)
        self.assertEqual(result, "= T\n\n出力例：\n[source,text]\n----\nfoo\n----\n\n"
                                 "Title\n-----\n")

    def test_fix_keeps_crlf_line_endings(self):
        # CRLF のページを直しても、ほかの行の改行コードを LF に変えない
        # (補った [source,text] の行も CRLF にする)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.adoc")
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write("ワーカーノードを使います。\r\n\r\n想定される出力：\r\n----\r\n"
                         "code line\r\n----\r\n")
            subprocess.run(
                [sys.executable, os.path.join(_TOOL_ROOT, "check-terms.py"), "--fix", tmp],
                capture_output=True, text=True,
            )
            with open(path, encoding="utf-8", newline="") as fh:
                result = fh.read()
        self.assertEqual(result, "Worker Node を使います。\r\n\r\n出力例：\r\n[source,text]\r\n"
                                 "----\r\ncode line\r\n----\r\n")

    def test_changed_checks_only_changed_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*a):
                subprocess.run(["git", *a], cwd=tmp, check=True, capture_output=True)
            git("init", "-q", "-b", "main")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "test")
            git("config", "commit.gpgsign", "false")
            os.makedirs(os.path.join(tmp, "modules", "m", "pages"))
            old = os.path.join("modules", "m", "pages", "old.adoc")
            new = os.path.join("modules", "m", "pages", "日本語.adoc")
            with open(os.path.join(tmp, old), "w", encoding="utf-8") as fh:
                fh.write("ワーカーノードを使います。\n")
            git("add", "-A")
            git("commit", "-q", "-m", "c")
            run = lambda: subprocess.run(
                [sys.executable, os.path.join(_TOOL_ROOT, "check-terms.py"), "--changed", "main"],
                cwd=tmp, capture_output=True, text=True,
            )
            r0 = run()
            with open(os.path.join(tmp, new), "w", encoding="utf-8") as fh:
                fh.write("名前空間を使います。\n")
            r1 = run()
        self.assertEqual(r0.returncode, 0, r0.stdout)
        self.assertIn("変えたページはありません", r0.stdout)
        self.assertEqual(r1.returncode, 1)
        self.assertIn("日本語.adoc", r1.stdout)
        self.assertNotIn("old.adoc", r1.stdout)

    def test_missing_path_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run(
                [sys.executable, os.path.join(_TOOL_ROOT, "check-terms.py"),
                 os.path.join(tmp, "typo.adoc")],
                capture_output=True, text=True,
            )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("見つかりません", r.stderr)

    def test_clean_tree_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "p.adoc"), "w", encoding="utf-8") as fh:
                fh.write("Worker Node を使います。\n")
            r = subprocess.run(
                [sys.executable, os.path.join(_TOOL_ROOT, "check-terms.py"), tmp],
                capture_output=True, text=True,
            )
        self.assertEqual(r.returncode, 0, r.stdout)


class TestTermFixesInSync(unittest.TestCase):
    def test_translations_get_term_fixes(self):
        """step 10: AI がカタカナで訳しても、用語集の表記に直して整形する。"""
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, EN, JA)
            r.commit(r.up, {PAGE: EN.replace("Third paragraph", "Updated third paragraph")})
            out = _run_main(r, "--branch", "translate/test", fake=_FakeAI(
                template="訳文{n}はワーカーノードで動くマルチネットワークポリシー。"))
            ja = r.read(PAGE)
        self.assertIn("訳文 1 は Worker Node で動くマルチネットワークポリシー。", ja)
        self.assertIn(f"TERMFIX     {PAGE} (1 replaced)", out)
        self.assertIn("「マルチネットワークポリシー」", out)
        self.assertIn("TERMCHECK   1 term issue(s) left", out)


# 判断ツリー: JA は本文の一部を訳し、説明の行 (Use this ...) を訳に含めて省いている
TREE_EN = (
    "[source,text]\n----\n"
    "Does the VM need to run?\n"
    "├── Yes → runStrategy: Always\n"
    "│   Use this to park a VM during maintenance.\n"
    "└── No → runStrategy: Halted\n"
    "----\n"
)
TREE_JA = (
    "[source,text]\n----\n"
    "VM は常に稼働している必要がありますか? (メンテナンス中の停止にも使います)\n"
    "├── Yes → runStrategy: Always\n"
    "└── No → runStrategy: Halted\n"
    "----\n"
)


class TestKeepJaTextCode(unittest.TestCase):
    def test_kept_when_untranslated_lines_match_en(self):
        en, ja = TREE_EN.splitlines(), TREE_JA.splitlines()
        self.assertEqual(st._keep_ja_text_code(en, ja), ja)

    def test_not_kept_for_code_languages(self):
        en = TREE_EN.replace("[source,text]", "[source,bash]").splitlines()
        ja = TREE_JA.replace("[source,text]", "[source,bash]").splitlines()
        self.assertIsNone(st._keep_ja_text_code(en, ja))

    def test_not_kept_when_untranslated_line_differs(self):
        ja = TREE_JA.replace("runStrategy: Halted", "runStrategy: Manual").splitlines()
        self.assertIsNone(st._keep_ja_text_code(TREE_EN.splitlines(), ja))

    def test_not_kept_without_japanese(self):
        self.assertIsNone(st._keep_ja_text_code(TREE_EN.splitlines(), TREE_EN.splitlines()))

    def test_embedded_code_restored_when_en_changed(self):
        # EN が変わったリスト項目を AI で訳し直したときは、中のコードを EN に戻す
        en = [". Decide:", "+"] + TREE_EN.splitlines()
        ja = [". 判断します:", "+"] + TREE_JA.splitlines()
        self.assertEqual(st._restore_embedded_code(en, ja), [ja[0]] + en[1:])


class TestKeepJaTextCodeInSync(unittest.TestCase):
    """EN が変わらない限り、訳した判断ツリーやエージェントの出力が EN に戻らない。"""

    def _run(self, en_old: str, en_new: str, ja: str) -> tuple[str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            r = _Repos(tmp)
            _init(r, en_old, ja)
            r.commit(r.up, {PAGE: en_new})
            out = _run_main(r, "--branch", "translate/test", fake=_FakeAI())
            return r.read(PAGE), out

    def test_synced_code_block_keeps_japanese_text(self):
        en_old = EN + "\n" + TREE_EN
        en_new = en_old.replace("Third paragraph", "Updated third paragraph")
        result, out = self._run(en_old, en_new, JA + "\n" + TREE_JA)
        self.assertIn(TREE_JA, result)
        self.assertNotIn("CODEFIX", out)

    def test_synced_list_item_keeps_japanese_text(self):
        en_old = EN + "\n. Decide:\n+\n" + TREE_EN
        en_new = en_old.replace("Third paragraph", "Updated third paragraph")
        result, out = self._run(en_old, en_new, JA + "\n. 判断します:\n+\n" + TREE_JA)
        self.assertIn(". 判断します:\n+\n" + TREE_JA, result)
        self.assertNotIn("CODEFIX", out)

    def test_changed_code_block_falls_back_to_en_with_warning(self):
        en_old = EN + "\n" + TREE_EN
        en_new = en_old.replace("runStrategy: Halted", "runStrategy: Manual")
        result, out = self._run(en_old, en_new, JA + "\n" + TREE_JA)
        self.assertIn("└── No → runStrategy: Manual", result)
        self.assertNotIn("VM は常に稼働", result)
        self.assertIn("Japanese text in the code block was replaced with EN", out)


class TestSyncNavOrder(unittest.TestCase):
    NAV_PATH = os.path.join("modules", "m", "nav.adoc")

    def _sync(self, up_nav: str, ja_nav: str, ai=None) -> tuple[str, str, int]:
        """管理対象でない nav.adoc を ``_sync_nav`` で同期する (7.4 ステップ 9)。"""
        cwd = os.getcwd()
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                os.makedirs(os.path.dirname(self.NAV_PATH))
                with open(self.NAV_PATH, "w", encoding="utf-8") as fh:
                    fh.write(ja_nav)
                run = st._Run(dry_run=False, progress={"files": {}, "cache": {}},
                              manifest={"version": 2, "files": {}}, sha="0" * 40,
                              tree={"modules/m/nav.adoc"}, scopes=["modules"],
                              full_run=True)
                run.translator = st._Translator(("k", "m"), run.sha,
                                                run.progress["cache"], run.save)
                with mock.patch.object(st, "git_show", lambda ref, p: up_nav), \
                     mock.patch.object(st, "_call_ai", side_effect=ai or AssertionError("AI call")), \
                     mock.patch.object(st, "save_progress", lambda data: None), \
                     contextlib.redirect_stdout(out):
                    st._sync_nav(run, "modules/m")
                with open(self.NAV_PATH, encoding="utf-8") as fh:
                    result = fh.read()
            finally:
                os.chdir(cwd)
        return result, out.getvalue(), run.stats["nav_updated"]

    UP = (
        "* xref:index.adoc[Agentic VM Management]\n"
        "** xref:vm-clone.adoc[]\n"
        "** xref:ai-vm-rebalance.adoc[]\n"
        "** xref:ai-skill-chaining.adoc[Skill Chaining]\n"
    )
    JA = (
        "* xref:index.adoc[AI エージェントによる VM 管理]\n"
        "** xref:ai-vm-rebalance.adoc[]\n"
        "** xref:vm-clone.adoc[]\n"
        "** xref:ai-skill-chaining.adoc[スキルの連携]\n"
    )

    def test_reordered_to_match_upstream(self):
        result, out, synced = self._sync(self.UP, self.JA)
        self.assertEqual(result, (
            "* xref:index.adoc[AI エージェントによる VM 管理]\n"
            "** xref:vm-clone.adoc[]\n"
            "** xref:ai-vm-rebalance.adoc[]\n"
            "** xref:ai-skill-chaining.adoc[スキルの連携]\n"
        ))
        self.assertIn("reordered to match upstream", out)
        self.assertEqual(synced, 1)

    def test_same_order_is_left_alone(self):
        ja = self.JA.replace(
            "** xref:ai-vm-rebalance.adoc[]\n** xref:vm-clone.adoc[]\n",
            "** xref:vm-clone.adoc[]\n** xref:ai-vm-rebalance.adoc[]\n",
        )
        result, out, synced = self._sync(self.UP, ja)
        self.assertEqual(result, ja)
        # 内容は変えない。管理対象でない nav.adoc なので、マニフェストに登録だけする
        self.assertEqual((out, synced),
                         ("NAV SYNC    modules/m/nav.adoc: registered in the manifest\n", 1))

    def test_section_labels_follow_their_sections(self):
        up = ("* Section A\n** xref:a.adoc[]\n"
              "* Section B\n** xref:b.adoc[]\n")
        ja = ("* セクション B\n** xref:b.adoc[]\n"
              "* セクション A\n** xref:a.adoc[]\n")
        result, out, _ = self._sync(up, ja)
        self.assertEqual(result, ("* セクション A\n** xref:a.adoc[]\n"
                                  "* セクション B\n** xref:b.adoc[]\n"))
        self.assertNotIn("WARNING", out)

    def test_unmatched_label_left_in_english_with_warning(self):
        up = "* Section A\n** xref:a.adoc[]\n"
        result, out, _ = self._sync(up, "** xref:a.adoc[]\n")
        self.assertEqual(result, up)
        self.assertIn("left in EN", out)

    def test_same_target_twice_keeps_both_labels(self):
        ja = ("* xref:p.adoc[プロファイル]\n* xref:q.adoc[]\n"
              "** xref:p.adoc[もう一度]\n")
        up = ("* xref:p.adoc[Profiles]\n* xref:q.adoc[]\n"
              "** xref:p.adoc[Profiles again]\n")
        result, out, synced = self._sync(up, ja)
        self.assertEqual(result, ja)
        # 内容は変えない (管理対象でない nav.adoc なので、登録だけする)
        self.assertEqual((out, synced),
                         ("NAV SYNC    modules/m/nav.adoc: registered in the manifest\n", 1))

    def test_added_occurrence_of_same_target_is_translated(self):
        prompts = []

        def ai(info, prompt, *a, **k):
            prompts.append(prompt)
            return "もう一度"

        up = ("* xref:p.adoc[Profiles]\n* xref:q.adoc[]\n"
              "** xref:p.adoc[Profiles again]\n")
        ja = "* xref:p.adoc[プロファイル]\n* xref:q.adoc[]\n"
        result, out, _ = self._sync(up, ja, ai=ai)
        self.assertEqual(result, ja + "** xref:p.adoc[もう一度]\n")
        self.assertEqual(len(prompts), 1)
        self.assertIn("Profiles again", prompts[0])
        self.assertIn("+1 xref lines added", out)

    def test_directives_follow_upstream(self):
        up = "ifdef::new[]\n* xref:a.adoc[A]\nendif::[]\n"
        result, out, _ = self._sync(up, "ifdef::old[]\n* xref:a.adoc[エー]\nendif::[]\n")
        self.assertEqual(result, "ifdef::new[]\n* xref:a.adoc[エー]\nendif::[]\n")
        self.assertNotIn("WARNING", out)

    def test_label_key_repeated_upstream_is_not_reused(self):
        up = ("* Section A\n** xref:a.adoc[]\n"
              "* Section A2\n** xref:a.adoc[]\n")
        result, out, _ = self._sync(up, "* セクション A\n** xref:a.adoc[]\n")
        self.assertEqual(result, up)
        self.assertIn("2 non-xref line(s)", out)

    def test_removed_occurrence_is_counted(self):
        _, out, _ = self._sync("* xref:a.adoc[]\n",
                               "* xref:a.adoc[]\n** xref:a.adoc[]\n")
        self.assertIn("-1 xref lines removed", out)

    def test_list_markers_follow_upstream(self):
        result, _, _ = self._sync("* xref:i.adoc[]\n** xref:a.adoc[A]\n",
                                  "* xref:i.adoc[]\n* xref:a.adoc[エー]\n")
        self.assertEqual(result, "* xref:i.adoc[]\n** xref:a.adoc[エー]\n")

    def test_translated_non_xref_lines_are_kept(self):
        up = ".Agentic\n" + self.UP
        ja = ".AI エージェント\n" + self.JA
        result, _, _ = self._sync(up, ja)
        self.assertEqual(result, (
            ".AI エージェント\n"
            "* xref:index.adoc[AI エージェントによる VM 管理]\n"
            "** xref:vm-clone.adoc[]\n"
            "** xref:ai-vm-rebalance.adoc[]\n"
            "** xref:ai-skill-chaining.adoc[スキルの連携]\n"
        ))


if __name__ == "__main__":
    unittest.main()
