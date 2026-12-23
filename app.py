import streamlit as st
import pandas as pd
import importlib
import time
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import analyzer

# Streamlit Cloud は main の更新時に app.py を読み直すが、import 済みの analyzer は
# メモリ上の古いものを使い続けるため、新しく追加した関数が「無い」という
# AttributeError になることがある。analyzer.py が更新されていたら読み直す。
_analyzer_mtime = os.path.getmtime(analyzer.__file__)
if getattr(analyzer, "_loaded_mtime", None) != _analyzer_mtime:
    analyzer = importlib.reload(analyzer)
    analyzer._loaded_mtime = _analyzer_mtime

from analyzer import (  # noqa: E402
    clean_html_tags,
    parse_release_note,
    get_cisco_release_notes_url,
    translate_headline,
    save_analysis_to_json,
    assess_bug_possibility,
    create_excel_report,
    search_bugs,
    list_affected_releases,
    version_affects_bug,
    DEEPL_AVAILABLE,
)

st.set_page_config(page_title="Bug Search Analyzer", layout="wide")

# 「機能を入力」欄にチェックボックスでまとめて追記できる用語カテゴリ。
# 増やす場合はここに 1 行追加するだけでチェックボックスも増える
FEATURE_KEYWORD_CATEGORIES = {
    "重大障害系": ["reload", "reboot", "crash", "traceback", "dump", "leak", "stuck",
              "stop", "remove", "down", "hung", "deadlock", "watchdog"],
    "インターフェース/L2/L3系": [
        "1gbps", "1G", "ethernet", "10gbps", "10G", "fiber", "speed", "duplex",
        "lacp", "vlan", "802.1q", "trunk", "ipv4", "svi",
        "flowcontrol", "flow control", "flow-control",
        "mac aging-time", "mac-aging-time", "mac aging time",
        "static-route", "staticroute", "static route",
        "defaultstaticroute", "default-static-route", "default static route",
        "floatingstaticroute", "floating-static-route", "floating static route",
        "vrf", "access-list",
    ],
    "監視系": ["snmp", "read", "write", "trap", "syslog", "ntp", "ssh", "netflow", "cdp", "span", "issu"],
}


def _rebuild_feature_keywords():
    """チェックされているカテゴリの用語をすべて集めて「機能を入力」欄を再構成する"""
    terms = []
    for cat, keywords in FEATURE_KEYWORD_CATEGORIES.items():
        if st.session_state.get(f"feature_cat_{cat}"):
            terms.extend(keywords)
    # スペースを含む語（"flow control" 等）はダブルクォートで囲み、split_feature_terms で
    # 1語のフレーズとして保持されるようにする（囲まないと空白区切りで分解されてしまう）
    quoted_terms = [f'"{t}"' if " " in t else t for t in terms]
    st.session_state["feature"] = ", ".join(quoted_terms)


if "feature" not in st.session_state:
    st.session_state["feature_cat_重大障害系"] = True
    _rebuild_feature_keywords()

st.title("🔍 Bug Search Analyzer")
st.markdown("バグ検索システム - 機能とバージョンから該当するバグを検索")


def get_secret(key):
    """Streamlit Cloud の Settings → Secrets から API キーを取得（未設定なら None）"""
    try:
        return st.secrets.get(key)
    except Exception:
        return None


def load_analysis_from_json_ui(json_str):
    """JSON から分析結果を読み込み。失敗時は画面にエラー表示"""
    try:
        json.loads(json_str)
    except Exception as e:
        st.error(f"JSON 読み込みエラー: {e}")
        return {}
    return analyzer.load_analysis_from_json(json_str)


def _format_kev_flag(v):
    if v is True:
        return "🔴 KEV入り"
    if v is False:
        return "-"
    return "不明"


def _format_epss_score(v):
    return f"{v * 100:.1f}%" if isinstance(v, (int, float)) else "不明"


def _translated_headline_or_fallback(r):
    """
    行の headline_ja を返す。translate_headline() は翻訳に失敗すると原文
    （headline_en）をそのまま返す仕様のため、headline_ja が存在すること
    だけでは翻訳成功の判定にならない（常に非空文字列になってしまう）。
    headline_ja が headline_en と一致する＝翻訳できていない、とみなして
    フォールバック表示にする（前回訳文の再利用キャッシュが順次埋まって
    いく運用のため、翻訳済みの行から順に正しく日本語表示されるようになる）。
    """
    ja = r.get("headline_ja")
    en = r.get("headline_en")
    if ja and ja != en:
        return ja
    return "(翻訳できませんでした)"


# 最後に実行したライブ検索の結果を機種ごとにサーバー上へ保存し、次にアプリを
# 開いた時（ブラウザを閉じた後や別の端末から開いた時も）に「前回の検索結果」
# として表示する。保存先はアプリのサーバー上のファイルなので、見る人全員で
# 共通になり、Streamlit Cloud のアプリ再起動で消える（Git管理外）。
_LAST_SEARCH_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "last_search")


def _save_last_search(key, results, label):
    """ライブ検索の結果を session_state に入れ、成功していればファイルにも保存する"""
    st.session_state[f"{key}_live_results"] = results
    st.session_state[f"{key}_live_label"] = label
    st.session_state[f"{key}_live_saved_at"] = None
    if not isinstance(results, list) or not results:
        # 失敗・0件の時は、前回うまく取れた結果を上書きしない
        return
    try:
        os.makedirs(_LAST_SEARCH_DIR, exist_ok=True)
        path = os.path.join(_LAST_SEARCH_DIR, f"{key}.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({
                "saved_at": datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m-%d %H:%M"),
                "label": label, "rows": results,
            }, f, ensure_ascii=False, default=str)
        os.replace(tmp, path)
    except OSError:
        pass


def _load_last_search(key):
    """保存済みの前回の検索結果を session_state に戻す（今回のセッションで未検索の時だけ）"""
    if st.session_state.get(f"{key}_live_results") is not None:
        return
    try:
        with open(os.path.join(_LAST_SEARCH_DIR, f"{key}.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    if isinstance(data.get("rows"), list) and data["rows"]:
        st.session_state[f"{key}_live_results"] = data["rows"]
        st.session_state[f"{key}_live_label"] = data.get("label") or key
        st.session_state[f"{key}_live_saved_at"] = data.get("saved_at")


def show_live_results(key, default_label, empty_message):
    """ライブ検索の結果（無ければ保存済みの前回の結果）を表示する"""
    _load_last_search(key)
    results = st.session_state.get(f"{key}_live_results")
    if results is None:
        return
    saved_at = st.session_state.get(f"{key}_live_saved_at")
    if saved_at:
        st.info(
            f"🕘 前回の検索結果を表示しています（{saved_at} 検索）。"
            "最新の結果にするには、検索ボタンを押してください。"
        )
    if isinstance(results, dict) and "error" in results:
        st.error(f"NVDへの問い合わせに失敗しました: {results['error']}")
    elif not results:
        st.warning(empty_message)
    else:
        st.success(f"✓ {len(results)} 件見つかりました（新しい順）")
        display_bug_rows_table(
            results, key, st.session_state.get(f"{key}_live_label", default_label),
            "last" if saved_at else "live",
        )


def _row_product(r):
    """表の「対象製品」欄の値。ベンダー提供の製品情報が無い行は、Ciscoの脆弱性なら
    本文から判定したOS系統（例: "IOS XE, NX-OS"）を使う"""
    return r.get("product") or analyzer.detect_cisco_os_families(r.get("headline_en")) or "-"


def display_bug_rows_table(rows, session_key, name, key_suffix):
    """
    F5/Palo Alto/FortiGateのバグ収集結果（新しい順ソート済み）を、テーブル表示・
    統合Excel出力用のsession_state登録・単独Excelダウンロードボタンまでまとめて
    行う共通関数。キャッシュ表示・ライブ検索結果表示の両方から呼ばれるため、
    ウィジェットkeyが重複しないよう key_suffix で呼び出し元を区別する。
    KEV/EPSS は NVD 由来の行にのみ付与される情報（F5公式バグトラッカー由来の
    行はCVEではないため対象外）で、無い場合は「不明」と表示する。
    """
    table = pd.DataFrame([
        {
            "日付": r.get("date") or "不明",
            "出所": r["source"],
            "ID": r["id"],
            "対象OS(バージョン)": r["versions"],
            # F5公式バグトラッカー由来の行にのみ付与される情報（例: "BIG-IP TMOS,
            # BIG-IP vCMP" や、BIG-IP以外の製品の場合は "BIG-IP Next (BNK)" 等）。
            # それ以外の行は、Ciscoの脆弱性なら本文からOS系統（IOS XE / NX-OS 等）を
            # 判定して表示し、判定できなければ「-」にする
            "対象製品": _row_product(r),
            # Ciscoバグ検索の表（BUG headline (日本語)/(英語原文)）と同じく、
            # 日本語訳と英語原文を別カラムに分けて両方見えるようにする
            "見出し(日本語)": _translated_headline_or_fallback(r),
            "見出し(原文)": r["headline_en"],
            "KEV": _format_kev_flag(r.get("kev")),
            "EPSS": _format_epss_score(r.get("epss")),
            "参考リンク": r["url"],
        }
        for r in rows
    ])

    # st.dataframe はCanvas描画のグリッドのため、ブラウザの通常のページ内検索
    # （Ctrl+F等）では中身のテキストを見つけられない（表右上の🔍アイコンが
    # 表専用の検索だが気づかれにくい）。CVE ID等で「見つからない」と誤解
    # されないよう、表の直前に絞り込み用の検索ボックスを用意する。
    filter_text = st.text_input(
        "🔍 この表をキーワードで絞り込み（CVE ID・バージョン・見出し等）",
        key=f"{session_key}_table_filter_{key_suffix}",
    )
    display_table = table
    if filter_text:
        mask = table.apply(
            lambda col: col.astype(str).str.contains(filter_text, case=False, na=False)
        ).any(axis=1)
        display_table = table[mask]
        st.caption(f"「{filter_text}」に一致: {len(display_table)} / {len(table)} 件")

    # st.dataframe はCanvas描画のため、通常のテキストのようにドラッグして
    # 選択することはできない。代わりにセルをクリック→ドラッグして範囲選択→
    # Ctrl+C（Macは⌘+C）でコピーする操作に対応しているが、環境によっては
    # （報告例: Windows環境）うまく動作しないことがあるため、Canvas描画に
    # 依存しないプレーンテキスト表示（st.text_area、通常のブラウザの
    # テキスト選択・コピーがそのまま使える）も併せて用意する。
    st.caption("📋 見出し等をコピーしたい場合: セルをクリックしてドラッグで範囲選択 →Ctrl+C（Macは⌘+C）でコピーできます"
               "（うまくいかない場合は下の「テキストでコピー」を開いてください）")

    st.dataframe(
        display_table,
        width="stretch",
        hide_index=True,
        column_config={
            "参考リンク": st.column_config.LinkColumn("参考リンク", display_text="開く ↗"),
        },
    )

    with st.expander("📋 テキストでコピー（表がコピーできない場合用）"):
        text_lines = [
            f"{r['日付']}\t{r['ID']}\t{r['見出し(日本語)']}\t{r['見出し(原文)']}\t{r['参考リンク']}"
            for _, r in display_table.iterrows()
        ]
        st.text_area(
            "クリックして全選択（Ctrl+A/⌘+A）→コピー（Ctrl+C/⌘+C）",
            value="日付\tID\t見出し(日本語)\t見出し(原文)\t参考リンク\n" + "\n".join(text_lines),
            height=200,
            key=f"{session_key}_table_text_{key_suffix}",
        )

    export_rows = [
        [r.get("date") or "不明", r["source"], r["id"], r["versions"], _row_product(r),
         _translated_headline_or_fallback(r), r["headline_en"],
         _format_kev_flag(r.get("kev")), _format_epss_score(r.get("epss")), r["url"]]
        for r in rows
    ]
    st.session_state[f"combined_export_{session_key}"] = {
        "name": name,
        "headers": ["日付", "出所", "ID", "対象OS(バージョン)", "対象製品", "見出し(日本語)", "見出し(原文)", "KEV", "EPSS", "参考リンク"],
        "rows": export_rows,
    }

    excel_data = analyzer.create_combined_excel_report(
        extra_sheets=[st.session_state[f"combined_export_{session_key}"]]
    )
    st.download_button(
        label="📊 この検索結果をExcelでダウンロード",
        data=excel_data,
        file_name=f"{session_key}_bugs_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"{session_key}_excel_download_btn_{key_suffix}"
    )


def display_vendor_bug_cache(session_key, label):
    """
    GitHub Actionsが定期収集したキャッシュ（data/vendor_bugs/<session_key>.json）が
    あれば、最終更新時刻とともに即座に表示する。無ければ何も表示しない。
    """
    cache = analyzer.load_vendor_bug_cache(session_key)
    if not cache or not cache.get("rows"):
        return
    generated_at = (cache.get("generated_at") or "")[:19].replace("T", " ")
    st.caption(
        f"📦 キャッシュ済みデータ（最終更新: {generated_at} UTC、GitHub Actionsで自動収集、"
        f"{cache.get('count', len(cache['rows']))} 件）。ライブでの最新検索は下のフォームから実行できます。"
    )
    if cache.get("fallback"):
        st.caption(f"⚠️ {cache['fallback']}（出所が「CVE List」の行が補完分です）")
    if cache.get("retention_days"):
        st.caption(
            f"🗂️ 一度収集したバグは、最後に収集結果に現れた日から{cache['retention_days']}日間"
            "保持しています（取得元の一覧から外れた古いバグも消えずに残ります）。"
        )
    display_bug_rows_table(cache["rows"], session_key, f"{label}(キャッシュ)", "cache")
    st.markdown("---")


def render_shodan_exposure_check(session_key, version):
    """
    Shodan（インターネット上に公開されている機器を検索できるサービス）で、
    指定バージョンの機器が実際に何台インターネットに露出しているかを確認する
    ボタンを描画する。SHODAN_API_KEY が未設定、またはこのベンダー向けの
    Shodanクエリが用意されていない場合は何も表示しない。
    /shodan/host/count エンドポイントを使うため、通常の検索と違って
    Shodanのクエリクレジットを消費しない。
    """
    # getattr で防御的に取得する。Streamlit Cloud側のモジュールキャッシュが
    # 古いままの状態（デプロイ直後、プロセス再起動が完了する前など）で
    # SHODAN_PRODUCT_QUERIES が一時的に見つからずAttributeErrorでアプリ全体が
    # 落ちるのを避けるため
    product_query = getattr(analyzer, "SHODAN_PRODUCT_QUERIES", {}).get(session_key)
    if not shodan_api_key or not product_query:
        return
    if st.button(f"🌐 Shodanでインターネット露出数を確認", key=f"{session_key}_shodan_btn"):
        with st.spinner("Shodanに問い合わせ中..."):
            result = analyzer.fetch_shodan_exposure_count(
                product_query, version=version or None, api_key=shodan_api_key
            )
        if "error" in result:
            st.error(f"Shodanへの問い合わせに失敗しました: {result['error']}")
        else:
            st.info(
                f"🌐 推定インターネット露出台数: **{result['total']:,} 件**"
                f"（クエリ: `{result['query']}`）\n\n"
                f"[Shodanで直接確認する]({result['shodan_url']})"
            )


st.subheader("Cisco バグ検索（CSV/Excelアップロード）")

# ファイルアップロード（必須。デフォルトのバグ一覧は読み込まない）
uploaded_file = st.file_uploader(
    "CSV / Excel ファイルをアップロード",
    type=["csv", "xls", "xlsx"],
    help="Nexus 等、Catalyst と列名が異なるエクスポートも自動で列名を認識します"
)

if uploaded_file is not None:
    try:
        filename = uploaded_file.name.lower()
        if filename.endswith(".csv"):
            df = pd.read_csv(uploaded_file)
        else:
            df = pd.read_excel(uploaded_file)
        df.columns = df.columns.str.strip()
        df = analyzer.normalize_bug_columns(df)
    except Exception as e:
        st.error(f"ファイル読み込みエラー: {e}")
        df = None
else:
    df = None

# 翻訳エンジン設定は Cisco 検索・Cisco 以外のベンダー検索の両方で使うため、
# CSV/Excel の読み込み有無に関わらず常に表示する
st.subheader("翻訳設定")
st.markdown("**翻訳エンジン**")
translation_engine = st.radio(
    "翻訳エンジン",
    ["Google", "DeepL", "NVIDIA Riva"],
    horizontal=False,
    index=0,
    label_visibility="collapsed"
)

deepl_api_key = None
nvidia_api_key = None

if translation_engine == "DeepL":
    if DEEPL_AVAILABLE:
        deepl_secret = get_secret("DEEPL_API_KEY")
        if deepl_secret:
            st.caption("✓ Secrets から読み込み済み")
            deepl_api_key = deepl_secret
        else:
            deepl_api_key = st.text_input(
                "DeepL API キー", type="password", placeholder="API キーを入力",
                key="deepl_api_key_input"
            )
        if not deepl_api_key:
            st.warning("DeepL API キーを入力してください")
    else:
        st.warning("deepl ライブラリがインストールされていません")
        translation_engine = "Google"

elif translation_engine == "NVIDIA Riva":
    nvidia_secret = get_secret("NVIDIA_API_KEY")
    if nvidia_secret:
        st.caption("✓ Secrets から読み込み済み")
        nvidia_api_key = nvidia_secret
    else:
        nvidia_api_key = st.text_input(
            "NVIDIA API キー", type="password", placeholder="API キーを入力",
            key="nvidia_api_key_input"
        )
    if not nvidia_api_key:
        st.warning("NVIDIA API キーを入力してください")

# 表示ラベル（"Google"/"DeepL"/"NVIDIA Riva"）を translate_headline() が期待する
# 内部キー（'google'/'deepl'/'nvidia'）に変換する
engine_key_map = {"Google": "google", "DeepL": "deepl", "NVIDIA Riva": "nvidia"}
translation_engine_key = engine_key_map.get(translation_engine, "google")

st.markdown("---")

# Severity フィルタ・AI設定も、Cisco検索・Cisco以外のベンダー貼り付け解析の両方で
# 使うため、CSV/Excel の読み込み有無に関わらず常に表示する
st.subheader("Severity & AI 設定")
st.markdown("**Severity フィルタ**")
severity_filter = st.multiselect(
    "Severity を選択",
    options=[1, 2, 3, 4, 5],
    default=[1, 2, 3],
    label_visibility="collapsed"
)

st.markdown("**AI 分析エンジン**")
use_ai_analysis = st.checkbox("AI による可能性判定を使用", value=False)
if use_ai_analysis:
    st.caption(
        "✓ ONの場合、Excel出力の末尾に「AI解説（内容の解釈）」列が追加され、"
        "各バグについて「何が起きる不具合か」「どんな環境で影響が出得るか」を"
        "AIが日本語で解説します（1行につきAPI呼び出しが1回増えるため、件数が"
        "多いと生成に時間がかかります）。下の「一般的な既知の問題を貼り付けて分析」"
        "でも同様にAI解説列が追加されます。"
    )

groq_api_key = None
gemini_api_key = None
open_router_api_key = None

if use_ai_analysis:
    groq_secret = get_secret("GROQ_API_KEY")
    gemini_secret = get_secret("GEMINI_API_KEY")
    open_router_secret = get_secret("OPENROUTER_API_KEY")

    if not (groq_secret and gemini_secret and open_router_secret):
        st.markdown("API キーを入力（持っているもののみ）:")

    if groq_secret:
        st.caption("✓ Groq: Secrets から読み込み済み")
        groq_api_key = groq_secret
    else:
        groq_api_key = st.text_input(
            "Groq API キー", type="password", placeholder="gsk_...",
            label_visibility="collapsed", key="groq_api_key_input"
        )

    if gemini_secret:
        st.caption("✓ Gemini: Secrets から読み込み済み")
        gemini_api_key = gemini_secret
    else:
        gemini_api_key = st.text_input(
            "Gemini API キー", type="password", placeholder="AIza...",
            label_visibility="collapsed", key="gemini_api_key_input"
        )

    if open_router_secret:
        st.caption("✓ Open Router: Secrets から読み込み済み")
        open_router_api_key = open_router_secret
    else:
        open_router_api_key = st.text_input(
            "Open Router キー", type="password", placeholder="sk-or-...",
            label_visibility="collapsed", key="open_router_api_key_input"
        )

# 翻訳の予備エンジン（Groq/OpenRouter）は、AI解説のチェックボックスとは関係なく
# Secretsにキーがあれば使う（AI解説OFFのとき翻訳だけ英語のままになるのを防ぐ）
translation_groq_api_key = groq_api_key or get_secret("GROQ_API_KEY")
translation_open_router_api_key = open_router_api_key or get_secret("OPENROUTER_API_KEY")

# Shodan（インターネット露出数の確認）は独立した機能のため、AI解説の
# チェックボックスとは関係なく、Secretsにキーがあれば常に有効にする
shodan_api_key = get_secret("SHODAN_API_KEY")

# Cisco PSIRT openVuln API（Cisco公式セキュリティアドバイザリAPI）も同様に、
# AI解説のチェックボックスとは独立してSecretsにキーがあれば常に有効にする
cisco_psirt_client_id = get_secret("PSIRT_CLIENT_ID")
cisco_psirt_client_secret = get_secret("PSIRT_CLIENT_SECRET")

st.markdown("**テキストを翻訳（単体ツール）**")
st.caption(
    "バグ検索とは独立して、任意のテキストを上で選んだ翻訳エンジンで日本語に翻訳できます。"
    "対応パーサーがまだ無いベンダーの文章を一時的に訳したい場合などにお使いください。"
)
standalone_translate_text = st.text_area(
    "翻訳したいテキストを貼り付け",
    height=120,
    key="standalone_translate_text"
)
if st.button("🌍 翻訳する", key="standalone_translate_btn"):
    if not standalone_translate_text.strip():
        st.warning("テキストを貼り付けてください")
    else:
        with st.spinner("翻訳中..."):
            _standalone_translated = translate_headline(
                standalone_translate_text, engine=translation_engine_key,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key
            )
        if _standalone_translated:
            st.text_area(
                "翻訳結果（日本語）", value=_standalone_translated, height=120,
                key="standalone_translate_result"
            )
        else:
            st.error("翻訳に失敗しました。しばらく待ってから再度お試しください。")

st.markdown("---")

if df is not None:
    st.success(f"✓ {len(df)} 件のバグ情報を読み込みました")

    if "bug_analysis" not in st.session_state:
        st.session_state.bug_analysis = {}

    st.markdown("---")

    with st.expander("💾 分析データの管理"):
        col1, col2 = st.columns(2)

        with col1:
            st.write("**分析データをアップロード**")
            uploaded_json = st.file_uploader(
                "JSON ファイルを選択",
                type=["json"],
                key="analysis_uploader"
            )
            if uploaded_json is not None:
                json_content = uploaded_json.read().decode('utf-8')
                loaded_analysis = load_analysis_from_json_ui(json_content)
                if loaded_analysis:
                    st.session_state.bug_analysis.update(loaded_analysis)
                    st.success(f"✓ {len(loaded_analysis)} 件の分析データを読み込みました")

        with col2:
            st.write("**分析データをダウンロード**")
            analysis_json = save_analysis_to_json(st.session_state.bug_analysis)
            st.download_button(
                label="📥 分析結果を JSON でダウンロード",
                data=analysis_json,
                file_name=f"bug_analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json",
                mime="application/json"
            )

    st.markdown("---")
    st.subheader("Cisco IOS バージョンから検索")

    sorted_releases = list_affected_releases(df)

    selected_ios_version = st.selectbox(
        "IOS バージョンを選択",
        [""] + sorted_releases,
        format_func=lambda x: "バージョンを選択..." if x == "" else x
    )

    st.markdown("---")

    st.caption("キーワードを一括追加:")
    cat_cols = st.columns(len(FEATURE_KEYWORD_CATEGORIES))
    for cat_col, cat in zip(cat_cols, FEATURE_KEYWORD_CATEGORIES):
        with cat_col:
            st.checkbox(
                cat,
                key=f"feature_cat_{cat}",
                on_change=_rebuild_feature_keywords,
                help=", ".join(FEATURE_KEYWORD_CATEGORIES[cat]),
            )

    col1, col2 = st.columns(2)

    with col1:
        feature = st.text_input(
            "機能を入力（Product / Headline）",
            key="feature",
            placeholder='例：VPN Multicast BGP、または "Catalyst 9300" VPN',
            help="カンマまたはスペース（全角/半角）区切りで複数キーワードを指定するとOR検索になります。"
                 "スペースを含む語をそのまま1語で検索したい場合はダブルクォートで囲んでください"
                 "（例: '\"Catalyst 9300\" VPN' なら Catalyst 9300 を1語として、VPNを別語としてOR検索）。"
                 "上のチェックボックスでカテゴリ用語を一括追加できます（手入力した内容は消えます）。"
        )

    with col2:
        version = st.text_input(
            "バージョンを入力（Known Affected Release）",
            placeholder="例：17.12.4, 17.15.2, etc."
        )

    search_button = st.button("🔎 バグを検索", type="primary")
    if search_button:
        st.session_state["has_run_search"] = True

    st.markdown("---")

    if selected_ios_version:
        st.info(f"📋 **IOS {selected_ios_version} のリリースノート情報**")

        ios_mask = df.apply(
            lambda row: version_affects_bug(
                row["Known Affected Release(s)"], row.get("Known Fixed Releases"), selected_ios_version
            ),
            axis=1,
        )
        ios_bugs = df[ios_mask].copy()

        if len(ios_bugs) > 0:
            st.write(f"**このバージョンに影響するバグ: {len(ios_bugs)} 件**")
            st.caption(
                "⚠️ 旧バージョンから未修正のまま続いている推測分を含みます。"
                "中間バージョンで実際に発生するとは限りません。"
            )

            with st.expander("🔍 このバージョンのリリースノート内のバグ情報"):
                for idx, bug in ios_bugs.head(10).iterrows():
                    col1, col2, col3 = st.columns([2, 1, 1])
                    with col1:
                        st.write(f"**{bug['BUG Id']}** - {bug['BUG headline'][:60]}")
                    with col2:
                        severity = bug['Bug Severity']
                        st.write(f"Severity: {severity}")
                    with col3:
                        st.write(f"Status: {bug['Bug Status']}")

                if len(ios_bugs) > 10:
                    st.caption(f"... 他 {len(ios_bugs) - 10} 件")
        else:
            st.write("このバージョンのバグ情報がありません")

        st.markdown("---")

    if st.session_state.get("has_run_search", False):
        sort_by_ui = st.selectbox(
            "ソート順",
            ["Bug Severity (高い順)", "Last Modified (新しい順)", "Bug ID"]
        )
        sort_by_map = {
            "Bug Severity (高い順)": "severity",
            "Last Modified (新しい順)": "last_modified",
            "Bug ID": "bug_id",
        }

        results = search_bugs(
            df,
            feature=feature,
            version=version,
            severity=severity_filter,
            ios_version=selected_ios_version,
            sort_by=sort_by_map[sort_by_ui],
        )

        st.subheader(f"検索結果: {len(results)} 件")

        if version or selected_ios_version:
            st.caption(
                "⚠️ バージョン検索は「これ以前のバージョンから影響していて、まだ修正版が"
                "出ていない」バグも推測で含めています。中間バージョン（例: 17.15.2 のみ"
                "記載されている場合の 17.15.4 など）で実際に発生するとは限らないため、"
                "重要な判断の前に各バグページで実際の影響バージョンを確認してください。"
            )

        if len(results) > 0:
            _default_show_notes = len(results) <= 15
            show_release_note_cols = st.checkbox(
                f"「症状/回避策/詳細説明」の日本語訳（またはAI要約）をこの一覧に表示する"
                f"（{len(results)} 件 - バグ1件につき翻訳APIを最大3回呼ぶため、件数が多いと数分かかることがあります）",
                value=_default_show_notes,
                key="show_release_note_cols"
            )

            display_results = results.copy()
            total_rows = len(display_results)

            def _translate_or_summarize_ja(text):
                if not text:
                    return ""
                if use_ai_analysis and (groq_api_key or gemini_api_key or open_router_api_key):
                    summary = analyzer.summarize_technical_text_ja(
                        text, groq_key=groq_api_key, gemini_key=gemini_api_key,
                        open_router_key=open_router_api_key
                    )
                    if summary:
                        return summary
                return translate_headline(
                    text, engine=translation_engine_key,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key
                )

            def _extract_ja_release_note_fields(note):
                if pd.isna(note):
                    note = ""
                sections = parse_release_note(note)
                symptom_ja = _translate_or_summarize_ja(sections.get("症状", ""))
                workaround_ja = _translate_or_summarize_ja(sections.get("回避策", ""))
                detail_ja = _translate_or_summarize_ja(sections.get("詳細説明", ""))
                return pd.Series({
                    "症状 (日本語)": symptom_ja,
                    "回避策 (日本語)": workaround_ja,
                    "詳細説明 (日本語)": detail_ja,
                })

            # 見出しの翻訳（バグ1件につき翻訳API 1回）: 進捗バー付きで1件ずつ処理する
            progress_bar = st.progress(0.0, text=f"見出しを翻訳中... (0/{total_rows})")
            headlines_ja = []
            for i, headline in enumerate(display_results["BUG headline"], 1):
                headlines_ja.append(translate_headline(
                    headline, engine=translation_engine_key,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key
                ))
                progress_bar.progress(i / total_rows, text=f"見出しを翻訳中... ({i}/{total_rows})")
            progress_bar.empty()

            display_results["BUG headline (日本語)"] = headlines_ja
            display_results["BUG headline (英語原文)"] = display_results["BUG headline"]
            display_results["発生可能性"] = display_results["BUG Id"].apply(
                lambda x: st.session_state.bug_analysis.get(x, {}).get("possibility", "-")
            )

            if show_release_note_cols:
                # 症状/回避策/詳細説明の翻訳（バグ1件につき翻訳API 最大3回）: こちらも進捗バー付き
                progress_bar2 = st.progress(0.0, text=f"症状/回避策/詳細説明を翻訳中... (0/{total_rows})")
                release_note_rows = []
                for i, note in enumerate(display_results["Release Note Enclosure"], 1):
                    release_note_rows.append(_extract_ja_release_note_fields(note))
                    progress_bar2.progress(i / total_rows, text=f"症状/回避策/詳細説明を翻訳中... ({i}/{total_rows})")
                progress_bar2.empty()

                display_results = pd.concat(
                    [display_results.reset_index(drop=True), pd.DataFrame(release_note_rows).reset_index(drop=True)],
                    axis=1
                )
                display_results.index = results.index
            else:
                display_results["症状 (日本語)"] = ""
                display_results["回避策 (日本語)"] = ""
                display_results["詳細説明 (日本語)"] = ""

            display_results["利用機能"] = display_results["BUG headline"].apply(analyzer.classify_bug_feature)
            display_results["素因"] = display_results["BUG headline"].apply(analyzer.classify_bug_symptom)

            # 指定バージョンへの影響有無（IOSバージョン選択 or バージョン入力のいずれか）を
            # 「発生しやすさ」推定の補足情報として使う
            _impact_target = selected_ios_version or version or None
            if _impact_target:
                display_results["_target_affected"] = display_results.apply(
                    lambda row: version_affects_bug(
                        row["Known Affected Release(s)"], row.get("Known Fixed Releases"), _impact_target
                    ), axis=1
                )
                impact_col_name = f"{_impact_target}影響"
                display_results[impact_col_name] = display_results["_target_affected"].map(
                    {True: "影響あり", False: "対象外"}
                )
            else:
                impact_col_name = None

            display_results["発生しやすさ (推定)"] = display_results.apply(
                lambda row: analyzer.estimate_occurrence_likelihood(
                    row["Bug Status"], row["BUG headline"],
                    target_affected=(row["_target_affected"] if _impact_target else None)
                ), axis=1
            )

            display_cols = ["BUG Id", "BUG headline (日本語)", "BUG headline (英語原文)", "Bug Severity", "Bug Status",
                          "Known Affected Release(s)", "Known Fixed Releases",
                          "利用機能", "素因"]
            if impact_col_name:
                display_cols.append(impact_col_name)
            display_cols += ["症状 (日本語)", "回避策 (日本語)", "詳細説明 (日本語)",
                              "発生可能性", "発生しやすさ (推定)", "URL"]

            ai_summary_note = (
                "「AI による可能性判定を使用」がONでキー設定済みの場合、これらはログの詳細を除いた"
                "AI要約（そのキーのAPI利用量を消費）になります。OFFの場合は通常の機械翻訳です。"
                if (use_ai_analysis and (groq_api_key or gemini_api_key or open_router_api_key))
                else "「AI による可能性判定を使用」をONにしキーを設定すると、これらをAIが生ログを除いた"
                     "要点のみに要約するようになります（そのキーのAPI利用量を消費）。"
            )
            st.caption(
                "「発生可能性」は下の「詳細情報」でバグを選択して手動評価するか、AI分析を行うと更新されます"
                "（未評価は「-」）。実際のヒット件数に基づく統計値ではなく、目安としてご利用ください。"
                "「症状」「回避策」「詳細説明」はリリースノートから抽出したものです（無い場合は空欄）。"
                "「利用機能」「素因」「発生しやすさ(推定)」はヘッドラインのキーワードとステータスからの"
                "自動推定であり、統計的根拠のある値ではありません。"
                "件数が多いと翻訳に時間がかかることがあります。 " + ai_summary_note
            )
            st.caption("📋 見出し等をコピーしたい場合: セルをクリックしてドラッグで範囲選択 →Ctrl+C（Macは⌘+C）でコピーできます"
                       "（うまくいかない場合は下の「テキストでコピー」を開いてください）")
            st.dataframe(
                display_results[display_cols],
                width="stretch",
                hide_index=True
            )

            with st.expander("📋 テキストでコピー（表がコピーできない場合用）"):
                _copy_table = display_results[display_cols].fillna("")
                _copy_text = "\t".join(display_cols) + "\n" + "\n".join(
                    "\t".join(str(v) for v in row) for row in _copy_table.itertuples(index=False)
                )
                st.text_area(
                    "クリックして全選択（Ctrl+A/⌘+A）→コピー（Ctrl+C/⌘+C）",
                    value=_copy_text,
                    height=200,
                    key="cisco_results_table_text",
                )

            st.markdown("---")
            st.markdown("### 📥 結果のエクスポート")

            export_results = display_results[display_cols].copy()
            export_results["関連機能"] = export_results["BUG Id"].apply(
                lambda x: ", ".join(st.session_state.bug_analysis.get(x, {}).get("tags", []))
            )
            export_results["コメント"] = export_results["BUG Id"].apply(
                lambda x: st.session_state.bug_analysis.get(x, {}).get("comment", "")
            )

            csv_data = export_results.to_csv(index=False)

            # Excel エクスポート用パラメータ
            search_params = {
                "feature": feature,
                "version": version,
                "severity": severity_filter
            }

            # 上の一覧表の「症状/回避策/詳細説明を表示する」チェックボックス（show_release_note_cols）
            # の結果をそのまま使う。display_results に既に日本語訳/AI要約が入っているため、
            # Excel側で二重に翻訳APIを呼び直すことはしない（以前は別チェックボックスで
            # 独立に再翻訳しており、両方ONの場合に翻訳が2倍走っていた）
            if show_release_note_cols:
                st.caption("Excelにも上の「症状/回避策/詳細説明」列を含めます（一覧表と同じ内容、再翻訳はしません）。")

            # Excel ファイルを生成（display_results には翻訳済み見出し列・症状等が入っている）
            excel_data = create_excel_report(
                display_results, st.session_state.bug_analysis, search_params,
                include_release_notes=show_release_note_cols,
                translation_engine=translation_engine_key,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=groq_api_key, gemini_api_key=gemini_api_key,
                open_router_api_key=open_router_api_key,
                target_version=_impact_target,
            )

            # 統合Excel出力（Palo Alto / YAMAHA 等との合体）用に、最新の検索結果を保持しておく
            st.session_state["combined_export_cisco"] = {
                "results": display_results,
                "analysis_data": dict(st.session_state.bug_analysis),
                "search_params": search_params,
                "include_release_notes": show_release_note_cols,
                "translation_engine": translation_engine_key,
                "deepl_api_key": deepl_api_key,
                "nvidia_api_key": nvidia_api_key,
                "groq_api_key": groq_api_key,
                "gemini_api_key": gemini_api_key,
                "open_router_api_key": open_router_api_key,
                "target_version": _impact_target,
            }

            col1, col2, col3, col4 = st.columns(4)

            with col1:
                st.download_button(
                    label="📊 Excel でダウンロード",
                    data=excel_data,
                    file_name=f"cisco_bug_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                )

            with col2:
                st.download_button(
                    label="📄 CSV でダウンロード",
                    data=csv_data,
                    file_name=f"bug_search_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
                    mime="text/csv"
                )

            with col3:
                analysis_json = save_analysis_to_json(st.session_state.bug_analysis)
                st.download_button(
                    label="📋 分析結果を JSON で",
                    data=analysis_json,
                    file_name=f"bug_analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json",
                    mime="application/json"
                )

            with col4:
                combined_export = {
                    "timestamp": datetime.now().isoformat(),
                    "search_params": search_params,
                    "results": export_results.to_dict('records')
                }
                st.download_button(
                    label="📦 完全レポート",
                    data=json.dumps(combined_export, ensure_ascii=False, indent=2),
                    file_name=f"bug_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json",
                    mime="application/json"
                )

            st.markdown("---")
            st.markdown("### 詳細情報")
            selected_idx = st.selectbox(
                "詳細を見るバグを選択",
                range(len(results)),
                format_func=lambda x: f"{results.iloc[x]['BUG Id']} - {translate_headline(results.iloc[x]['BUG headline'], engine=translation_engine_key, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key, groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key)}"
            )

            if selected_idx is not None:
                bug = results.iloc[selected_idx]

                col1, col2, col3 = st.columns(3)
                with col1:
                    st.metric("Bug ID", bug["BUG Id"])
                with col2:
                    severity = int(bug["Bug Severity"]) if pd.notna(bug["Bug Severity"]) else 0
                    st.metric("重要度", severity)
                with col3:
                    st.metric("ステータス", bug["Bug Status"])

                headline_en = bug["BUG headline"]
                headline_ja = translate_headline(headline_en, engine=translation_engine_key, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                                                 groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key)

                st.write("**タイトル（日本語）:**", _translated_headline_or_fallback(
                    {"headline_ja": headline_ja, "headline_en": headline_en}
                ))
                st.caption(f"英語: {headline_en}")
                if translation_engine != "Google":
                    st.caption(f"翻訳エンジン: {translation_engine}")

                st.markdown("---")
                st.markdown("### 📊 バグ分析")

                bug_id = bug["BUG Id"]
                if bug_id not in st.session_state.bug_analysis:
                    st.session_state.bug_analysis[bug_id] = {
                        "possibility": "Medium",
                        "tags": [],
                        "comment": "",
                        "ai_assessment": None
                    }

                analysis = st.session_state.bug_analysis[bug_id]

                release_note = bug["Release Note Enclosure"]

                col1, col2 = st.columns(2)
                with col1:
                    if use_ai_analysis and (groq_api_key or gemini_api_key or open_router_api_key):
                        if st.button("🤖 AI で分析", key=f"ai_btn_{bug_id}"):
                            with st.spinner("AI が分析中..."):
                                assessment = assess_bug_possibility(
                                    headline_ja,
                                    release_note,
                                    analysis["comment"],
                                    groq_key=groq_api_key,
                                    gemini_key=gemini_api_key,
                                    open_router_key=open_router_api_key
                                )

                                if assessment:
                                    st.session_state.bug_analysis[bug_id]["ai_assessment"] = assessment
                                    st.success(f"✓ {assessment['engine']} で分析完了")
                                else:
                                    st.error("AI による分析に失敗しました。API キーを確認してください。")

                    if analysis["ai_assessment"]:
                        st.info(f"**AI 分析結果（{analysis['ai_assessment']['engine']}）:**\n\n{analysis['ai_assessment']['result']}")

                with col2:
                    pass

                st.markdown("---")
                col1, col2 = st.columns(2)
                with col1:
                    possibility = st.selectbox(
                        "発生の可能性",
                        ["Low", "Medium", "High"],
                        index=["Low", "Medium", "High"].index(analysis["possibility"]),
                        key=f"possibility_{bug_id}"
                    )
                    analysis["possibility"] = possibility

                with col2:
                    tags = st.multiselect(
                        "関連機能タグ",
                        ["VPN", "Routing", "Multicast", "Security", "DHCP", "Access List", "QoS", "OSPF", "BGP", "その他"],
                        default=analysis["tags"],
                        key=f"tags_{bug_id}"
                    )
                    analysis["tags"] = tags

                comment = st.text_area(
                    "このバグについてのコメント",
                    value=analysis["comment"],
                    height=80,
                    key=f"comment_{bug_id}"
                )
                analysis["comment"] = comment

                sections = parse_release_note(release_note)

                if sections:
                    st.markdown("### 📋 リリースノート情報（日本語）")

                    for section_name, content in sections.items():
                        content_ja = translate_headline(
                            content, engine=translation_engine_key,
                            deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                            groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key
                        )
                        st.write(f"**{section_name}:**")
                        st.caption(content_ja)
                        with st.expander("英語原文"):
                            st.caption(content)

                    # Cisco 公式ドキュメントへのリンク
                    affected_releases = str(bug["Known Affected Release(s)"]).split()
                    if affected_releases:
                        first_version = affected_releases[0]
                        product = bug["Product - Series"].split(',')[0].strip()
                        release_url = get_cisco_release_notes_url(product, first_version)

                        if release_url:
                            st.info(
                                f"📚 **参考資料**: "
                                f"[Cisco 公式リリースノート - {product} {first_version}]({release_url})"
                            )

                st.markdown("---")
                st.write("**製品:**", bug["Product - Series"])
                st.write("**影響を受けるバージョン:**", bug["Known Affected Release(s)"])
                st.write("**修正バージョン:**", bug["Known Fixed Releases"])
                st.write("**最終更新:**", bug["Last Modified"])

                col1, col2 = st.columns(2)
                with col1:
                    st.write("**参照リンク:**")
                    st.write(f"[Cisco Bug Search で詳細を確認]({bug['URL']})")

                with st.expander("📄 リリースノート全体"):
                    clean_note = clean_html_tags(release_note)
                    st.text(clean_note)
        else:
            st.warning("該当するバグが見つかりませんでした")
elif uploaded_file is None:
    st.info("👆 CSV / Excel ファイルをアップロードしてください。")

st.markdown("---")

st.markdown("### 🌐 Cisco 以外のベンダー（Palo Alto / YAMAHA 等）を検索")
st.caption(
    "Cisco のような構造化データが無いベンダーは、NVD（米国立脆弱性データベース）を"
    "キーワード検索します。バージョンを指定すると、NVD のバージョン範囲データから"
    "「影響あり / 対象外・修正済みの可能性」を判定します（データが無い場合は判定不可）。"
)
st.caption(
    "💡 検索キーワード・バージョンの確認先（参考）: "
    "PAN-OS リリースノート一覧 → https://docs.paloaltonetworks.com/pan-os ／ "
    "YAMAHA ファームウェアダウンロード・リビジョン情報 → https://network.yamaha.com/support/download"
)

cve_col1, cve_col2 = st.columns(2)
with cve_col1:
    cve_keyword = st.text_input(
        "検索キーワード",
        placeholder="例: PAN-OS 11.1.2 / Yamaha RTX830",
        key="cve_keyword"
    )
with cve_col2:
    cve_target_version = st.text_input(
        "バージョン（任意、影響有無を判定したい場合）",
        placeholder="例: 11.1.2",
        key="cve_target_version"
    )

nvd_secret = get_secret("NVD_API_KEY")
if nvd_secret:
    st.caption("✓ NVD API キー: Secrets から読み込み済み")
    nvd_api_key = nvd_secret
else:
    nvd_api_key = st.text_input(
        "NVD API キー（任意、無くても検索可・レート制限が緩和される）",
        type="password",
        key="nvd_api_key_input"
    )

if st.button("🔎 CVE を検索", key="cve_search_btn"):
    if not cve_keyword:
        st.warning("検索キーワードを入力してください")
    else:
        with st.spinner("NVD を検索中..."):
            cve_results = analyzer.search_cve_with_translation(
                cve_keyword,
                engine=translation_engine_key,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                api_key=nvd_api_key or None,
                target_version=cve_target_version or None,
            )

        if isinstance(cve_results, dict) and "error" in cve_results:
            st.error(f"NVD への問い合わせに失敗しました: {cve_results['error']}")
        elif not cve_results:
            st.warning("該当する CVE が見つかりませんでした")
        else:
            # 深刻度（CVSS）の高い順に並べ替える。CVSS 不明のものは末尾へ
            cve_results = sorted(
                cve_results,
                key=lambda r: r["cvss_score"] if r["cvss_score"] is not None else -1,
                reverse=True,
            )

            st.success(f"✓ {len(cve_results)} 件見つかりました")
            for r in cve_results:
                label = f"[{r['severity_ja']}] {r['cve_id']}"
                if cve_target_version:
                    label += f" - {r['affected_ja']}"
                with st.expander(label):
                    st.write(r["description_ja"])
                    st.caption(f"英語原文: {r['description_en']}")
                    published = r["published"][:10] if r["published"] else "-"
                    st.write(f"CVSS: {r['cvss_score'] if r['cvss_score'] is not None else '-'}　公開日: {published}")
                    st.write(f"[参考リンク]({r['url']})")

            # 統合Excel出力用に、CVE検索結果を保持しておく（日本語訳をメイン列、英語原文は参考列として末尾に）
            cve_rows = [
                [
                    r["cve_id"], r["severity_ja"], r["cvss_score"],
                    r.get("affected_ja", "-"), r["description_ja"],
                    r["published"][:10] if r["published"] else "-", r["url"],
                    r["description_en"],
                ]
                for r in cve_results
            ]
            st.session_state["combined_export_cve"] = {
                "name": f"CVE検索({cve_keyword[:15]})",
                "headers": ["CVE ID", "深刻度", "CVSS", "影響有無", "概要(日本語)", "公開日", "参考リンク",
                            "概要(英語原文・参考)"],
                "rows": cve_rows,
            }

st.markdown("---")
st.markdown("### 🌐 各ベンダー共通の参考サイト")
st.caption(
    "CVSSだけでなく、実際に悪用されているか（KEV）・悪用される確率（EPSS）も踏まえて"
    "優先度を判断することをおすすめします。以下は各行の「KEV」「EPSS」列のもとになって"
    "いる情報源、および調査に便利な一般的なサイトです。"
)
st.info(
    "- CISA KEV（実際に悪用が確認された既知の脆弱性カタログ）: https://www.cisa.gov/known-exploited-vulnerabilities-catalog\n"
    "- FIRST EPSS（悪用予測確率スコア）: https://www.first.org/epss/\n"
    "- CVE Details（CVSS・EPSS・製品別統計など、調査初動に見やすいまとめサイト）: https://www.cvedetails.com/\n"
    "- Cisco Security Advisories（Cisco公式セキュリティアドバイザリ）: https://sec.cloudapps.cisco.com/security/center/publicationListing.x\n"
    "- Cisco Bug Search Tool（Cisco公式バグ検索、要ログイン）: https://bst.cloudapps.cisco.com/bugsearch/"
)

st.markdown("### ⚡ F5 / Palo Alto / FortiGate / Catalyst 9300 / IOS XE / NX-OS をまとめて検索")
st.caption(
    "6機種分のNVD検索をスレッドで並列実行します。1件ずつ検索ボタンを押す場合に"
    "比べ、待ち時間が『6件の合計』ではなく『一番遅い1件』に近くなります。"
    "各セクションの検索キーワード・対象バージョンの入力欄はそのまま使われます。"
)
# NX-OSリリースノート（CSCの一般バグ）の収集元セレクトと、ライブ検索時の読み込み量。
# 全ページ（約36ページ・1100件超）を毎回読んで翻訳すると遅いため、ライブ検索では
# 各トレインの新しい2版だけを読み、新しい順に30件まで表示する（全体は日次収集のキャッシュ）
_NXOS_SOURCE_MAP = {"両方": "both", "NVDのみ": "nvd", "NX-OSリリースノートのみ": "release_notes"}
NXOS_LIVE_RN_PAGES_PER_TRAIN = 2
NXOS_LIVE_RN_LIMIT = 30
# IOS XE（Catalyst 9300）リリースノートの収集元セレクトと、ライブ検索時の読み込み量
# （1系統1ページ。ライブ検索では新しい4系統だけを読み、新しい順に30件まで表示する）
_IOSXE_SOURCE_MAP = {"両方": "both", "NVDのみ": "nvd", "IOS XEリリースノートのみ": "release_notes"}
IOSXE_LIVE_RN_MAX_TRAINS = 4
IOSXE_LIVE_RN_LIMIT = 30

_COMBO_LABELS = {
    "f5": "F5 BIG-IP", "paloalto": "Palo Alto (PAN-OS)", "fortigate": "FortiGate (FortiOS)",
    "catalyst9300": "Catalyst 9300", "iosxe": "Cisco IOS XE", "nxos": "Cisco NX-OS",
}


def _combo_on_done(key, result, done, total, progress_bar, started, done_area):
    """並列検索で1機種終わるごとに、進捗率を更新し、その機種の結果をすぐ表示する"""
    label = _COMBO_LABELS.get(key, key)
    # 下の各セクションにも、終わった機種から結果を反映しておく
    _save_last_search(key, result, f"{label}(並列検索)")
    pct = int(done * 100 / total)
    done_keys = st.session_state.setdefault("_combo_done", set())
    done_keys.add(key)
    remaining = [v for k, v in _COMBO_LABELS.items() if k not in done_keys]
    progress_bar.progress(
        done / total,
        text=f"{pct}% 完了（{done}/{total}機種、経過 {int(time.time() - started)}秒）"
             + (f" ／ 検索中: {', '.join(remaining)}" if remaining else ""),
    )
    with done_area:
        if isinstance(result, dict) and "error" in result:
            st.error(f"❌ {label}: 取得に失敗しました（{result['error']}）")
        elif not result:
            st.warning(f"⚠️ {label}: 該当なし")
        else:
            with st.expander(f"✅ {label}: {len(result)} 件（新しい順の先頭10件。全件は下の{label}セクション）"):
                st.dataframe(pd.DataFrame([
                    {"日付": r.get("date") or "不明", "ID": r.get("id"), "対象製品": _row_product(r),
                     "見出し": _translated_headline_or_fallback(r)}
                    for r in result[:10]
                ]), hide_index=True, width="stretch")


if st.button("🚀 6機種をまとめて検索（並列実行）", key="combo_vendor_search_btn"):
    st.session_state["_combo_done"] = set()
    _combo_started = time.time()
    _combo_progress = st.progress(
        0.0, text=f"0% 完了（0/6機種） ／ 検索中: {', '.join(_COMBO_LABELS.values())}"
    )
    _combo_done_area = st.container()
    with st.spinner("終わった機種から順に、下に結果を表示します..."):
        _combo_results = analyzer.search_vendor_bugs_parallel({
            "f5": (analyzer.search_f5_bigip_tmm_bugs, dict(
                source={"両方": "both", "NVDのみ": "nvd", "F5バグトラッカーのみ": "bugtracker"}[st.session_state.get("f5_source", "両方")],
                nvd_keyword=st.session_state.get("f5_nvd_keyword", "BIG-IP"),
                bug_ids=(
                    [b.strip() for b in st.session_state.get("f5_bug_ids_input", "").split(",") if b.strip()] or None
                ),
                translate_engine=translation_engine_key,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                nvd_api_key=get_secret("NVD_API_KEY") or st.session_state.get("f5_nvd_api_key_input") or None,
                target_version=st.session_state.get("f5_target_version") or None,
            )),
            "paloalto": (analyzer.search_paloalto_bugs, dict(
                nvd_keyword=st.session_state.get("paloalto_keyword", "\"Palo Alto\" PAN-OS"),
                source={"両方": "both", "NVDのみ": "nvd", "PAN-OSリリースノートのみ": "release_notes"}[
                    st.session_state.get("paloalto_source", "両方")
                ],
                translate_engine=translation_engine_key,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                nvd_api_key=get_secret("NVD_API_KEY") or st.session_state.get("paloalto_nvd_api_key_input") or None,
                target_version=st.session_state.get("paloalto_target_version") or None,
            )),
            "fortigate": (analyzer.search_fortigate_bugs, dict(
                nvd_keyword=st.session_state.get("fortigate_keyword", "FortiOS"),
                source={"両方": "both", "NVDのみ": "nvd", "FortiGuard PSIRTのみ": "fortiguard"}[
                    st.session_state.get("fortigate_source", "両方")
                ],
                translate_engine=translation_engine_key,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                nvd_api_key=get_secret("NVD_API_KEY") or st.session_state.get("fortigate_nvd_api_key_input") or None,
                target_version=st.session_state.get("fortigate_target_version") or None,
            )),
            "catalyst9300": (analyzer.search_iosxe_bugs, dict(
                nvd_keyword=st.session_state.get("catalyst9300_keyword", "\"Catalyst 9300\""),
                source=_IOSXE_SOURCE_MAP[st.session_state.get("catalyst9300_source", "両方")],
                release_notes_max_trains=IOSXE_LIVE_RN_MAX_TRAINS,
                release_notes_limit=IOSXE_LIVE_RN_LIMIT,
                translate_engine=translation_engine_key,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                nvd_api_key=get_secret("NVD_API_KEY") or st.session_state.get("catalyst9300_nvd_api_key_input") or None,
                target_version=st.session_state.get("catalyst9300_target_version") or None,
                psirt_product="Cisco Catalyst 9300",
                cisco_psirt_client_id=cisco_psirt_client_id, cisco_psirt_client_secret=cisco_psirt_client_secret,
            )),
            "iosxe": (analyzer.search_iosxe_bugs, dict(
                nvd_keyword=st.session_state.get("iosxe_keyword", "\"IOS XE\""),
                release_notes_models=analyzer.IOSXE_RN_MODELS,
                source=_IOSXE_SOURCE_MAP[st.session_state.get("iosxe_source", "両方")],
                release_notes_max_trains=IOSXE_LIVE_RN_MAX_TRAINS,
                release_notes_limit=IOSXE_LIVE_RN_LIMIT,
                translate_engine=translation_engine_key,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                nvd_api_key=get_secret("NVD_API_KEY") or st.session_state.get("iosxe_nvd_api_key_input") or None,
                target_version=st.session_state.get("iosxe_target_version") or None,
                psirt_os_type="iosxe", psirt_product="Cisco IOS XE",
                cisco_psirt_client_id=cisco_psirt_client_id, cisco_psirt_client_secret=cisco_psirt_client_secret,
            )),
            "nxos": (analyzer.search_nxos_bugs, dict(
                nvd_keyword=st.session_state.get("nxos_keyword", "NX-OS NXOS \"Cisco Nexus\""),
                source=_NXOS_SOURCE_MAP[st.session_state.get("nxos_source", "両方")],
                release_notes_pages_per_train=NXOS_LIVE_RN_PAGES_PER_TRAIN,
                release_notes_limit=NXOS_LIVE_RN_LIMIT,
                translate_engine=translation_engine_key,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                nvd_api_key=get_secret("NVD_API_KEY") or st.session_state.get("nxos_nvd_api_key_input") or None,
                target_version=st.session_state.get("nxos_target_version") or None,
                cisco_psirt_client_id=cisco_psirt_client_id, cisco_psirt_client_secret=cisco_psirt_client_secret,
            )),
        }, on_done=lambda k, r, d, t: _combo_on_done(k, r, d, t, _combo_progress, _combo_started, _combo_done_area))
    st.success(
        f"並列検索が完了しました（{int(time.time() - _combo_started)}秒）。"
        "各セクションの結果表示もご確認ください。"
    )

st.markdown("---")
st.markdown("### 🔧 F5 BIG-IP バグ検索")
st.caption(
    "NVD（CVE/CVSSを集約する米国立脆弱性データベース）と、F5公式バグトラッカー"
    "（CVEにならない一般的な既知の問題）の両方から、BIG-IP全般（TMM/TMOS/ASM/APM/"
    "AFM/vCMP等、特定モジュールに限定しない）のバグを収集し、対象OS（BIG-IP"
    "バージョン）と見出しを新しい順（日付が新しいもの順、不明なものは末尾）に"
    "一覧表示します。"
)
st.info(
    "💡 F5公式バグトラッカーには検索フォームがある想定ですが、この環境からは "
    "cdn.f5.com への通信がネットワークポリシーでブロックされており、検索ページの"
    "実際のHTML構造を確認できていません。そのため個別のBug IDページ（Web検索で"
    "TMM関連と確認済みのものをデフォルトで収録）を1件ずつ取得する方式にして"
    "います。ご自身で見つけたBug IDがあれば下の欄に追加できます。"
)
st.info(
    "💡 NVDへの登録はF5公式発表より遅れることがあります。最新のセキュリティ情報は"
    "下記のF5公式ページも合わせてご確認ください。\n\n"
    "- F5セキュリティ通知の概要（K12201527）: https://my.f5.com/manage/s/article/K12201527\n"
    "- F5 Quarterly/Out-of-band Security Notification（要ログイン）: https://my.f5.com/manage/s/"
)

display_vendor_bug_cache("f5", "F5 BIG-IP")

f5_col1, f5_col2 = st.columns(2)
with f5_col1:
    f5_source = st.selectbox(
        "収集元",
        options=["両方", "NVDのみ", "F5バグトラッカーのみ"],
        key="f5_source"
    )
    f5_nvd_keyword = st.text_input(
        "NVD検索キーワード（スペース区切りでOR検索。ダブルクォートで囲むとAND扱い。"
        "※NVDのCVE説明文には「LTM」等のモジュール名がほぼ記載されないため、"
        "LTM限定の絞り込みはできません。LTM関連の既知バグはF5公式バグトラッカー欄をご覧ください）",
        value="BIG-IP",
        key="f5_nvd_keyword"
    )
with f5_col2:
    f5_target_version = st.text_input(
        "対象バージョン（任意、NVD結果の影響有無を判定したい場合）",
        placeholder="例: 17.1.1",
        key="f5_target_version"
    )
    f5_bug_ids_input = st.text_input(
        "追加のBug ID（任意、カンマ区切り）",
        placeholder="例: 1006509, 993921",
        key="f5_bug_ids_input"
    )

f5_nvd_api_key = get_secret("NVD_API_KEY") or st.text_input(
    "NVD API キー（任意、無くても検索可・レート制限が緩和される）",
    type="password", key="f5_nvd_api_key_input"
)

render_shodan_exposure_check("f5", f5_target_version)

if st.button("🔎 F5 BIG-IP バグを検索", key="f5_search_btn"):
    _f5_source_map = {"両方": "both", "NVDのみ": "nvd", "F5バグトラッカーのみ": "bugtracker"}
    _f5_bug_ids = (
        [b.strip() for b in f5_bug_ids_input.split(",") if b.strip()] or None
        if f5_bug_ids_input else None
    )
    with st.spinner("収集中..."):
        f5_results = analyzer.search_f5_bigip_tmm_bugs(
            source=_f5_source_map[f5_source],
            nvd_keyword=f5_nvd_keyword,
            bug_ids=_f5_bug_ids,
            translate_engine=translation_engine_key,
            deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
            nvd_api_key=f5_nvd_api_key or None,
            target_version=f5_target_version or None,
        )
    _save_last_search("f5", f5_results, f"F5 BIG-IP({f5_nvd_keyword[:15]})")

# ライブ検索結果は session_state に保持し、他ベンダーのボタン操作等で
# スクリプトが再実行されても表示が消えないようにする
show_live_results("f5", "F5 BIG-IP", "該当するバグ/CVEが見つかりませんでした")

st.markdown("---")


def render_vendor_bug_search(title, icon, session_key, default_keyword, version_placeholder="例: 11.1.2",
                              official_links=None, psirt_os_type=None, psirt_product=None, fortiguard=False,
                              panos_release_notes=False, extra_note=None, version_extractor=None,
                              nxos_release_notes=False, iosxe_release_notes=False, iosxe_rn_models=("9300",)):
    """
    Palo Alto / FortiGate 等、F5のような個別バグIDページの公開トラッカーが
    確認できていないベンダー向けの、NVDベースのバグ検索UIを描画する共通関数。
    対象OS（バージョン）・見出し（日本語）を新しい順に一覧表示する。

    official_links: [(表示名, URL), ...]。NVDはセキュリティ脆弱性（CVE）のみを
        対象とするため、ベンダー公式のセキュリティアドバイザリ一覧など、
        NVDより早く・網羅的に情報が出る参考リンクがあれば併せて案内する。
    psirt_os_type / psirt_product: 指定すると、NVD検索結果にCisco PSIRT
        openVuln API（Cisco公式セキュリティアドバイザリAPI）のアドバイザリも
        合流させる（Secretsに PSIRT_CLIENT_ID / PSIRT_CLIENT_SECRET
        が設定されている場合のみ）。psirt_os_type はOS種別+対象バージョンでの
        検索（例: "iosxe"）、psirt_product は製品名での検索（例:
        "Cisco Catalyst 9300"）に使う。
    fortiguard: Trueにすると、NVD検索結果にFortiGuard PSIRTアドバイザリRSS
        フィード（認証不要、全Fortinet製品横断で直近50件）のうち、タイトル/
        本文に"FortiGate"/"FortiOS"を含むものを合流させる収集元セレクトを表示する。
    panos_release_notes: Trueにすると、NVD検索結果にPAN-OSリリースノートの
        Known Issues（CVEではない一般不具合 PAN-XXXXXX、修正済みバージョン付き）を
        合流させる収集元セレクトを表示する。
    nxos_release_notes: Trueにすると、NVD・Cisco PSIRTの結果に、Nexus 9000 の
        リリースノートの Open / Resolved Issues（CVEではない一般バグ CSCxxNNNNN）を
        合流させる収集元セレクトを表示する。
    iosxe_release_notes: Trueにすると、NVD・Cisco PSIRTの結果に、Catalyst 9300 の
        リリースノート（IOS XE 17.x系）の Open / Resolved Caveats（CSCの一般バグ）を
        合流させる収集元セレクトを表示する。
    iosxe_rn_models: iosxe_release_notes で読む Catalyst の機種（例: ("9300", "9200", "9500")）。
    extra_note: 指定すると、official_linksの案内ボックスの後に追加のst.info()を
        表示する（このベンダー固有の注意事項がある場合に使う）。
    """
    st.markdown(f"### {icon} {title}")
    st.caption(
        "NVD（CVE/CVSSを集約する米国立脆弱性データベース）をキーワード検索し、"
        "対象OS（バージョン）と見出し（日本語）を新しい順（日付が新しいもの順、"
        "不明なものは末尾）に一覧表示します。"
    )
    if psirt_os_type or psirt_product:
        st.caption(
            "🔗 Cisco PSIRT openVuln API（Cisco公式セキュリティアドバイザリAPI）のキーが"
            "設定されている場合は、Cisco公式アドバイザリもNVD検索結果に自動的に合流表示されます。"
        )
    if fortiguard:
        st.caption(
            "🔗 FortiGuard PSIRT（Fortinet公式アドバイザリ、認証不要）のRSSフィードから、"
            "直近のFortiGate関連アドバイザリも合流表示します（全Fortinet製品横断で直近50件"
            "までのフィードのため、古い/少数のアドバイザリしか無い場合があります）。"
        )
    if panos_release_notes:
        st.caption(
            "🔗 PAN-OSリリースノートの Known Issues（CVEではない一般不具合 PAN-XXXXXX）も"
            "合流表示します。各項目には未修正/修正済みバージョンが付きます。リリース日の"
            "情報が無いため、表では日付「不明」として末尾に並びます（表の絞り込み欄に"
            "「PAN-」や「未修正」と入れると、この項目だけに絞り込めます）。"
        )
    if nxos_release_notes:
        st.caption(
            "🔗 Nexus 9000 のリリースノート（cisco.com）にある Open Issues / Resolved Issues "
            "（CVEではない一般バグ CSCxxNNNNN）も合流表示します。各項目には系統ごとの"
            "未修正/修正済みの版が付き、日付は修正版（未修正なら最初に載った版）のリリース日です。"
            "ライブ検索では各系統の新しい2版だけを読み込みます（全体は毎日の自動収集分に入ります）。"
            "表の絞り込み欄に「CSC」や「未修正」と入れると、この項目だけに絞り込めます。"
        )
    if iosxe_release_notes:
        st.caption(
            f"🔗 Catalyst {' / '.join(iosxe_rn_models)} のリリースノート（cisco.com、IOS XE 17.x系以降）にある Open / Resolved Caveats"
            "（CVEではない一般バグ CSCxxNNNNN）も合流表示します。各項目には系統ごとの未修正/修正済みの版が"
            "付きます。最近の系統は数件ずつしか載っておらず（17.9〜17.14系は表自体が無し）、古い系統の"
            "ページには日付が無いため、その項目は日付「不明」になります。ライブ検索では新しい4系統だけを"
            "読み込みます（全体は毎日の自動収集分に入ります）。"
            + ("複数機種に載っているバグは1行にまとめ、「対象製品」欄に載っている機種を表示します。"
               if len(iosxe_rn_models) > 1 else "")
        )
    if official_links:
        links_md = "\n".join(f"- {label}: {url}" for label, url in official_links)
        st.info(
            "💡 NVDへの登録はベンダー公式発表より遅れることがあります。"
            f"最新情報は下記のベンダー公式ページも合わせてご確認ください。\n\n{links_md}"
        )
    if extra_note:
        st.info(extra_note)

    display_vendor_bug_cache(session_key, title)

    col1, col2 = st.columns(2)
    with col1:
        keyword = st.text_input(
            "NVD検索キーワード（スペース区切りでOR検索。\"Palo Alto\"のようにダブルクォートで"
            "囲むと複合名として1語扱い）",
            value=default_keyword, key=f"{session_key}_keyword"
        )
    with col2:
        target_version = st.text_input(
            "対象バージョン（任意、影響有無を判定したい場合）",
            placeholder=version_placeholder, key=f"{session_key}_target_version"
        )

    if fortiguard:
        source = st.selectbox(
            "収集元", options=["両方", "NVDのみ", "FortiGuard PSIRTのみ"], key=f"{session_key}_source"
        )
    elif panos_release_notes:
        source = st.selectbox(
            "収集元", options=["両方", "NVDのみ", "PAN-OSリリースノートのみ"], key=f"{session_key}_source"
        )
    elif nxos_release_notes:
        source = st.selectbox(
            "収集元", options=list(_NXOS_SOURCE_MAP), key=f"{session_key}_source"
        )
    elif iosxe_release_notes:
        source = st.selectbox(
            "収集元", options=list(_IOSXE_SOURCE_MAP), key=f"{session_key}_source"
        )

    nvd_api_key = get_secret("NVD_API_KEY") or st.text_input(
        "NVD API キー（任意、無くても検索可・レート制限が緩和される）",
        type="password", key=f"{session_key}_nvd_api_key_input"
    )

    render_shodan_exposure_check(session_key, target_version)

    if st.button(f"🔎 {title}", key=f"{session_key}_search_btn"):
        with st.spinner("検索中..."):
            if fortiguard:
                _source_map = {"両方": "both", "NVDのみ": "nvd", "FortiGuard PSIRTのみ": "fortiguard"}
                results = analyzer.search_fortigate_bugs(
                    nvd_keyword=keyword, source=_source_map[source],
                    translate_engine=translation_engine_key,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                    nvd_api_key=nvd_api_key or None,
                    target_version=target_version or None,
                )
            elif panos_release_notes:
                _source_map = {"両方": "both", "NVDのみ": "nvd", "PAN-OSリリースノートのみ": "release_notes"}
                results = analyzer.search_paloalto_bugs(
                    nvd_keyword=keyword, source=_source_map[source],
                    translate_engine=translation_engine_key,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                    nvd_api_key=nvd_api_key or None,
                    target_version=target_version or None,
                )
            elif nxos_release_notes:
                results = analyzer.search_nxos_bugs(
                    nvd_keyword=keyword, source=_NXOS_SOURCE_MAP[source],
                    release_notes_pages_per_train=NXOS_LIVE_RN_PAGES_PER_TRAIN,
                    release_notes_limit=NXOS_LIVE_RN_LIMIT,
                    translate_engine=translation_engine_key,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                    nvd_api_key=nvd_api_key or None,
                    target_version=target_version or None,
                    cisco_psirt_client_id=cisco_psirt_client_id, cisco_psirt_client_secret=cisco_psirt_client_secret,
                )
            elif iosxe_release_notes:
                results = analyzer.search_iosxe_bugs(
                    nvd_keyword=keyword, source=_IOSXE_SOURCE_MAP[source],
                    version_extractor=version_extractor or analyzer._extract_generic_versions,
                    release_notes_max_trains=IOSXE_LIVE_RN_MAX_TRAINS,
                    release_notes_limit=IOSXE_LIVE_RN_LIMIT,
                    release_notes_models=iosxe_rn_models,
                    translate_engine=translation_engine_key,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                    nvd_api_key=nvd_api_key or None,
                    target_version=target_version or None,
                    psirt_os_type=psirt_os_type, psirt_product=psirt_product,
                    cisco_psirt_client_id=cisco_psirt_client_id, cisco_psirt_client_secret=cisco_psirt_client_secret,
                )
            else:
                results = analyzer.search_vendor_bugs_with_psirt(
                    nvd_keyword=keyword,
                    version_extractor=version_extractor or analyzer._extract_generic_versions,
                    translate_engine=translation_engine_key,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key,
                    nvd_api_key=nvd_api_key or None,
                    target_version=target_version or None,
                    psirt_os_type=psirt_os_type, psirt_product=psirt_product,
                    cisco_psirt_client_id=cisco_psirt_client_id, cisco_psirt_client_secret=cisco_psirt_client_secret,
                )
        _save_last_search(session_key, results, f"{title}({keyword[:15]})")

    # ライブ検索結果は session_state に保持し、別ベンダーのボタン操作等で
    # スクリプトが再実行されても表示が消えないようにする（st.button の判定は
    # そのボタンが押された回のスクリプト実行でしか True にならないため）。
    show_live_results(session_key, title, "該当するCVEが見つかりませんでした")

    st.markdown("---")


render_vendor_bug_search(
    "Palo Alto (PAN-OS) バグ検索", "🔥", "paloalto", "\"Palo Alto\" PAN-OS", version_placeholder="例: 11.1.2",
    official_links=[
        ("Palo Alto Networks セキュリティアドバイザリ（PSIRT、CVE別ページ）", "https://security.paloaltonetworks.com/"),
        ("PAN-OS リリースノート（Known and Addressed Issues、バージョン別）", "https://docs.paloaltonetworks.com/ngfw/release-notes"),
    ],
    panos_release_notes=True,
)
render_vendor_bug_search(
    "FortiGate (FortiOS) バグ検索", "🛡️", "fortigate", "FortiOS", version_placeholder="例: 7.4.8",
    official_links=[
        ("Fortinet PSIRT アドバイザリ一覧", "https://www.fortiguard.com/psirt"),
        ("Fortinet 公式ファームウェアダウンロード（要ログイン）", "https://support.fortinet.com/Download/FirmwareImages.aspx"),
        ("Fortinet Upgrade Path Tool（現在バージョンから推奨アップグレード経路を確認）", "https://docs.fortinet.com/upgrade-tool"),
    ],
    fortiguard=True,
)
render_vendor_bug_search(
    "Catalyst 9300 バグ検索", "🔀", "catalyst9300", "\"Catalyst 9300\"", version_placeholder="例: 17.12.4",
    official_links=[
        ("Cisco Security Advisories（製品別に絞り込み可能）", "https://sec.cloudapps.cisco.com/security/center/publicationListing.x"),
        ("Catalyst 9300 シリーズ リリースノート", "https://www.cisco.com/c/en/us/support/switches/catalyst-9300-series-switches/products-release-notes-list.html"),
    ],
    psirt_product="Cisco Catalyst 9300",
    extra_note=(
        "⚠️ Ciscoのセキュリティ勧告は基本的に「Cisco IOS XE Software」という"
        "ソフトウェア側の脆弱性として書かれ、影響を受ける具体的なハードウェア機種"
        "（Catalyst 9200/9300/9400/9500等）はNVDの説明文（フリーテキスト検索の対象）"
        "ではなく別の構造化データ（Affected Products）に列挙されます。そのため"
        "ここでの検索結果は「説明文にCatalyst 9300と明記されている案件」のみに"
        "絞られ、件数が少なく見えることがあります。実質的な脆弱性のカバレッジ"
        "としては、Catalyst 9300が動作するソフトウェアである下の「Cisco IOS XE"
        "バグ検索」も合わせてご確認いただくことをおすすめします。"
    ),
    iosxe_release_notes=True,
)
render_vendor_bug_search(
    "Cisco IOS XE バグ検索", "🖥️", "iosxe", "\"IOS XE\"", version_placeholder="例: 17.12.4",
    official_links=[
        ("Cisco IOS XE Software セキュリティアドバイザリ", "https://sec.cloudapps.cisco.com/security/center/publicationListing.x"),
        ("Cisco IOS XE リリースノート一覧", "https://www.cisco.com/c/en/us/support/ios-nx-os-software/ios-xe/products-release-notes-list.html"),
    ],
    psirt_os_type="iosxe", psirt_product="Cisco IOS XE",
    iosxe_release_notes=True,
    iosxe_rn_models=analyzer.IOSXE_RN_MODELS,
)
render_vendor_bug_search(
    "Cisco NX-OS（Nexus）バグ検索", "🗄️", "nxos", "NX-OS NXOS \"Cisco Nexus\"", version_placeholder="例: 10.4(3)F",
    official_links=[
        ("Cisco NX-OS Software セキュリティアドバイザリ", "https://sec.cloudapps.cisco.com/security/center/publicationListing.x"),
        ("Nexus 9000 シリーズ リリースノート（Open / Resolved Issues、バージョン別）", analyzer.NXOS_RN_INDEX_URL),
    ],
    psirt_os_type="nxos", psirt_product="Cisco NX-OS Software",
    version_extractor=analyzer._extract_nxos_versions,
    nxos_release_notes=True,
)

st.markdown("**一般的な既知の問題を貼り付けて分析**")
st.caption(
    "Palo Alto の「Addressed Issues」や YAMAHA のリリースノート等、自動取得していない"
    "公式ドキュメントの内容をブラウザからコピーしてここに貼り付けると、項目単位に分解して"
    "カテゴリ分け・日本語訳します。NVD検索はセキュリティ脆弱性（CVE）のみが対象のため、"
    "こちらは一般的な不具合情報を扱います。"
)
st.info(
    "💡 **お願い**: 以下のような公式ページはこちらで自動取得できないため、"
    "ご自身のブラウザで開いてページ内のテキストをコピーし、下の欄に貼り付けてください。\n\n"
    "- Palo Alto（PAN-OS Addressed Issues 等。※Known Issues は上の「Palo Alto (PAN-OS) バグ検索」で"
    "自動取得済みです）例:\n"
    "  👉 https://docs.paloaltonetworks.com/ngfw/release-notes/12-2/pan-os-12-2-2-known-and-addressed-issues\n"
    "- YAMAHA（RTX/RTシリーズ リリースノート）例: 該当バージョンの「ファームウェアリビジョン」ページ\n\n"
    "他のバージョン・製品を調べたい場合も、同様に該当ページを開いて本文をコピーしてお知らせください。"
)

pasted_issues_text = st.text_area(
    "公式ページの本文を貼り付け（Palo Alto形式「PAN-332943」が単独行、"
    "YAMAHA形式「[12] 説明文」、または YAMAHA新形式「■バグ修正」等の見出し配下に"
    "項目が並ぶ形式のいずれも自動判定します）",
    height=180,
    key="pasted_issues_text"
)

if st.button("📋 貼り付けたテキストを解析", key="parse_pasted_issues_btn"):
    if not pasted_issues_text.strip():
        st.warning("テキストを貼り付けてください")
    else:
        parsed_issues = analyzer.parse_vendor_known_issues(pasted_issues_text)
        if not parsed_issues:
            st.warning(
                "項目を検出できませんでした。Palo Alto形式（例: PAN-332943 が単独の行）、"
                "YAMAHA形式（行頭が角括弧の連番 [12]）、YAMAHA新形式（「■バグ修正」等の"
                "見出しが行頭にある）のいずれかになっているか確認してください。"
            )
        else:
            st.success(f"✓ {len(parsed_issues)} 件検出しました")

            has_sections = any(issue["section"] for issue in parsed_issues)

            grouped = {}
            if has_sections:
                # YAMAHA形式で "■バグ修正" 等の見出しが検出できた場合は、
                # ベンダー自身の分類（新機能/バグ修正等）を優先してグループ化する
                # （キーワード推測より確実なため）。見出しが無い項目は最後にまとめる
                for issue in parsed_issues:
                    key = issue["section"] or "（見出し無し）"
                    grouped.setdefault(key, []).append(issue)
                category_order = [k for k in grouped.keys() if k != "（見出し無し）"] + ["（見出し無し）"]
            else:
                for issue in parsed_issues:
                    for cat in analyzer.categorize_vendor_issue(issue["description"]):
                        grouped.setdefault(cat, []).append(issue)
                # カテゴリの表示順を固定（一般/その他は最後）
                category_order = list(analyzer.VENDOR_ISSUE_CATEGORY_KEYWORDS.keys()) + ["一般 / その他"]

            # カテゴリ順にフラット化してから、1件ずつ翻訳（進捗バー付き）。
            # 1件ごとの展開表示はせず、まとめて一覧表として表示する
            ordered_issues = []
            for cat in category_order:
                if cat not in grouped:
                    continue
                for issue in grouped[cat]:
                    ordered_issues.append((cat, issue))

            include_ai_interpretation = use_ai_analysis and (groq_api_key or gemini_api_key or open_router_api_key)
            _progress_label = "翻訳・AI解説生成中..." if include_ai_interpretation else "翻訳中..."

            total_issues = len(ordered_issues)
            progress_bar3 = st.progress(0.0, text=f"{_progress_label} (0/{total_issues})")
            vendor_issue_rows = []
            for i, (cat, issue) in enumerate(ordered_issues, 1):
                desc_ja = translate_headline(
                    issue["description"], engine=translation_engine_key,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key
                )
                wa_ja = ""
                if issue["workaround"]:
                    wa_ja = translate_headline(
                        issue["workaround"], engine=translation_engine_key,
                        deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                        groq_api_key=translation_groq_api_key, open_router_api_key=translation_open_router_api_key
                    )
                original_ref = issue["description"]
                if issue["workaround"]:
                    original_ref += f" / Workaround: {issue['workaround']}"

                row = [issue["id"], issue["section"] or cat, desc_ja, wa_ja, original_ref]
                if include_ai_interpretation:
                    ai_note = analyzer.interpret_vendor_issue_ja(
                        issue["description"], issue["workaround"], issue["section"] or cat,
                        groq_key=groq_api_key, gemini_key=gemini_api_key, open_router_key=open_router_api_key,
                    )
                    row.append(ai_note or "")
                vendor_issue_rows.append(row)
                progress_bar3.progress(i / total_issues, text=f"{_progress_label} ({i}/{total_issues})")
            progress_bar3.empty()

            vendor_issue_cols = ["ID", "分類", "概要(日本語)", "回避策(日本語)", "原文(英語・参考)"]
            if include_ai_interpretation:
                vendor_issue_cols = vendor_issue_cols + ["AI解説（内容の解釈）"]
            st.dataframe(
                pd.DataFrame(vendor_issue_rows, columns=vendor_issue_cols),
                width="stretch",
                hide_index=True
            )

            # 統合Excel出力用に、貼り付け解析結果を保持しておく（日本語訳をメイン列、英語原文は参考列として末尾に）
            st.session_state["combined_export_vendor_issues"] = {
                "name": "貼り付け解析結果",
                "headers": vendor_issue_cols,
                "rows": vendor_issue_rows,
            }

            vendor_excel_data = analyzer.create_combined_excel_report(
                extra_sheets=[st.session_state["combined_export_vendor_issues"]]
            )
            st.download_button(
                label="📊 この解析結果をExcelでダウンロード",
                data=vendor_excel_data,
                file_name=f"vendor_issues_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="vendor_issues_excel_download_btn"
            )

st.markdown("---")
st.markdown("**バージョン系統ごとのEOL（サポート終了日）を調べる**")
st.caption(
    "endoflife.date のデータを使い、メジャーバージョン系統ごとのリリース日・EOL日・"
    "最新パッチと関連リンクを一覧表示します。"
)
st.warning(
    "⚠️ **注意**: 一部の製品（特にCisco系）では、endoflife.dateの「EOL」がベンダー公式発表ではなく"
    "「リリース日 + 固定期間」の推定式で計算されていることがあります。"
    "実際に Cisco IOS XE 17.17 で検証したところ、endoflife.dateは EOL を 2026-03-31 としていましたが、"
    "Cisco公式のEOL通知では最終サポート終了日（Last Date of Support）は 2029-01-30 でした。"
    "重要な判断には、下の「Cisco公式EOL通知を貼り付けて解析」または各ベンダーの公式EOL/EOSページで"
    "必ず裏取りしてください。"
)

st.markdown("**OS名とバージョンからEOLを直接表示（貼り付け不要）**")
st.caption(
    "これまでCisco公式のEOL通知を貼り付けて検証済みのバージョンは、貼り付け作業なしで"
    "ここに直接入力するだけでEOL情報を表示できます。未収録のバージョンは下の"
    "「Cisco公式EOL通知を貼り付けて解析」をご利用ください。"
)
_eol_lookup_cols = st.columns([2, 1, 1])
with _eol_lookup_cols[0]:
    eol_lookup_os = st.selectbox(
        "OS",
        options=["Cisco IOS XE", "Cisco NX-OS"],
        key="eol_lookup_os"
    )
with _eol_lookup_cols[1]:
    eol_lookup_version = st.text_input(
        "バージョン",
        placeholder="例: 17.17 / 10.6",
        key="eol_lookup_version"
    )
with _eol_lookup_cols[2]:
    st.write("")
    st.write("")
    eol_lookup_btn = st.button("🔎 EOLを表示", key="eol_lookup_btn")

if eol_lookup_btn:
    if not eol_lookup_version.strip():
        st.warning("バージョンを入力してください")
    else:
        _os_family = "cisco-ios-xe" if eol_lookup_os == "Cisco IOS XE" else "cisco-nx-os"
        _lookup_results = analyzer.lookup_cisco_eol_matches(_os_family, eol_lookup_version.strip())
        if not _lookup_results:
            st.warning(
                f"{eol_lookup_os} {eol_lookup_version.strip()} の検証済みEOLデータはまだ収録されていません。"
                "下の「Cisco公式EOL通知を貼り付けて解析」でCisco公式ページのテキストを貼り付けてください"
                "（一度解析すると、今後このアプリにデータを追加できます）。"
            )
        elif _os_family == "cisco-ios-xe":
            if len(_lookup_results) > 1:
                st.caption(f"「{eol_lookup_version.strip()}」系統として {len(_lookup_results)} バージョン見つかりました。")
            _lookup_rows = []
            for r in _lookup_results:
                if r.get("note"):
                    st.info(f"**{r['version']}**: {r['note']}")
                for m in r["milestones"]:
                    _lookup_rows.append([r["version"], m["milestone"], m["date"]])
            _lookup_table = pd.DataFrame(_lookup_rows, columns=["バージョン", "マイルストーン", "日付"])
            st.dataframe(_lookup_table, width="stretch", hide_index=True)
            _label = eol_lookup_version.strip() if len(_lookup_results) > 1 else _lookup_results[0]["version"]
            st.session_state["combined_export_cisco_eol"] = {
                "name": f"EOL({eol_lookup_os} {_label})",
                "headers": ["バージョン", "マイルストーン", "日付"],
                "rows": _lookup_rows,
            }
        else:
            _lookup_rows = [
                [r["version"], r["eoswm"], r["eovss_ldos"]]
                for r in _lookup_results
            ]
            _lookup_table = pd.DataFrame(_lookup_rows, columns=["NX-OSメジャーリリース", "EoSWM", "EoVSS/LDoS"])
            st.dataframe(_lookup_table, width="stretch", hide_index=True)
            _label = eol_lookup_version.strip() if len(_lookup_results) > 1 else _lookup_results[0]["version"]
            st.session_state["combined_export_cisco_eol"] = {
                "name": f"EOL({eol_lookup_os} {_label})",
                "headers": ["NX-OSメジャーリリース", "EoSWM", "EoVSS/LDoS"],
                "rows": _lookup_rows,
            }

        if _lookup_results:
            _lookup_excel_data = analyzer.create_combined_excel_report(
                extra_sheets=[st.session_state["combined_export_cisco_eol"]]
            )
            st.download_button(
                label="📊 このEOL情報をExcelでダウンロード",
                data=_lookup_excel_data,
                file_name=f"eol_lookup_{_os_family}_{eol_lookup_version.strip()}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="eol_lookup_excel_download_btn"
            )

st.markdown("---")

eol_product = st.text_input(
    "プロダクトスラッグ",
    value="pan-os",
    placeholder="例: pan-os, cisco-ios-xe",
    help="endoflife.date 上のプロダクト識別子。Cisco IOS XE は \"cisco-ios-xe\"（\"iosxe\" ではない）。"
         "Cisco NX-OS はendoflife.dateに対応が無いため、下の「Cisco公式EOL通知を貼り付けて解析」を"
         "ご利用ください。一覧: https://endoflife.date/",
    key="eol_product"
)
st.caption(
    "💡 **Cisco NX-OSをお探しの方へ**: NX-OSはendoflife.dateに対応が無いため、ここでは取得できません。"
    "下にある「Cisco公式EOL通知を貼り付けて解析」で、Cisco公式の\"NX-OS EoL Milestones\"表を"
    "貼り付けてください（EoSWM Date / EoVSS・LDoS を自動抽出します）。"
)

if st.button("📅 EOL情報を取得", key="eol_info_btn"):
    if not eol_product.strip():
        st.warning("プロダクトスラッグを入力してください")
    else:
        with st.spinner("EOL情報を取得中..."):
            eol_results = analyzer.get_eol_info(eol_product.strip())

        if isinstance(eol_results, dict) and "error" in eol_results:
            if "nx" in eol_product.strip().lower() or "nexus" in eol_product.strip().lower():
                st.error(
                    "Cisco NX-OS / Nexus はendoflife.dateに対応が無いため取得できません。"
                    "下の「Cisco公式EOL通知を貼り付けて解析」でCisco公式の"
                    "\"NX-OS EoL Milestones\"表を貼り付けてください。"
                )
            else:
                st.error(f"EOL情報の取得に失敗しました: {eol_results['error']}")
        elif not eol_results:
            st.warning("該当するEOL情報が見つかりませんでした")
        else:
            # 対応期限（EOL）が近い順に並べ替える。EOL未定（現役）は最後に回す
            eol_results = sorted(eol_results, key=lambda r: r["eol"] or "9999-99-99")

            eol_table = pd.DataFrame([
                {
                    "対応期限(EOL)": r["eol"] or "未定（現役）",
                    "状態": "🔴 EOL済み" if r["is_eol"] else "🟢 サポート中",
                    "系統": r["release_cycle"],
                    "リリース日": r["release_date"],
                    "最新パッチ": r["latest"],
                    "リンク": r["link"],
                }
                for r in eol_results
            ])
            st.dataframe(eol_table, width="stretch", hide_index=True)

            # 統合Excel出力用に、EOL情報を保持しておく（対応期限を先頭列にして優先度を分かりやすく）
            eol_rows = [
                [
                    r["eol"] or "未定（現役）",
                    "EOL済み" if r["is_eol"] else "サポート中",
                    r["release_cycle"], r["release_date"], r["latest"], r["link"],
                ]
                for r in eol_results
            ]
            st.session_state["combined_export_eol"] = {
                "name": f"EOL情報({eol_product.strip()[:15]})",
                "headers": ["対応期限(EOL)", "状態", "系統", "リリース日", "最新パッチ", "リンク"],
                "rows": eol_rows,
            }

            eol_excel_data = analyzer.create_combined_excel_report(
                extra_sheets=[st.session_state["combined_export_eol"]]
            )
            st.download_button(
                label="📊 このEOL情報をExcelでダウンロード",
                data=eol_excel_data,
                file_name=f"eol_report_{eol_product.strip()[:15]}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="eol_excel_download_btn"
            )

st.markdown("---")
st.markdown("**Cisco公式EOL通知を貼り付けて解析**")
st.caption(
    "Cisco公式のEOL/EOS通知ページは自動取得できないため、ご自身のブラウザで開いて"
    "ページ内のテキストをコピーし、下の欄に貼り付けてください。IOS XE形式"
    "（\"End-of-life milestones\" の表、「サポート終了日（最終・実質的なEOL）」＝Last Date of Support "
    "が全サポート終了日）と、NX-OS形式（\"NX-OS Major Release\" の一覧表、EoVSS/LDoS列が"
    "最終サポート終了日）のどちらも自動判定して解析します。"
)
st.caption(
    "💡 **Firepower / FTD / FMC / FXOS / ASA をお探しの方へ**: これらもendoflife.dateには"
    "対応が無いため自動取得できませんが、Cisco公式のEOL/EOS通知ページ（例: "
    "https://www.cisco.com/c/en/us/products/security/firepower-ngfw/eos-eol-notice-listing.html ）は"
    "IOS XEと同じ\"End-of-life milestones\"表の形式のため、上と同じ手順で貼り付ければ"
    "自動解析できます。"
)
cisco_eol_product_name = st.text_input(
    "製品名（任意、ラベル用）",
    placeholder="例: Cisco IOS XE 17.17",
    key="cisco_eol_product_name"
)
cisco_eol_text = st.text_area(
    "EOL通知ページのテキストを貼り付け",
    height=180,
    key="cisco_eol_text"
)

if st.button("📋 貼り付けたEOL通知を解析", key="parse_cisco_eol_btn"):
    if not cisco_eol_text.strip():
        st.warning("テキストを貼り付けてください")
    else:
        # IOS XE形式（1バージョン=1ページのマイルストーン表）を先に試し、
        # 該当しなければ NX-OS形式（全メジャーリリースをまとめた一覧表）を試す
        cisco_eol_rows_parsed = analyzer.parse_cisco_eol_milestones(cisco_eol_text)
        nxos_rows_parsed = None if cisco_eol_rows_parsed else analyzer.parse_cisco_nxos_eol_table(cisco_eol_text)

        if not cisco_eol_rows_parsed and not nxos_rows_parsed:
            st.warning(
                "マイルストーンを検出できませんでした。"
                "\"End-of-Life Announcement Date\" や \"Last Date of Support\" 等の項目名を含む"
                "IOS XE形式、または \"NX-OS Major Release\" の一覧表（NX-OS形式）を貼り付けてください。"
            )
        elif cisco_eol_rows_parsed:
            st.success(f"✓ {len(cisco_eol_rows_parsed)} 件のマイルストーンを検出しました")
            st.dataframe(
                pd.DataFrame(cisco_eol_rows_parsed, columns=["milestone", "date"])
                .rename(columns={"milestone": "マイルストーン", "date": "日付"}),
                width="stretch",
                hide_index=True
            )

            cisco_eol_export_rows = [[r["milestone"], r["date"]] for r in cisco_eol_rows_parsed]
            label = cisco_eol_product_name.strip() or "Cisco EOL通知"
            st.session_state["combined_export_cisco_eol"] = {
                "name": f"{label[:20]}(EOL通知)",
                "headers": ["マイルストーン", "日付"],
                "rows": cisco_eol_export_rows,
            }

            cisco_eol_excel_data = analyzer.create_combined_excel_report(
                extra_sheets=[st.session_state["combined_export_cisco_eol"]]
            )
            st.download_button(
                label="📊 このEOL通知をExcelでダウンロード",
                data=cisco_eol_excel_data,
                file_name=f"cisco_eol_notice_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="cisco_eol_excel_download_btn"
            )
        else:
            st.success(f"✓ NX-OS形式で {len(nxos_rows_parsed)} 件のリリース系統を検出しました")
            st.dataframe(
                pd.DataFrame(nxos_rows_parsed, columns=["release", "eoswm", "eovss_ldos"])
                .rename(columns={
                    "release": "NX-OSメジャーリリース",
                    "eoswm": "EoSWM（ソフトウェアメンテナンス終了日）",
                    "eovss_ldos": "EoVSS/LDoS（脆弱性サポート/最終サポート終了日）",
                }),
                width="stretch",
                hide_index=True
            )

            nxos_export_rows = [[r["release"], r["eoswm"], r["eovss_ldos"]] for r in nxos_rows_parsed]
            label = cisco_eol_product_name.strip() or "NX-OS EoL"
            st.session_state["combined_export_cisco_eol"] = {
                "name": f"{label[:20]}(EOL通知)",
                "headers": ["NX-OSメジャーリリース", "EoSWM", "EoVSS/LDoS"],
                "rows": nxos_export_rows,
            }

            nxos_eol_excel_data = analyzer.create_combined_excel_report(
                extra_sheets=[st.session_state["combined_export_cisco_eol"]]
            )
            st.download_button(
                label="📊 このEOL通知をExcelでダウンロード",
                data=nxos_eol_excel_data,
                file_name=f"cisco_eol_notice_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="nxos_eol_excel_download_btn"
            )

            st.info(
                "💡 **お願い**: 上表の「リンク」先ページ（バグ一覧・Known and Addressed Issues等）は"
                "自動取得できません。お手数ですが、リンクをブラウザで開いて該当箇所をコピーし、"
                "上の「一般的な既知の問題を貼り付けて分析」欄に貼り付けてください。"
            )

st.markdown("---")
st.markdown("### 🗂️ 全ベンダーまとめてExcel出力")

_combined_sources = []
if "combined_export_cisco" in st.session_state:
    _combined_sources.append(f"Cisco（{len(st.session_state['combined_export_cisco']['results'])} 件）")
if "combined_export_cve" in st.session_state:
    _combined_sources.append(f"{st.session_state['combined_export_cve']['name']}（{len(st.session_state['combined_export_cve']['rows'])} 件）")
if "combined_export_vendor_issues" in st.session_state:
    _combined_sources.append(f"貼り付け解析結果（{len(st.session_state['combined_export_vendor_issues']['rows'])} 件）")
if "combined_export_eol" in st.session_state:
    _combined_sources.append(f"{st.session_state['combined_export_eol']['name']}（{len(st.session_state['combined_export_eol']['rows'])} 件）")
if "combined_export_cisco_eol" in st.session_state:
    _combined_sources.append(f"{st.session_state['combined_export_cisco_eol']['name']}（{len(st.session_state['combined_export_cisco_eol']['rows'])} 件）")
if "combined_export_f5" in st.session_state:
    _combined_sources.append(f"{st.session_state['combined_export_f5']['name']}（{len(st.session_state['combined_export_f5']['rows'])} 件）")
if "combined_export_paloalto" in st.session_state:
    _combined_sources.append(f"{st.session_state['combined_export_paloalto']['name']}（{len(st.session_state['combined_export_paloalto']['rows'])} 件）")
if "combined_export_fortigate" in st.session_state:
    _combined_sources.append(f"{st.session_state['combined_export_fortigate']['name']}（{len(st.session_state['combined_export_fortigate']['rows'])} 件）")

if not _combined_sources:
    st.caption("Cisco検索・CVE検索・貼り付け解析・EOL取得のいずれかを実行すると、ここでまとめてExcel出力できるようになります。")
else:
    st.caption("この画面で今までに実行した検索結果を、1つのExcelファイルにシート分けして出力します: " + " / ".join(_combined_sources))

    if st.button("📦 統合Excelを生成", key="combined_excel_btn"):
        combined_extra_sheets = []
        if "combined_export_cve" in st.session_state:
            combined_extra_sheets.append(st.session_state["combined_export_cve"])
        if "combined_export_vendor_issues" in st.session_state:
            combined_extra_sheets.append(st.session_state["combined_export_vendor_issues"])
        if "combined_export_eol" in st.session_state:
            combined_extra_sheets.append(st.session_state["combined_export_eol"])
        if "combined_export_cisco_eol" in st.session_state:
            combined_extra_sheets.append(st.session_state["combined_export_cisco_eol"])
        if "combined_export_f5" in st.session_state:
            combined_extra_sheets.append(st.session_state["combined_export_f5"])
        if "combined_export_paloalto" in st.session_state:
            combined_extra_sheets.append(st.session_state["combined_export_paloalto"])
        if "combined_export_fortigate" in st.session_state:
            combined_extra_sheets.append(st.session_state["combined_export_fortigate"])

        combined_excel_data = analyzer.create_combined_excel_report(
            cisco=st.session_state.get("combined_export_cisco"),
            extra_sheets=combined_extra_sheets or None,
        )

        st.download_button(
            label="📦 統合Excelをダウンロード",
            data=combined_excel_data,
            file_name=f"combined_vendor_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="combined_excel_download_btn",
        )
