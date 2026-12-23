"""
Cisco Bug Search Analyzer - コアロジック

Streamlit (app.py) と CLI (cli.py) の両方から利用する共通処理。
Streamlit に依存しないため、エージェントやスクリプトから直接 import して使える。
"""
import io
import os
import re
import json
import threading
import time
import shlex
import zipfile
import concurrent.futures
import xml.etree.ElementTree as ET
from html import unescape
from datetime import datetime, timedelta, date as _date
from functools import wraps
from urllib.parse import quote
import urllib.request

import pandas as pd
import requests
import yaml
from dateutil import parser as _date_parser
from deep_translator import GoogleTranslator
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

try:
    import deepl
    DEEPL_AVAILABLE = True
except Exception:
    DEEPL_AVAILABLE = False

try:
    from google import genai
    GEMINI_AVAILABLE = True
except Exception:
    GEMINI_AVAILABLE = False

# 旧SDK（google-generativeai）はサポート終了、旧モデル名 gemini-pro も提供終了したため、
# 後継SDK（google-genai）と現行モデルを使う
GEMINI_MODEL = "gemini-3.5-flash"
# OpenRouterの旧モデル mistralai/mistral-7b-instruct は提供終了（一覧から削除）したため現行モデルを使う
OPEN_ROUTER_MODEL = "mistralai/mistral-small-3.2-24b-instruct"


def _gemini_generate(prompt, api_key):
    client = genai.Client(api_key=api_key)
    return client.models.generate_content(model=GEMINI_MODEL, contents=prompt).text

try:
    from groq import Groq
    GROQ_AVAILABLE = True
except Exception:
    GROQ_AVAILABLE = False


# ==================== データ読み込み ====================

def load_csv(file_path):
    """CSV ファイルを読み込み、カラム名の前後空白を除去"""
    df = pd.read_csv(file_path)
    df.columns = df.columns.str.strip()
    return df


# Cisco Bug Search のエクスポートに必要な標準列名。この名前で他の処理が参照するため、
# アップロードされたファイルの列名がこれと違う場合は normalize_bug_columns() で正規化する
REQUIRED_BUG_COLUMNS = [
    "BUG Id", "BUG headline", "URL", "Bug Status", "Bug Severity",
    "Known Fixed Releases", "Last Modified", "Product - Series",
    "Known Affected Release(s)", "Release Note Enclosure",
]

# 製品ライン（Catalyst/Nexus等）によってエクスポートの列名が微妙に異なることがある
# （例: Nexus では "Bug Status"/"Bug Severity" ではなく単に "Status"/"Severity"）ため、
# よくある別名から標準列名への変換テーブル
_COLUMN_ALIASES = {
    "bug id": "BUG Id",
    "bug headline": "BUG headline",
    "headline": "BUG headline",
    "url": "URL",
    "bug status": "Bug Status",
    "status": "Bug Status",
    "bug severity": "Bug Severity",
    "severity": "Bug Severity",
    "known fixed releases": "Known Fixed Releases",
    "known fixed": "Known Fixed Releases",
    "known affected release(s)": "Known Affected Release(s)",
    "known affected releases": "Known Affected Release(s)",
    "known affected": "Known Affected Release(s)",
    "last modified": "Last Modified",
    "product - series": "Product - Series",
    "product": "Product - Series",
    "release note enclosure": "Release Note Enclosure",
}


def normalize_bug_columns(df):
    """
    アップロードされたバグ一覧の列名を Cisco Bug Search の標準形式に正規化する。

    製品ライン（Nexus等）によっては "Bug Status"/"Bug Severity" ではなく
    "Status"/"Severity" のように短縮された列名でエクスポートされることがあるため、
    既知の別名（_COLUMN_ALIASES）を介して標準列名へリネームする。
    標準列がリネーム後も見つからない場合は、空文字列の列として補い、
    以降の処理（列への直接アクセス）で KeyError にならないようにする。
    """
    df = df.copy()
    lower_cols = {str(c).strip().lower(): c for c in df.columns}
    rename_map = {}
    for alias, canonical in _COLUMN_ALIASES.items():
        if canonical in df.columns:
            continue
        if alias in lower_cols:
            rename_map[lower_cols[alias]] = canonical
    df = df.rename(columns=rename_map)

    for col in REQUIRED_BUG_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    return df


# ==================== リリースノート処理 ====================

def clean_html_tags(text):
    """HTML タグを削除して日本語対応テキストに変換（NaN/非文字列も安全に空文字として扱う）"""
    if not isinstance(text, str) or not text:
        return ""
    text = re.sub(r'<[^>]+>', '', text)
    text = unescape(text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


_RELEASE_NOTE_SECTION_MAPPING = {
    'Symptom': '症状',
    'Symptôme': '症状',
    'Conditions': '条件',
    "Conditions d'activation": '条件',
    'Workaround': '回避策',
    'Contournement': '回避策',
    'Further Problem Description': '詳細説明',
    'Description additionnelle du problème': '詳細説明',
}

# 長いキーワードから先にマッチさせる（"Conditions d'activation" が "Conditions" に
# 食われて誤分割されるのを防ぐため）
_RELEASE_NOTE_KEYWORDS_SORTED = sorted(_RELEASE_NOTE_SECTION_MAPPING.keys(), key=len, reverse=True)
_RELEASE_NOTE_SPLIT_RE = re.compile(
    r'(' + '|'.join(re.escape(k) for k in _RELEASE_NOTE_KEYWORDS_SORTED) + r')[:\s]*',
    re.IGNORECASE,
)


def parse_release_note(note_text):
    """
    リリースノートをセクション別（症状/条件/回避策/詳細説明）に解析する。

    clean_html_tags() が改行を含む空白を全てスペースに正規化するため、
    各セクションの本文は「次のセクション見出しが現れる直前まで」を境界として
    切り出す（固定文字数での打ち切りは、次の見出し文字列がそのまま本文に
    混入してしまうため使わない）。
    """
    text = clean_html_tags(note_text)
    if not text:
        return {}

    sections = {}

    matches = list(_RELEASE_NOTE_SPLIT_RE.finditer(text))

    for i, m in enumerate(matches):
        jp_key = next(
            (v for k, v in _RELEASE_NOTE_SECTION_MAPPING.items() if k.lower() == m.group(1).lower()),
            None,
        )
        if jp_key is None:
            continue

        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        content = text[start:end].strip()

        if content and jp_key not in sections:
            sections[jp_key] = content

    return sections


def get_cisco_release_notes_url(product, version):
    """Cisco 公式リリースノート URL を生成"""
    product_lower = product.lower()
    if 'catalyst 9200' in product_lower or '9200' in product_lower:
        version_short = version.replace('.', '-')
        return f"https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst9200/software/release/{version_short}/release_notes/ol-{version_short}-9200.html"
    elif 'catalyst 9300' in product_lower or '9300' in product_lower:
        version_short = version.replace('.', '-')
        return f"https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst9300/software/release/{version_short}/release_notes/ol-{version_short}-9300.html"
    elif 'catalyst 9400' in product_lower or '9400' in product_lower:
        version_short = version.replace('.', '-')
        return f"https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst9400/software/release/{version_short}/release_notes/ol-{version_short}-9400.html"
    else:
        return None


# ==================== 翻訳 ====================

def _cache_success_only(fn):
    """
    lru_cache と違い、翻訳の失敗（None）はキャッシュしない。

    無料の翻訳エンドポイントは一時的なレート制限等で稀に失敗するが、
    lru_cache でそのまま失敗結果をキャッシュすると、同じ見出しが二度と
    再翻訳されず永久に英語のまま表示され続けてしまう
    （実際にこの不具合が発生し、複数バグのヘッドラインが一括で
    未翻訳になる原因になっていた）。成功した結果のみキャッシュすることで、
    次回呼び出し時に再試行のチャンスを残す。
    """
    cache = {}

    @wraps(fn)
    def wrapper(*args):
        if args in cache:
            return cache[args]
        result = fn(*args)
        if result:
            cache[args] = result
        return result

    return wrapper


# 翻訳エンジンの一時停止（サーキットブレーカー）。Groqの1日上限切れや、Google翻訳が
# クラウドのIPからブロックされている時は、1件ごとに全エンジンを再試行込みで
# 順に試すため、失敗が確定している呼び出しだけで1件数秒かかり、ライブ検索が
# 数分「検索中…」のまま止まって見えていた。連続して失敗したエンジンは
# しばらく呼ばずに飛ばす（成功すればカウントは元に戻る）。
_ENGINE_FAIL_LIMIT = 3
_ENGINE_COOLDOWN_SEC = 600
_engine_failures = {}
_engine_disabled_until = {}
_engine_lock = threading.Lock()


def _engine_available(name):
    return time.time() >= _engine_disabled_until.get(name, 0)


def _engine_result(name, result):
    """エンジン呼び出しの結果を記録し、そのまま返す"""
    with _engine_lock:
        if result:
            _engine_failures[name] = 0
        else:
            _engine_failures[name] = _engine_failures.get(name, 0) + 1
            if _engine_failures[name] >= _ENGINE_FAIL_LIMIT:
                _engine_disabled_until[name] = time.time() + _ENGINE_COOLDOWN_SEC
                _engine_failures[name] = 0
    return result


def _try_engine(name, func, *args):
    if not _engine_available(name):
        return None
    return _engine_result(name, func(*args))


@_cache_success_only
def translate_headline_deepl(text, api_key):
    """DeepL API を使用して日本語に翻訳"""
    if not text or len(text) < 3:
        return text
    try:
        translator = deepl.DeepLClient(api_key)
        result = translator.translate_text(text, source_lang="EN", target_lang="JA")
        return result.text
    except Exception:
        return None


@_cache_success_only
def translate_headline_google(text):
    """
    Google Translate を使用して日本語に翻訳する。

    無料エンドポイントは一時的なレート制限等で稀に失敗することがあるため、
    短い間隔を空けて最大3回まで再試行する。
    """
    if not text or len(text) < 3:
        return text
    for attempt in range(3):
        try:
            translator = GoogleTranslator(source='en', target='ja')
            return translator.translate(text)
        except Exception:
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    return None


def translate_headline_nvidia(text, api_key):
    """NVIDIA Riva Translation を使用して日本語に翻訳"""
    if not text or len(text) < 3:
        return None
    if not api_key:
        return None

    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": "nvidia/riva-translate-4b-instruct-v2",
            "messages": [
                {
                    "role": "user",
                    "content": f"Translate the following text from English to Japanese. Only return the translated text without any explanation.\n\nText: {text}"
                }
            ],
            "temperature": 0.5,
            "top_p": 0.9,
            "max_tokens": 512
        }

        response = requests.post(
            "https://integrate.api.nvidia.com/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=10
        )

        if response.status_code == 200:
            result = response.json()
            if "choices" in result and len(result["choices"]) > 0:
                return result["choices"][0]["message"]["content"].strip()
        return None

    except Exception:
        return None


def translate_headline_groq(text, api_key):
    """Groq（高速LLM推論API）を使用して日本語に翻訳する"""
    if not text or len(text) < 3:
        return None
    prompt = (
        "Translate the following text from English to Japanese. "
        "Only return the translated text without any explanation.\n\n"
        f"Text: {text}"
    )
    return _call_groq_prompt(prompt, api_key, max_tokens=1024)


def translate_headline_openrouter(text, api_key):
    """OpenRouter経由のLLMを使用して日本語に翻訳する"""
    if not text or len(text) < 3:
        return None
    prompt = (
        "Translate the following text from English to Japanese. "
        "Only return the translated text without any explanation.\n\n"
        f"Text: {text}"
    )
    return _call_open_router_prompt(prompt, api_key, max_tokens=1024)



# 前回のキャッシュ収集で既に翻訳済みの「原文 -> 訳文」対応表。
# Groq等の無料枠APIは1日あたりのトークン上限（例: Groqの無料枠は
# 200,000トークン/日）が、毎日ほぼ同じ数百件を再翻訳するだけで
# 使い切ってしまうほど小さいことが分かったため、内容が変わっていない
# 行は前回の訳文をそのまま再利用し、新規・変更分だけAPIを呼ぶようにする
# （scripts/collect_vendor_bug_cache.py が set_known_translations() で設定する）。
_KNOWN_TRANSLATIONS = {}


def set_known_translations(mapping):
    """前回収集済みキャッシュ由来の「原文 -> 訳文」対応表を設定する"""
    global _KNOWN_TRANSLATIONS
    _KNOWN_TRANSLATIONS = mapping or {}


def translate_headline(text, engine='google', deepl_api_key=None, nvidia_api_key=None,
                        groq_api_key=None, open_router_api_key=None):
    """
    翻訳エンジンを指定してヘッドラインを翻訳する。
    フォールバック順: 既知の訳文（前回キャッシュに同じ原文があれば再利用、
    APIを呼ばない）→ 指定エンジン → Google →（Googleが失敗した場合）DeepL →
    Groq → OpenRouter → 原文のまま（指定エンジンとして既に試したものは
    フォールバックで二重に試さない）。

    Google翻訳の無料エンドポイントはクラウド環境（共有IP、特にGitHub Actions
    ランナー）からのアクセスでボット対策によりブロックされることが多いため、
    他のAPIキーが設定されていれば最後の砦として順に試す。
    """
    if not text or len(text) < 3:
        return text

    known = _KNOWN_TRANSLATIONS.get(text)
    if known:
        return known

    deepl_ok = bool(deepl_api_key and DEEPL_AVAILABLE)
    engines = {
        'nvidia': (translate_headline_nvidia, nvidia_api_key) if nvidia_api_key else None,
        'deepl': (translate_headline_deepl, deepl_api_key) if deepl_ok else None,
        'groq': (translate_headline_groq, groq_api_key) if groq_api_key else None,
        'openrouter': (translate_headline_openrouter, open_router_api_key) if open_router_api_key else None,
    }
    order = []
    if engines.get(engine):
        order.append(engine)
    order.append('google')
    order += [e for e in ('deepl', 'groq', 'openrouter') if e != engine and engines.get(e)]

    for name in order:
        if name == 'google':
            result = _try_engine('google', translate_headline_google, text)
        else:
            func, key = engines[name]
            result = _try_engine(name, func, text, key)
        if result:
            # 同じ見出しが同じ実行内で複数の機種に出る（例: IOS XEリリースノートのバグは
            # Catalyst 9300 と IOS XE の両方に入る）ため、訳せた文は覚えておき二重に訳さない
            _KNOWN_TRANSLATIONS[text] = result
            return result

    return text


# ==================== 分析データの永続化 ====================

def save_analysis_to_json(analysis_data):
    """分析結果を JSON 文字列に変換"""
    output = {
        "timestamp": datetime.now().isoformat(),
        "analysis_count": len(analysis_data),
        "bugs": []
    }

    for bug_id, data in analysis_data.items():
        output["bugs"].append({
            "bug_id": bug_id,
            "possibility": data.get("possibility", "-"),
            "tags": data.get("tags", []),
            "comment": data.get("comment", "")
        })

    return json.dumps(output, ensure_ascii=False, indent=2)


def load_analysis_from_json(json_str):
    """JSON 文字列から分析結果を読み込み。失敗時は空 dict を返す"""
    try:
        data = json.loads(json_str)
        analysis = {}
        for bug in data.get("bugs", []):
            analysis[bug["bug_id"]] = {
                "possibility": bug.get("possibility", "Medium"),
                "tags": bug.get("tags", []),
                "comment": bug.get("comment", "")
            }
        return analysis
    except Exception:
        return {}


# ==================== AI による発生可能性判定 ====================

def _build_assessment_prompt(headline, release_note, user_comment):
    return f"""以下のバグ情報から、発生の可能性を High/Medium/Low で判定してください。

【バグタイトル（日本語）】
{headline}

【リリースノート】
{release_note[:500] if release_note else ""}

【ユーザーコメント】
{user_comment if user_comment else "（コメントなし）"}

【判定フォーマット】
可能性: [High/Medium/Low]
理由: [簡潔な理由]

日本語で回答してください。"""


def assess_bug_with_groq(headline, release_note, user_comment, api_key):
    """Groq API を使用して発生可能性を判定"""
    if not api_key or not GROQ_AVAILABLE:
        return None

    try:
        client = Groq(api_key=api_key)
        prompt = _build_assessment_prompt(headline, release_note, user_comment)

        message = client.chat.completions.create(
            model="openai/gpt-oss-120b",
            max_tokens=200,
            messages=[
                {"role": "user", "content": prompt}
            ]
        )
        return message.choices[0].message.content
    except Exception:
        return None


def assess_bug_with_gemini(headline, release_note, user_comment, api_key):
    """Gemini API を使用して発生可能性を判定"""
    if not api_key or not GEMINI_AVAILABLE:
        return None

    try:
        return _gemini_generate(_build_assessment_prompt(headline, release_note, user_comment), api_key)
    except Exception:
        return None


def assess_bug_with_open_router(headline, release_note, user_comment, api_key):
    """Open Router API を使用して発生可能性を判定"""
    if not api_key:
        return None

    try:
        prompt = _build_assessment_prompt(headline, release_note, user_comment)

        response = requests.post(
            url="https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "HTTP-Referer": "https://streamlit.io",
                "X-Title": "Cisco Bug Search Analyzer"
            },
            json={
                "model": OPEN_ROUTER_MODEL,
                "messages": [
                    {"role": "user", "content": prompt}
                ],
                "max_tokens": 200
            },
            timeout=10
        )

        if response.status_code == 200:
            result = response.json()
            if "choices" in result and len(result["choices"]) > 0:
                return result["choices"][0]["message"]["content"]
        return None
    except Exception:
        return None


def assess_bug_possibility(headline_ja, release_note, user_comment, groq_key=None, gemini_key=None, open_router_key=None):
    """
    複数の AI を試してバグの発生可能性を判定

    フォールバック順: Groq → Gemini → Open Router
    """
    assessments = [
        ("Groq", assess_bug_with_groq(headline_ja, release_note, user_comment, groq_key)),
        ("Gemini", assess_bug_with_gemini(headline_ja, release_note, user_comment, gemini_key)),
        ("Open Router", assess_bug_with_open_router(headline_ja, release_note, user_comment, open_router_key))
    ]

    for engine_name, result in assessments:
        if result:
            return {"engine": engine_name, "result": result}

    return None


# ==================== AI による技術文の要約 ====================
# リリースノートの症状/回避策/詳細説明には、16進アドレスやスタックトレース、
# プロセスダンプ等の生ログがそのまま含まれることが多く、翻訳しただけでは
# レポートとして冗長になりがち。AI（Groq → Gemini → Open Router の順で試行、
# いずれも「AI 分析エンジン」に設定済みのキーを流用）で日本語の要点のみに要約する。
# キー未設定の場合は None を返し、呼び出し側は通常の翻訳結果にフォールバックする。

_SUMMARY_MAX_INPUT_CHARS = 2000


def _build_summary_prompt(text):
    return (
        "以下はCisco機器のバグに関する技術的な説明文（英語）です。"
        "16進数のメモリアドレス・スタックトレース・プロセスダンプ等の細かいログ情報は"
        "無視し、実際に何が起きるかという要点だけを日本語で1〜2文（80文字程度）に"
        "要約してください。要約文以外は出力しないでください。\n\n"
        f"{text[:_SUMMARY_MAX_INPUT_CHARS]}"
    )


_AI_CALL_RETRIES = 3


def _call_groq_prompt(prompt, api_key, max_tokens=150):
    """
    Groq に任意のプロンプトを投げ、テキスト応答を返す共通ヘルパー。

    レート制限やタイムアウト等の一時的な失敗で内容が欠落したままにならないよう、
    短い間隔を空けて最大3回まで再試行する（Google翻訳のリトライと同じ方針）。
    """
    if not api_key or not GROQ_AVAILABLE:
        return None
    for attempt in range(_AI_CALL_RETRIES):
        try:
            # SDK内蔵の再試行（429時はretry-afterに従って待つ）は使わず、ここでの再試行に一本化する
            client = Groq(api_key=api_key, max_retries=0)
            message = client.chat.completions.create(
                model="openai/gpt-oss-120b",
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}]
            )
            return message.choices[0].message.content.strip()
        except Exception:
            if attempt < _AI_CALL_RETRIES - 1:
                time.sleep(0.5 * (attempt + 1))
    return None


def _call_gemini_prompt(prompt, api_key):
    """Gemini に任意のプロンプトを投げ、テキスト応答を返す共通ヘルパー（最大3回まで再試行）"""
    if not api_key or not GEMINI_AVAILABLE:
        return None
    for attempt in range(_AI_CALL_RETRIES):
        try:
            return _gemini_generate(prompt, api_key).strip()
        except Exception:
            if attempt < _AI_CALL_RETRIES - 1:
                time.sleep(0.5 * (attempt + 1))
    return None


def _call_open_router_prompt(prompt, api_key, max_tokens=150):
    """Open Router に任意のプロンプトを投げ、テキスト応答を返す共通ヘルパー（最大3回まで再試行）"""
    if not api_key:
        return None
    for attempt in range(_AI_CALL_RETRIES):
        try:
            response = requests.post(
                url="https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "HTTP-Referer": "https://streamlit.io",
                    "X-Title": "Cisco Bug Search Analyzer"
                },
                json={
                    "model": OPEN_ROUTER_MODEL,
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": max_tokens
                },
                timeout=15
            )
            if response.status_code == 200:
                result = response.json()
                if "choices" in result and len(result["choices"]) > 0:
                    return result["choices"][0]["message"]["content"].strip()
                return None
            if response.status_code in (401, 403):
                return None  # 認証エラーは再試行しても無駄
        except Exception:
            pass
        if attempt < _AI_CALL_RETRIES - 1:
            time.sleep(0.5 * (attempt + 1))
    return None


def summarize_with_groq(text, api_key):
    return _call_groq_prompt(_build_summary_prompt(text), api_key)


def summarize_with_gemini(text, api_key):
    return _call_gemini_prompt(_build_summary_prompt(text), api_key)


def summarize_with_open_router(text, api_key):
    return _call_open_router_prompt(_build_summary_prompt(text), api_key)


def summarize_technical_text_ja(text, groq_key=None, gemini_key=None, open_router_key=None):
    """
    技術的な説明文（英語）を、AI で日本語の要点のみに要約する。

    フォールバック順: Groq → Gemini → Open Router。いずれのキーも無い、または
    いずれも失敗した場合は None を返す（呼び出し側で通常の翻訳結果にフォールバック
    すること）。短い文（100文字未満）は要約の必要が薄いため None を返す。
    """
    if not text or len(text) < 100:
        return None

    for summarizer, key in (
        (summarize_with_groq, groq_key),
        (summarize_with_gemini, gemini_key),
        (summarize_with_open_router, open_router_key),
    ):
        result = summarizer(text, key)
        if result:
            return result

    return None


# ==================== AI によるバグ内容の解釈 ====================
# 見出し・ステータス・重要度・影響/修正バージョン・自動分類結果から、
# 「何が起きる不具合で、どのような環境・条件で影響が出得るか」を
# AI に日本語の解説文として生成させる（症状/回避策等の要約とは別軸で、
# 一覧表だけでは読み取りにくい実務上の解釈を補うことが目的）。

def _build_bug_interpretation_prompt(headline_en, status, severity, affected, fixed,
                                      feature_category, symptom_category, occurrence_estimate):
    return (
        "以下はCiscoバグの情報です。ネットワーク運用者向けに「何が起きる不具合か」"
        "「どのような環境・条件で影響が出得るか」を日本語で2〜3文（150文字程度）に"
        "まとめて解説してください。項目の翻訳や値の羅列ではなく、内容の解釈・実務上の"
        "注意点を書いてください。出力は解説文のみとし、見出しや箇条書き記号は付けないでください。\n\n"
        f"【見出し(英語)】{headline_en}\n"
        f"【ステータス】{status or '不明'}\n"
        f"【重要度(Severity)】{severity or '不明'}\n"
        f"【影響バージョン】{affected or '記載なし'}\n"
        f"【修正バージョン】{fixed or '（未記載）'}\n"
        f"【自動分類: 利用機能】{feature_category}\n"
        f"【自動分類: 素因】{symptom_category}\n"
        f"【自動推定: 発生しやすさ】{occurrence_estimate}\n"
    )


def interpret_bug_ja(headline_en, status, severity, affected, fixed,
                      feature_category, symptom_category, occurrence_estimate,
                      groq_key=None, gemini_key=None, open_router_key=None):
    """
    バグ情報一式から、AI に「何が起きるか・どんな環境で影響が出得るか」を
    日本語で解説させる。フォールバック順: Groq → Gemini → Open Router。
    いずれのキーも無い、または全て失敗した場合は None を返す。
    """
    headline_en = _safe_str(headline_en)
    if not headline_en:
        return None

    prompt = _build_bug_interpretation_prompt(
        headline_en, _safe_str(status), _safe_str(severity),
        _safe_str(affected), _safe_str(fixed), feature_category, symptom_category, occurrence_estimate
    )

    result = _call_groq_prompt(prompt, groq_key, max_tokens=250)
    if result:
        return result
    result = _call_gemini_prompt(prompt, gemini_key)
    if result:
        return result
    result = _call_open_router_prompt(prompt, open_router_key, max_tokens=250)
    if result:
        return result

    return None


def _build_vendor_issue_interpretation_prompt(description, workaround, category):
    return (
        "以下はネットワーク機器ベンダー（Palo Alto、YAMAHA等）の公式ドキュメントに"
        "記載された既知の問題です。ネットワーク運用者向けに「どういう状況・条件で"
        "発生するか」「何が起きるか」を日本語で2〜3文（150文字程度）にまとめて"
        "解説してください。原文の翻訳ではなく、内容の解釈・実務上の注意点を書いて"
        "ください。出力は解説文のみとし、見出しや箇条書き記号は付けないでください。\n\n"
        f"【分類】{category or '一般 / その他'}\n"
        f"【説明】{description}\n"
        f"【回避策】{workaround or '（記載なし）'}\n"
    )


def interpret_vendor_issue_ja(description, workaround, category,
                               groq_key=None, gemini_key=None, open_router_key=None):
    """
    Palo Alto / YAMAHA 等、Cisco以外のベンダーの貼り付け解析結果（description/workaround）
    から、AI に「どういうときに発生するか・何が起きるか」を日本語で解説させる。
    interpret_bug_ja() のCisco専用フィールド（Status/Severity等）に依存しない版。
    フォールバック順: Groq → Gemini → Open Router。いずれのキーも無い、または
    全て失敗した場合は None を返す。
    """
    description = _safe_str(description)
    if not description:
        return None

    prompt = _build_vendor_issue_interpretation_prompt(description, _safe_str(workaround), category)

    result = _call_groq_prompt(prompt, groq_key, max_tokens=250)
    if result:
        return result
    result = _call_gemini_prompt(prompt, gemini_key)
    if result:
        return result
    result = _call_open_router_prompt(prompt, open_router_key, max_tokens=250)
    if result:
        return result

    return None


# ==================== バージョン比較 ====================

_VERSION_DIGITS_RE = re.compile(r'\d+')


def _parse_version_tuple(token):
    """
    バージョン文字列から (major, minor, patch) の整数タプルを抽出する。

    コードネーム接頭辞（Dublin-17.12.5）、括弧表記（17.12(4.2)）、
    末尾の英字サフィックス（17.12.4a）、旧 IOS 表記（3.10.1E_ngwc）などを許容する。
    数値が2つ未満しか取れない場合（sdk-master など）は None を返す。
    """
    digits = _VERSION_DIGITS_RE.findall(str(token))
    if len(digits) < 2:
        return None
    nums = [int(d) for d in digits[:3]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def version_affects_bug(affected_str, fixed_str, target_version):
    """
    target_version 時点でバグが「影響あり（未修正）」かどうかを判定する。

    ロジック:
    1. target と同じトレイン（major.minor）の Known Affected Release(s) の中に
       target 以前（同じか古い）のバージョンがあれば、そのトレインで「影響が始まっている」とみなす
    2. 同じトレインの Known Fixed Releases の中に target 以前（同じか古い）の修正版が
       無ければ「まだ直っていない」と判定し True を返す
    3. target_version が数値として解析できない場合（例: "master" 等）は、
       従来通り Known Affected Release(s) への部分文字列一致にフォールバックする

    注意（推測ロジックである点）:
    これは「Known Affected Release(s) に載っている最も古いバージョンから、
    修正版が出るまでの間はずっと影響が続いている」という前提に基づく推測であり、
    CSVデータ上の裏付けではない。例えば 17.15.2 のみが Known Affected Release(s)
    に記載されていて 17.15.5 で本関数が True を返した場合でも、実際には中間の
    17.15.3 や 17.15.4 では別の変更により症状が出なくなっている可能性があり、
    その逆に 17.15.4 では発生しないが 17.15.5 で再発している可能性もある。
    「発生する可能性がある」という注意喚起として使い、確定情報としては
    Cisco Bug Search の該当バグページやリリースノートで必ず裏取りすること。
    """
    target = _parse_version_tuple(target_version)

    if target is None:
        return str(target_version).lower() in str(affected_str).lower()

    train = target[:2]

    affected_tokens = str(affected_str).split() if pd.notna(affected_str) else []
    affected_versions = [
        v for v in (_parse_version_tuple(t) for t in affected_tokens)
        if v is not None and v[:2] == train
    ]

    if not affected_versions:
        return False

    if not any(v <= target for v in affected_versions):
        # 同トレインの影響開始バージョンが target より後 → まだそのバージョンに到達していない
        return False

    fixed_tokens = str(fixed_str).split() if pd.notna(fixed_str) else []
    fixed_versions = [
        v for v in (_parse_version_tuple(t) for t in fixed_tokens)
        if v is not None and v[:2] == train
    ]

    if any(v <= target for v in fixed_versions):
        # 同トレインで target 以前に修正版がリリース済み → 既に直っている
        return False

    return True


# ==================== バグの自動分類・発生しやすさ推定 ====================
# ユーザーが手元で使っていた集計スクリプト（Nexus/Catalyst 向け）のキーワード分類・
# 発生しやすさ推定ロジックを移植し、製品を問わず使えるよう分類ルールを統合したもの。
# いずれもヘッドライン中のキーワードマッチによる目安であり、実際のヒット件数等の
# 統計データに基づくものではない。

_BUG_FEATURE_RULES = [
    ("IPsec/VPN", r"\bipsec\b|\bvpn\b|\bike\b|\bl2tp\b|\bpptp\b|dmvpn"),
    ("vPC/ピアリンク", r"\bvpc\b|peer[- ]?link|peer[- ]?keepalive|peer[- ]?gateway"),
    ("VXLAN/EVPN", r"vxlan|evpn|\bnve\b|vtep|type-5|type-2|anycast gateway|l3vni|l2vni"),
    ("BGP", r"\bbgp\b"),
    ("OSPF", r"\bospf\b|ospfv3"),
    ("EIGRP", r"\beigrp\b"),
    ("IS-IS", r"\bisis\b|is-is"),
    ("PIM/マルチキャスト", r"\bpim\b|multicast|igmp|msdp|\bmroute"),
    ("HSRP/VRRP/冗長化/スタック", r"\bhsrp\b|\bvrrp\b|\bglbp\b|first hop|fhrp|redundan|stackwise|\bsvl\b|\bstack\b|switchover"),
    ("STP/L2/MACアドレス学習", r"spanning[- ]?tree|\bstp\b|\bmst\b|bpdu|\bvlan\b|mac address|\bl2\b"),
    ("LACP/EtherChannel", r"port[- ]?channel|\blacp\b|\blag\b|ether[- ]?channel"),
    ("FEX", r"\bfex\b|fabric extender|satellite"),
    ("OTV", r"\botv\b|overlay transport"),
    ("MPLS/SR", r"\bmpls\b|segment routing|\bsr-?te\b|\bldp\b|\bl3vpn\b"),
    ("QoS", r"\bqos\b|policy[- ]?map|class[- ]?map|policer|\bdscp\b"),
    ("TrustSec(CTS/SGACL/SGT)", r"\bcts\b|sgacl|\bsgt\b|trustsec|security[- ]?group"),
    ("FCoE/ストレージ", r"\bfcoe\b|fibre channel|\bfc\b san|\bnpv\b|\bnpiv\b"),
    ("SNMP", r"\bsnmp\b"),
    ("NTP/PTP", r"\bntp\b|\bptp\b|precision time"),
    ("Syslog/ログ", r"syslog|logging\b|\blog\b"),
    ("SD-WAN/クラウド", r"sd-?wan|vmanage|vsmart|vbond|\bgcp\b|\bazure\b|\bnsi\b|gvnic|onboarding"),
    ("NX-API/プログラマビリティ", r"nx-?api|netconf|restconf|\byang\b|grpc|gnmi|telemetry|\bapi\b"),
    ("DHCP/IPアドレス", r"\bdhcp\b|dhcpv6|ip address|\barp\b|\bnd\b"),
    ("SPAN/ERSPAN/監視", r"\bspan\b|erspan|sflow|netflow|\bmirror\b"),
    ("認証(AAA/802.1X)", r"\bmacsec\b|\bmka\b|\bdot1x\b|802\.1x|\baaa\b|tacacs|radius|radsec|control plane|\bcopp\b"),
    ("無線(WLC/AP)", r"\bwlc\b|wireless|access point|\bap\b joined|\bcapwap\b"),
    ("ライセンス/システム/リソース", r"licens|\bcpu\b|memory|\bmem\b|\bprocess\b|kernel|\bcore\b|resource|\bdisk\b"),
    ("ハードウェア/転送(ASIC/FED/OEF)", r"\basic\b|forwarding|\bfib\b|\btcam\b|\bfed\b|\boef\b|hardware|linecard|line card|\bsup\b|module|transceiver|\bsfp\b|\bqsfp\b|\bpoe\b"),
    ("ISSU/インストール/ブート", r"\bissu\b|install|upgrade|downgrade|\bboot\b|bios|\bepld\b|\bimage\b"),
    ("CLI/管理", r"\bcli\b|show tech|show command|management|webui|web gui"),
]

_BUG_SYMPTOM_RULES = [
    ("脆弱性(DoS/セキュリティ)", r"vulnerabilit|\bcve\b|denial of service|\bdos\b|exploit|security advisory|unauthenticated"),
    ("クラッシュ", r"crash|\bcore\b|coredump|core file|segfault|signal 11|sigabrt"),
    ("予期しないリロード/再起動", r"unexpected(ly)? (reload|reboot|restart)|reset(s)? unexpected|reload(s)? unexpected"),
    ("リロード/再起動", r"\breload|\breboot|restart|reset\b"),
    ("メモリリーク", r"memory leak|mem leak|\bleak\b"),
    ("高CPU", r"high cpu|cpu (spike|util|high)|100% cpu"),
    ("ハング/無応答", r"hang|unresponsive|stuck|freeze|deadlock|not respond"),
    ("フラップ/不安定", r"flap|unstable|bounce"),
    ("トレースバック", r"traceback|back[- ]?trace"),
    ("パケットドロップ/損失", r"packet (drop|loss)|drop(s|ped|ping)?\b|black[- ]?hole|traffic loss"),
    ("誤動作/表示", r"incorrect|wrong|mismatch|inconsistent|stale|not update|does not (show|display|reflect)"),
    ("誤動作/失敗", r"fail|error|unable|not work|does not work|not function|broken"),
]


def _safe_str(value):
    """
    None/NaN(float)/非文字列を安全に空文字列（またはstr化）へ変換する。

    実データのCSV/Excelには欠損セルがNaN（float）として入ってくることがあり、
    `not value` や `value or ""` では NaN が真値扱いされて素通りしてしまうため
    （NaNは0ではないため）、その後の .strip()/re.search() 等で例外になる。
    テキストを扱う分類・推定系の関数は入力を必ずこれに通してから処理する。
    """
    if value is None:
        return ""
    if isinstance(value, float) and pd.isna(value):
        return ""
    return str(value)


def classify_bug_feature(text):
    """ヘッドラインのキーワードから利用機能カテゴリを推定する（最大2件、"/"区切り）"""
    text = _safe_str(text)
    if not text:
        return "その他/システム"
    hits = [name for name, pattern in _BUG_FEATURE_RULES if re.search(pattern, text, re.IGNORECASE)]
    return " / ".join(hits[:2]) if hits else "その他/システム"


def classify_bug_symptom(text):
    """ヘッドラインのキーワードから症状カテゴリ（素因）を推定する（最大2件、"/"区切り）"""
    text = _safe_str(text)
    if not text:
        return "その他"
    hits = [name for name, pattern in _BUG_SYMPTOM_RULES if re.search(pattern, text, re.IGNORECASE)]
    return " / ".join(hits[:2]) if hits else "その他"


_OCCURRENCE_RARE_KEYWORDS = [
    "multiple", "repeated", "aggressive", "stress", "scale", "scaled", "race",
    "corner", "rare", "intermittent", "specific", "continuous", "flap",
    "churn", "soak", "overnight", "thousand", "back-to-back", "iteration",
    "toggl", "burst", "bulk", "endlessly", "high scale", "under load",
]
_OCCURRENCE_COMMON_KEYWORDS = [
    "memory leak", "leak", "on reload", "after upgrade", "after reboot",
    "on boot", "at boot", "on startup", "every ", "always", "over time",
    "gradually", "high cpu",
]


def estimate_occurrence_likelihood(status, headline, target_affected=None):
    """
    バグの発生しやすさを Bug Status とヘッドラインのキーワードから推定する。

    実際のヒット件数や統計データに基づくものではなく、あくまで目安。重要な判断の
    前には必ずバグページ本文で実際の発生条件を確認すること。

    Args:
        status: Bug Status（Open/Fixed/Duplicate/Terminated 等）
        headline: BUG headline（英語原文）
        target_affected: 指定バージョンへの影響有無（True/False）。None なら注記なし
    """
    s = _safe_str(status).strip().lower()
    h = _safe_str(headline).lower()
    tail = "（※指定バージョンでは影響なし・参考情報）" if target_affected is False else ""

    if s == "duplicate":
        return "懸念低: 別バグに統合(Duplicate)＝実質クローズ" + tail
    if s == "terminated":
        return "懸念低: 打ち切り(Terminated)" + tail
    if s == "unreproducible":
        return "懸念低: 再現不可(Unreproducible)＝発生性低い" + tail
    if s in ("fixed", "resolved", "closed", "verified"):
        return "修正済: 該当リリースで解消(懸念なし)" + tail

    if re.search(r"vulnerabilit|denial of service|\bdos\b|unauthenticated", h):
        return "中〜高（未修正/脆弱性）: 設定・攻撃条件が揃えば発生し得る。SMU/修正版の早期適用を推奨" + tail

    rare = next((k for k in _OCCURRENCE_RARE_KEYWORDS if k in h), None)
    common = next((k for k in _OCCURRENCE_COMMON_KEYWORDS if k in h), None)
    if common and not rare:
        return f"中〜高（未修正）: 通常操作/時間経過で発生し得る（条件: {common.strip()}）" + tail
    if rare:
        return f"低〜中（未修正）: 特定条件/反復・高負荷時に発生（条件: {rare}）＝通常運用では起きにくい" + tail
    return "中（未修正）: 明確な高頻度要因は少。発生条件は原文/URL参照" + tail


# ==================== バグ検索 ====================

_FEATURE_QUOTED_RE = re.compile(r'["“”](.+?)["“”]')
_FEATURE_DELIMITER_RE = re.compile(r'[,，、\s]+')


def split_feature_terms(feature):
    """
    機能検索文字列を複数のキーワードに分割する。

    区切り文字: 全角/半角カンマ（, ， 、）およびスペース（全角/半角）。
    「"Catalyst 9300"」のようにダブルクォート（全角/半角）で囲むと、
    中にスペースが含まれていても1つのキーワードとして保持される。

    例:
        "VPN Multicast"       -> ["VPN", "Multicast"]（スペース区切りでOR）
        "VPN,Multicast"       -> ["VPN", "Multicast"]（カンマ区切りでOR）
        '"Catalyst 9300" VPN' -> ["Catalyst 9300", "VPN"]（クォート部分は1語のまま）
        "Catalyst 9300"（クォート無し） -> ["Catalyst", "9300"]（スペースで分割される）
    """
    if not feature:
        return []

    terms = [m.group(1).strip() for m in _FEATURE_QUOTED_RE.finditer(feature) if m.group(1).strip()]
    remainder = _FEATURE_QUOTED_RE.sub(' ', feature)
    terms += [t.strip() for t in _FEATURE_DELIMITER_RE.split(remainder) if t.strip()]

    return terms


def search_bugs(df, feature=None, version=None, severity=None, ios_version=None, sort_by=None):
    """
    条件に応じて df をフィルタリングする

    Args:
        df: バグデータ全体
        feature: Product - Series / BUG headline に対する部分一致。
            カンマ（, ， 、）またはスペース（全角/半角）区切りで複数キーワードを指定すると
            OR 検索になる（例: "VPN Multicast" や "VPN,Multicast" はどちらも同じ）。
            スペースを含む語をそのまま1語として検索したい場合はダブルクォートで囲む
            （例: '"Catalyst 9300" VPN'）。split_feature_terms 参照。
        version: 検索バージョン。同トレイン内で「これ以前のバージョンから影響していて、
            まだ修正版が出ていない」バグも含めてマッチする（version_affects_bug 参照）。
            数値として解釈できない文字列を渡した場合は部分一致にフォールバックする。
            ※ これは推測ロジックであり、中間バージョン（例: 17.15.2 のみ記載の場合の
            17.15.3 や 17.15.4）で実際に発生するかどうかを保証するものではない。
            「発生する可能性がある」候補として扱い、確定判断は個別バグページで確認すること。
        severity: 対象とする Severity のリスト（例: [1, 2, 3]）
        ios_version: 特定 IOS バージョンでの絞り込み（version と併用可、判定ロジックは同じ）
        sort_by: "severity" | "last_modified" | "bug_id"

    Returns:
        絞り込み・ソート済みの DataFrame
    """
    results = df.copy()

    if severity:
        results = results[results["Bug Severity"].astype(int).isin(severity)]

    if feature:
        terms = split_feature_terms(feature)
        if terms:
            mask = pd.Series(False, index=results.index)
            for term in terms:
                mask = mask | (
                    results["Product - Series"].str.contains(term, case=False, na=False) |
                    results["BUG headline"].str.contains(term, case=False, na=False)
                )
            results = results[mask]

    if version:
        mask = results.apply(
            lambda row: version_affects_bug(
                row["Known Affected Release(s)"], row.get("Known Fixed Releases"), version
            ),
            axis=1,
        )
        results = results[mask]

    if ios_version:
        mask = results.apply(
            lambda row: version_affects_bug(
                row["Known Affected Release(s)"], row.get("Known Fixed Releases"), ios_version
            ),
            axis=1,
        )
        results = results[mask]

    if sort_by == "severity":
        results = results.sort_values("Bug Severity", ascending=True)
    elif sort_by == "last_modified":
        results = results.sort_values("Last Modified", ascending=False)
    elif sort_by == "bug_id":
        results = results.sort_values("BUG Id")

    return results


def list_affected_releases(df):
    """CSV 内に登場する全 Known Affected Release(s) のユニーク一覧（降順ソート）"""
    all_releases = set()
    for releases in df["Known Affected Release(s)"].dropna():
        for release in str(releases).split():
            all_releases.add(release.strip())
    return sorted([r for r in all_releases if r], reverse=True)


# ==================== Excel レポート生成 ====================

def _write_simple_sheet(wb, sheet_name, headers, rows):
    """
    見出し行 + 単純な表形式データを1シートとして追加する共通ヘルパー。
    Palo Alto の CVE 検索結果や YAMAHA 等の貼り付け解析結果など、
    Cisco 固有ではないデータをシート分けしてExcelに含めるのに使う。

    Args:
        wb: openpyxl の Workbook
        sheet_name: シート名（31文字を超える場合は自動的に切り詰める）
        headers: 列見出しのリスト
        rows: 各行のリストのリスト（列数は headers と揃える）
    """
    # Excel のシート名は31文字までという制約があるため切り詰める
    ws = wb.create_sheet(sheet_name[:31])

    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    border = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'), bottom=Side(style='thin'),
    )

    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    for row_idx, row_values in enumerate(rows, 2):
        for col, value in enumerate(row_values, 1):
            cell = ws.cell(row=row_idx, column=col)
            cell.value = value
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = border

    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = 32

    return ws


def create_excel_report(results, analysis_data, search_params, include_release_notes=False,
                         translation_engine='google', deepl_api_key=None, nvidia_api_key=None,
                         extra_sheets=None, groq_api_key=None, gemini_api_key=None,
                         open_router_api_key=None, target_version=None):
    """
    Excel 形式のレポートを生成

    複数シート構成:
    - Sheet1 検索結果: バグ情報 + 分析結果（include_release_notes=True で症状/条件/回避策/詳細説明を日本語で追加）
    - Sheet2 分析詳細: 分析結果のみ
    - Sheet3 検索パラメータ: 検索条件とメタデータ
    - extra_sheets で指定した分、追加のシート（例: Palo Alto の CVE検索結果、
      YAMAHA等の貼り付け解析結果）

    Args:
        extra_sheets: [{"name": str, "headers": [...], "rows": [[...], ...]}, ...] の形式で
            追加シートを指定する（省略可）。複数ベンダーの結果を1つのExcelにまとめたい場合に使う。
        include_release_notes: True にすると、results の各行の "Release Note Enclosure" を
            parse_release_note() で解析し、翻訳した症状/条件/回避策/詳細説明を列として追加する。
            件数が多いと翻訳API呼び出しが増えて生成に時間がかかる点に注意。
        translation_engine, deepl_api_key, nvidia_api_key: include_release_notes=True の際に使う翻訳設定
        groq_api_key, gemini_api_key, open_router_api_key: 指定があれば、症状/回避策/詳細説明を
            翻訳の代わりに AI で日本語要約する（生ログ・スタックトレース等を除いた要点のみ）。
            いずれも無ければ通常の翻訳結果を使う。
        target_version: 指定すると "{target_version}影響" 列を追加し、そのバージョンへの
            影響有無を version_affects_bug() で判定して記載する（省略可）。
        groq_api_key/gemini_api_key/open_router_api_key のいずれかがあれば、末尾に
            「AI解説（内容の解釈）」列を追加し、見出し・ステータス・重要度・影響/修正
            バージョン・自動分類結果から「何が起きる不具合か」「どんな環境で影響が
            出得るか」をAIに日本語で解説させる（1行につきAPI呼び出しが1回増えるため、
            件数が多いと生成に時間がかかる）。キーが無ければこの列自体を追加しない。
    """
    include_ai_interpretation = bool(groq_api_key or gemini_api_key or open_router_api_key)
    wb = Workbook()
    ws1 = wb.active
    ws1.title = "検索結果"
    ws2 = wb.create_sheet("分析詳細")
    ws3 = wb.create_sheet("検索パラメータ")

    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )

    # Sheet1: 検索結果
    # 深刻度順（Severity 数字の小さい順 = 重大な順）に並べ替えてから出力する。
    # 数字以外や欠損は末尾に回す
    sorted_results = results.copy()
    sorted_results["_severity_sort"] = pd.to_numeric(sorted_results.get("Bug Severity"), errors="coerce")
    sorted_results = sorted_results.sort_values(by="_severity_sort", ascending=True, na_position="last")

    headers = ["Bug ID", "Headline (日本語)", "Headline (英語原文・参考)", "Severity", "Status",
               "Affected Releases", "Fixed Releases", "利用機能", "素因"]
    if target_version:
        headers.append(f"{target_version}影響")
    headers += ["発生可能性", "発生しやすさ(推定)", "関連機能", "コメント", "URL"]
    release_note_cols = ["症状 (日本語)", "条件 (日本語)", "回避策 (日本語)", "詳細説明 (日本語)"]
    release_note_keys = ["症状", "条件", "回避策", "詳細説明"]
    if include_release_notes:
        headers = headers + release_note_cols + ["リリースノート原文（英語・参考）"]
    if include_ai_interpretation:
        headers = headers + ["AI解説（内容の解釈）"]

    for col, header in enumerate(headers, 1):
        cell = ws1.cell(row=1, column=col)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    for row, (idx, bug_row) in enumerate(sorted_results.iterrows(), 2):
        bug_id = bug_row["BUG Id"]
        analysis = analysis_data.get(bug_id, {})
        headline_en = bug_row.get("BUG headline", "")
        headline = bug_row.get("BUG headline (日本語)")
        if headline is None or (isinstance(headline, float) and pd.isna(headline)):
            headline = headline_en

        feature_cat = classify_bug_feature(headline_en)
        symptom_cat = classify_bug_symptom(headline_en)

        target_affected = None
        row_data = [
            bug_id,
            headline,
            headline_en,
            bug_row["Bug Severity"],
            bug_row["Bug Status"],
            bug_row["Known Affected Release(s)"],
            bug_row["Known Fixed Releases"],
            feature_cat,
            symptom_cat,
        ]
        if target_version:
            target_affected = version_affects_bug(
                bug_row["Known Affected Release(s)"], bug_row.get("Known Fixed Releases"), target_version
            )
            row_data.append("影響あり" if target_affected else "対象外")
        occurrence_est = estimate_occurrence_likelihood(
            bug_row["Bug Status"], headline_en, target_affected=target_affected
        )
        row_data += [
            analysis.get("possibility", "-"),
            occurrence_est,
            ", ".join(analysis.get("tags", [])),
            analysis.get("comment", ""),
            bug_row.get("URL", ""),
        ]

        if include_release_notes:
            raw_note = bug_row.get("Release Note Enclosure", "")
            if pd.isna(raw_note):
                raw_note = ""
            sections = None
            for key, col_name in zip(release_note_keys, release_note_cols):
                # 呼び出し側（app.py）で既に日本語訳/AI要約済みの列があれば、それをそのまま使い、
                # 二重に翻訳APIを呼ばない。無ければ（条件列、または results にまだ無い場合）
                # ここで初めて parse_release_note + 翻訳を行う
                existing = bug_row.get(col_name)
                if existing is not None and not (isinstance(existing, float) and pd.isna(existing)) and existing != "":
                    row_data.append(existing)
                    continue

                if sections is None:
                    sections = parse_release_note(raw_note)
                content = sections.get(key, "")
                if content:
                    summary = None
                    if groq_api_key or gemini_api_key or open_router_api_key:
                        summary = summarize_technical_text_ja(
                            content, groq_key=groq_api_key, gemini_key=gemini_api_key,
                            open_router_key=open_router_api_key
                        )
                    content = summary or translate_headline(
                        content, engine=translation_engine,
                        deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key
                    )
                row_data.append(content)
            row_data.append(clean_html_tags(raw_note))

        if include_ai_interpretation:
            interpretation = interpret_bug_ja(
                headline_en, bug_row["Bug Status"], bug_row["Bug Severity"],
                bug_row["Known Affected Release(s)"], bug_row.get("Known Fixed Releases"),
                feature_cat, symptom_cat, occurrence_est,
                groq_key=groq_api_key, gemini_key=gemini_api_key, open_router_key=open_router_api_key,
            )
            row_data.append(interpretation or "")

        for col, value in enumerate(row_data, 1):
            cell = ws1.cell(row=row, column=col)
            cell.value = value
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = border

    _col_widths = {
        "Bug ID": 15, "Headline (日本語)": 40, "Headline (英語原文・参考)": 40, "Severity": 10,
        "Status": 12, "Affected Releases": 25, "Fixed Releases": 25, "利用機能": 22, "素因": 18,
        "発生可能性": 12, "発生しやすさ(推定)": 42, "関連機能": 20, "コメント": 30, "URL": 30,
        "症状 (日本語)": 35, "条件 (日本語)": 35, "回避策 (日本語)": 35, "詳細説明 (日本語)": 35,
        "リリースノート原文（英語・参考）": 45, "AI解説（内容の解釈）": 55,
    }
    for col_idx, header in enumerate(headers, 1):
        width = 15 if header.endswith("影響") else _col_widths.get(header, 20)
        ws1.column_dimensions[get_column_letter(col_idx)].width = width

    # Sheet2: 分析詳細
    analysis_headers = ["Bug ID", "発生可能性", "関連機能", "コメント"]

    for col, header in enumerate(analysis_headers, 1):
        cell = ws2.cell(row=1, column=col)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.border = border

    for row, (bug_id, data) in enumerate(analysis_data.items(), 2):
        row_data = [
            bug_id,
            data.get("possibility", "-"),
            ", ".join(data.get("tags", [])),
            data.get("comment", "")
        ]

        for col, value in enumerate(row_data, 1):
            cell = ws2.cell(row=row, column=col)
            cell.value = value
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = border

    ws2.column_dimensions['A'].width = 15
    ws2.column_dimensions['B'].width = 15
    ws2.column_dimensions['C'].width = 25
    ws2.column_dimensions['D'].width = 40

    # Sheet3: 検索パラメータ
    params_data = [
        ["検索パラメータ", ""],
        ["", ""],
        ["タイムスタンプ", datetime.now().isoformat()],
        ["機能", search_params.get("feature") or "（なし）"],
        ["バージョン", search_params.get("version") or "（なし）"],
        ["Severity フィルタ", ", ".join(map(str, search_params.get("severity", [])))],
        ["", ""],
        ["分析情報", ""],
        ["分析済みバグ数", len(analysis_data)],
        ["", ""],
        ["注意事項", ""],
        ["バージョン検索について",
         "旧バージョンから未修正のまま続いている可能性があるバグを推測で含みます。"
         "中間バージョンで実際に発生するとは限らないため、重要な判断の前に各バグページで確認してください。"],
    ]

    for row, (key, value) in enumerate(params_data, 1):
        cell_key = ws3.cell(row=row, column=1)
        cell_value = ws3.cell(row=row, column=2)

        cell_key.value = key
        cell_value.value = value
        cell_value.alignment = Alignment(wrap_text=True, vertical="top")

        if key in ["検索パラメータ", "分析情報", "注意事項"]:
            cell_key.fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
            cell_key.font = Font(bold=True)

        cell_key.border = border
        cell_value.border = border

    ws3.column_dimensions['A'].width = 20
    ws3.column_dimensions['B'].width = 60

    for sheet_spec in (extra_sheets or []):
        _write_simple_sheet(wb, sheet_spec["name"], sheet_spec["headers"], sheet_spec["rows"])

    excel_buffer = io.BytesIO()
    wb.save(excel_buffer)
    excel_buffer.seek(0)

    return excel_buffer.getvalue()


def create_combined_excel_report(cisco=None, extra_sheets=None):
    """
    Cisco（構造化検索結果）と、Palo Alto の CVE 検索結果・YAMAHA 等の貼り付け解析結果
    （どちらも extra_sheets 側）を、1つのExcelファイルにシート分けしてまとめる。
    どちらも省略可（両方 None なら空のExcelを返す）。

    Args:
        cisco: None、または以下の形式の dict:
            {"results": DataFrame, "analysis_data": dict, "search_params": dict,
             "include_release_notes": bool（省略可）, "translation_engine": str（省略可）,
             "deepl_api_key": str（省略可）, "nvidia_api_key": str（省略可）,
             "groq_api_key": str（省略可）, "gemini_api_key": str（省略可）,
             "open_router_api_key": str（省略可）, "target_version": str（省略可）}
        extra_sheets: [{"name": str, "headers": [...], "rows": [[...], ...]}, ...] または None

    Returns:
        Excel ファイルのバイト列
    """
    if cisco is not None:
        return create_excel_report(
            cisco["results"], cisco["analysis_data"], cisco["search_params"],
            include_release_notes=cisco.get("include_release_notes", False),
            translation_engine=cisco.get("translation_engine", "google"),
            deepl_api_key=cisco.get("deepl_api_key"), nvidia_api_key=cisco.get("nvidia_api_key"),
            groq_api_key=cisco.get("groq_api_key"), gemini_api_key=cisco.get("gemini_api_key"),
            open_router_api_key=cisco.get("open_router_api_key"),
            target_version=cisco.get("target_version"),
            extra_sheets=extra_sheets,
        )

    wb = Workbook()
    wb.remove(wb.active)  # デフォルトで作られる空シートを削除

    for sheet_spec in (extra_sheets or []):
        _write_simple_sheet(wb, sheet_spec["name"], sheet_spec["headers"], sheet_spec["rows"])

    if not wb.sheetnames:
        wb.create_sheet("結果なし")  # シートが1つも無いとExcelファイルとして不正になるため

    excel_buffer = io.BytesIO()
    wb.save(excel_buffer)
    excel_buffer.seek(0)

    return excel_buffer.getvalue()


# ==================== NVD 検索（Cisco 以外のベンダー向け） ====================
#
# Cisco は bugSearch.csv という構造化データがあるため search_bugs() で高速に
# 検索できるが、Palo Alto や YAMAHA のようにそれに相当するデータセットを
# 持たないベンダーについては、NVD（米国立脆弱性データベース）の公開APIを
# キーワード検索することで代替する。CVE は全ベンダー共通でNVDに登録されており、
# CVSS スコア（＝緊急度）も構造化データとして取得できる。
# API仕様: https://nvd.nist.gov/developers/vulnerabilities

NVD_API_BASE = "https://services.nvd.nist.gov/rest/json/cves/2.0"

CVSS_SEVERITY_LABELS = {
    "CRITICAL": "緊急 (Critical)",
    "HIGH": "重要 (High)",
    "MEDIUM": "警告 (Medium)",
    "LOW": "注意 (Low)",
    "NONE": "情報 (None)",
}


def _extract_cvss(metrics):
    """CVE の metrics ブロックから CVSS スコアと深刻度を取り出す（v3.1 → v3.0 → v2 の優先順）"""
    for key in ("cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
        entries = metrics.get(key)
        if entries:
            cvss_data = entries[0].get("cvssData", {})
            score = cvss_data.get("baseScore")
            severity = entries[0].get("baseSeverity") or cvss_data.get("baseSeverity")
            return score, severity
    return None, None


AFFECTED_LABELS = {
    True: "影響あり",
    False: "対象外 / 修正済みの可能性",
    None: "判定不可（データ不足）",
}


def _version_in_cpe_match(target, cpe_match):
    """
    target: _parse_version_tuple() で得た (major, minor, patch) タプル
    cpe_match: NVD configurations 内の1つの cpeMatch エントリ

    target が cpe_match の示すバージョン範囲に含まれるか判定する。
    範囲指定（versionStart/EndIncluding/Excluding）が無い場合は、
    criteria 文字列自体に埋め込まれた具体的なバージョンと比較する。
    """
    start_inc = cpe_match.get("versionStartIncluding")
    start_exc = cpe_match.get("versionStartExcluding")
    end_inc = cpe_match.get("versionEndIncluding")
    end_exc = cpe_match.get("versionEndExcluding")

    if not any([start_inc, start_exc, end_inc, end_exc]):
        # 範囲指定なし → criteria (cpe:2.3:o:vendor:product:VERSION:...) 内の
        # バージョン部分（6番目のコロン区切り要素）と直接比較する
        parts = cpe_match.get("criteria", "").split(":")
        if len(parts) > 5:
            specific_version = parts[5]
            if specific_version not in ("*", "-", ""):
                v = _parse_version_tuple(specific_version)
                if v:
                    return v == target
        # 具体的なバージョンが取れない（ワイルドカードのみ）→ 判定材料なし
        return None

    if start_inc:
        v = _parse_version_tuple(start_inc)
        if v and target < v:
            return False
    if start_exc:
        v = _parse_version_tuple(start_exc)
        if v and target <= v:
            return False
    if end_inc:
        v = _parse_version_tuple(end_inc)
        if v and target > v:
            return False
    if end_exc:
        v = _parse_version_tuple(end_exc)
        if v and target >= v:
            return False

    return True


def check_version_affected(cve, target_version):
    """
    1件の NVD CVE 生データ（configurations を含む）に対して、
    target_version が影響を受けるかどうかを判定する。

    NVD の configurations には、CPE（対象製品・バージョン範囲）単位で
    「脆弱かどうか」と「どのバージョン範囲か」が構造化データとして入っている。
    Cisco の version_affects_bug() と同様の考え方で、指定バージョンが
    その範囲内かどうかをバージョン番号として比較する。

    Returns:
        True  : 影響を受ける可能性が高い（脆弱なバージョン範囲に含まれる）
        False : 影響を受けない（対象範囲外、＝修正済みの可能性）
        None  : configurations が無い、またはバージョン範囲が特定できず判定不可
    """
    target = _parse_version_tuple(target_version)
    if target is None:
        return None

    configurations = cve.get("configurations", [])
    if not configurations:
        return None

    saw_definitive_match = False
    for config in configurations:
        for node in config.get("nodes", []):
            for cpe_match in node.get("cpeMatch", []):
                if not cpe_match.get("vulnerable", True):
                    continue
                verdict = _version_in_cpe_match(target, cpe_match)
                if verdict is True:
                    return True
                if verdict is False:
                    saw_definitive_match = True

    if saw_definitive_match:
        return False
    return None


def search_cve_by_keyword(keyword, results_limit=20, api_key=None, timeout=20, target_version=None,
                           exact_match=False):
    """
    NVD の公開APIをキーワード検索し、該当する CVE の一覧を返す。

    Args:
        keyword: 検索キーワード（例: "PAN-OS 11.1.2", "Yamaha RTX830"）
        results_limit: 取得件数上限（NVD 側の resultsPerPage）
        api_key: NVD API キー（省略可。無しだと 5リクエスト/30秒 とレート制限が厳しい。
            https://nvd.nist.gov/developers/request-an-api-key から無料取得可能）
        timeout: リクエストタイムアウト秒数
        target_version: 指定すると、各 CVE が該当バージョンに影響するかどうかを
            NVD の configurations（CPEバージョン範囲）から判定して affected / affected_ja
            を結果に追加する（Cisco の version_affects_bug 相当）。数値として
            解釈できないバージョンを渡した場合や configurations が無い CVE では
            affected は None（判定不可）になる。
        exact_match: True にすると NVD の keywordExactMatch パラメータを付与し、
            keyword が複数語のフレーズの場合に「語順通りの完全一致」のみを
            対象にする（既定はNVDの通常仕様通り、語ごとの独立したAND＝
            語順を無視して全語が本文のどこかに含まれていればヒット）。
            例えば "Catalyst 9300" を通常のAND検索すると、「Catalyst」と
            「9300」が別々の文脈（例: Nexus 9300関連の脆弱性）で登場するだけの
            無関係なCVEも拾ってしまうため、厳密フレーズ一致で誤検出を減らす。

    Returns:
        成功時: [{"cve_id", "description_en", "cvss_score", "severity",
                  "severity_ja", "published", "url", ["affected", "affected_ja"]}, ...]
        失敗時: {"error": "エラーメッセージ"}
    """
    api_key = (api_key or "").strip()
    headers = {"apiKey": api_key} if api_key else {}
    params = {"keywordSearch": keyword, "resultsPerPage": results_limit}
    if exact_match:
        # NVD公式ドキュメント記載の通り、値を持たないパラメータとして付与する
        params["keywordExactMatch"] = ""

    # NVDは複数リクエストを間隔を空けずに送ると、HTTPステータスは200のまま
    # totalResultsは正しい値を返しつつ vulnerabilities を空配列（resultsPerPage=0）
    # にして「静かにスロットリング」することがある（実際に "Catalyst 9300" を
    # 連続で問い合わせて確認済み）。HTTPエラーにならないため見た目上は成功に
    # 見えるが、実質的には0件と誤認してしまう。totalResults>0なのに
    # vulnerabilitiesが空、というこの兆候を検知したら短い間隔を空けて
    # 再試行する。
    # 応答タイムアウト・接続エラー・5xx（NVD側の一時的な不調）も同様に、
    # 間隔を空けて再試行する（実際に日次収集でRead timed outが連日発生した）。
    # NVDは無効なAPIキーに 404 Not Found を返すため、キー付きで404になった場合は
    # キー無し（レート制限が厳しくなるだけで検索自体は可能）で1度だけ試し直す。
    last_data = None
    for attempt in range(3):
        try:
            response = requests.get(NVD_API_BASE, params=params, headers=headers, timeout=timeout)
            response.raise_for_status()
            data = response.json()
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            if attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            return {"error": str(e)}
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status == 404 and headers:
                headers = {}
                try:
                    response = requests.get(NVD_API_BASE, params=params, timeout=timeout)
                    response.raise_for_status()
                    data = response.json()
                except Exception as retry_error:
                    return {"error": f"{e}（APIキー無しでの再試行も失敗: {retry_error}）"}
            elif status is not None and status >= 500 and attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            else:
                return {"error": str(e)}
        except Exception as e:
            return {"error": str(e)}

        last_data = data
        throttled = data.get("totalResults", 0) > 0 and not data.get("vulnerabilities")
        if not throttled:
            break
        if attempt < 2:
            time.sleep(2 * (attempt + 1))

    return _parse_nvd_response(last_data, target_version=target_version)


# Ciscoの定期ハードニングリリース（"cisco-sa-hardening-*"）アドバイソリでは、
# 1つのアドバイザリに紐づく多数のCVEが、いずれも同じ定型文
# 「As part of Cisco's ongoing commitment to...internally discovered
# vulnerabilities.」から書き出され、CVEごとに異なる具体的な内容（CWE分類等）は
# 2段落目以降にしか現れない。表の見出し列は先頭部分しか見えないため、その
# ままでは全CVEが同じ文言に見えてしまう（実際には別々の脆弱性）。CVE固有の
# 内容を先頭に出し、定型文を後ろに回すことで、表を見ただけで各行の違いが
# 分かるようにする。
_CISCO_HARDENING_BOILERPLATE_RE = re.compile(
    r"^(As part of Cisco's ongoing commitment to proactive security and product "
    r"quality,.*?internally discovered vulnerabilities\.)\s*(.*)$",
    re.DOTALL,
)


def _reorder_cisco_hardening_headline(text):
    """
    上記の定型文＋CVE固有内容という構成の説明文を検知し、CVE固有内容を
    先頭に、定型文を末尾に並べ替える。パターンに一致しない場合はそのまま返す。
    """
    if not text:
        return text
    m = _CISCO_HARDENING_BOILERPLATE_RE.match(text.strip())
    if not m:
        return text
    boilerplate, specific = m.group(1), m.group(2).strip()
    if not specific:
        return text
    return f"{specific}\n\n{boilerplate}"


def _parse_nvd_response(data, target_version=None):
    """NVD API v2.0 の生JSONレスポンスを扱いやすい辞書のリストに変換する"""
    results = []

    for item in data.get("vulnerabilities", []):
        cve = item.get("cve", {})
        cve_id = cve.get("id", "")

        descriptions = cve.get("descriptions", [])
        description_en = next((d["value"] for d in descriptions if d.get("lang") == "en"), "")
        # NVDが取り込んだ元テキストにHTMLエンティティ（&nbsp;等）が残ったまま
        # のことがあるため、表示前にデコードしておく
        description_en = unescape(description_en)
        description_en = _reorder_cisco_hardening_headline(description_en)

        score, severity = _extract_cvss(cve.get("metrics", {}))

        references = cve.get("references", [])
        url = references[0]["url"] if references else f"https://nvd.nist.gov/vuln/detail/{cve_id}"

        entry = {
            "cve_id": cve_id,
            "description_en": description_en,
            "cvss_score": score,
            "severity": severity,
            "severity_ja": CVSS_SEVERITY_LABELS.get(severity, severity or "不明"),
            "published": cve.get("published", ""),
            "url": url,
        }

        if target_version:
            affected = check_version_affected(cve, target_version)
            entry["affected"] = affected
            entry["affected_ja"] = AFFECTED_LABELS[affected]

        results.append(entry)

    return results


def search_cve_with_translation(keyword, engine='google', deepl_api_key=None, nvidia_api_key=None,
                                 results_limit=20, api_key=None, target_version=None):
    """
    search_cve_by_keyword() の結果に日本語訳（description_ja）を付けて返す。

    target_version を指定した場合は、影響あり（affected=True）のCVEを最優先、
    次に判定不可（None）、最後に対象外（False）の順に並べ、各グループ内では
    CVSS スコアの高い順にソートする。target_version を指定しない場合は
    単純に CVSS スコアの高い順（緊急度が高い順）にソートする。
    """
    results = search_cve_by_keyword(
        keyword, results_limit=results_limit, api_key=api_key, target_version=target_version
    )
    if isinstance(results, dict) and "error" in results:
        return results

    for r in results:
        r["description_ja"] = translate_headline(
            r["description_en"], engine=engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key
        )

    if target_version:
        affected_rank = {True: 0, None: 1, False: 2}
        results.sort(key=lambda r: (affected_rank[r["affected"]], -(r["cvss_score"] or 0)))
    else:
        results.sort(key=lambda r: r["cvss_score"] or 0, reverse=True)

    return results


# ==================== ベンダー公式ドキュメントの手動貼り付け解析 ====================
#
# Palo Alto の "Known and Addressed Issues" ページのように、公式サイトが
# ボット対策で自動取得できないベンダーのバグ一覧に対応するための機能。
# ユーザーがブラウザで開いてコピーしたテキストを解析し、ID単位に分解・
# カテゴリ分け・翻訳する。NVD 検索（セキュリティCVEのみ）ではカバーできない、
# 一般的な不具合情報を扱う。


# 形式1: Palo Alto の Known Issues 形式。ID がそれだけで1行を占める
# （例: "PAN-332943" という行の次の行から説明文が始まる）
_ISSUE_ID_LINE_RE = re.compile(r'^([A-Z][A-Z0-9]*-\d+)\s*$', re.MULTILINE)

# 形式2: YAMAHA RT シリーズのリリースノート形式。角括弧の連番の直後（同じ行）に
# 説明文が続く（例: "[12] IKEv2で、鍵交換の始動パケットを受信しない機能を追加した。"）
_BRACKET_ITEM_RE = re.compile(r'^\[(\d+)\]\s*', re.MULTILINE)

# YAMAHA形式内のセクション見出し（例: "■バグ修正", "■新機能"）。
# 連番は見出しをまたいでリセットされる（新機能側の [1] とバグ修正側の [1] は別物）ため、
# どのセクション配下かを識別してIDの衝突を防ぐ
_SECTION_HEADER_RE = re.compile(r'^■\s*(.+?)\s*$', re.MULTILINE)

# 空行（\n\s*\n）で項目を区切る境界。形式3（後述）で使用
_BLANK_LINE_RE = re.compile(r'\n[ \t]*\n+')

_WORKAROUND_RE = re.compile(r'Workaround\s*:\s*', re.IGNORECASE)
_WHITESPACE_RE = re.compile(r'\s+')


def _normalize_block_text(text):
    """
    複数行にまたがるブロックの空白を正規化する。

    改行を含む空白は、前後の文字が両方とも非ASCII（日本語等）の場合はスペースを
    挟まずに連結する（例: 行折り返しで分かれた「処理するよ」+「うにした」を
    「処理するように した」ではなく「処理するようにした」に戻す）。
    それ以外（英語の行折り返し等）は単一スペースに圧縮する。
    """
    text = text.strip()

    def _replace(m):
        ws = m.group(0)
        if '\n' not in ws:
            return ' '
        before = m.string[m.start() - 1] if m.start() > 0 else ''
        after = m.string[m.end()] if m.end() < len(m.string) else ''
        if before and after and not before.isascii() and not after.isascii():
            return ''
        return ' '

    return _WHITESPACE_RE.sub(_replace, text)


def parse_vendor_known_issues(raw_text):
    """
    ベンダー公式ページからコピーしたテキストを、課題単位のリストに分解する。
    3つの形式を自動判定する:

    1. Palo Alto 形式: "PAN-332943" のように ID が単独で1行を占め、
       次の行から説明文（+ 任意で "Workaround:" 以降）が続く
    2. YAMAHA 形式（連番あり）: "[12] 説明文..." のように角括弧の連番の直後に
       説明文が同じ行から続く（連番はそのリリースノート内でのみ一意）
    3. YAMAHA 形式（連番なし・新形式）: RTX1300等の新しいリリースノートで採用されている
       形式で、"■機能追加"/"■バグ修正" 等のセクション見出しの下に、連番の無い項目が
       空行区切りで並ぶ（例: 見出しの直後の段落が1項目、次の空行の後がまた1項目）。
       形式1・2のどちらにも一致しないが "■" 見出しは存在する場合にこの形式として扱う。

    いずれのパターンにも一致しなければ空リストを返す。

    Args:
        raw_text: ブラウザからコピーした生テキスト

    Returns:
        [{"id": "PAN-332943", "description": "...", "workaround": "...", "section": None or "バグ修正"}, ...]
        YAMAHA形式（2・3どちらも）の場合 id は "[1]" のような連番になり、workaround は
        常に空文字列（YAMAHAのリリースノートに Workaround の概念が無いため）。
        "■バグ修正" 等のセクション見出しが検出できた場合、その配下の項目には
        section にその見出し文字列が入る（無ければ None）。YAMAHA形式は見出しを
        またいで連番がリセットされる（新機能側の [1] とバグ修正側の [1] は別物）ため、
        同じ ID の項目を区別する際は id 単独ではなく section と組み合わせて使うこと。
    """
    if not raw_text or not raw_text.strip():
        return []

    matches = list(_ISSUE_ID_LINE_RE.finditer(raw_text))
    if matches:
        issues = []
        for i, m in enumerate(matches):
            issue_id = m.group(1)
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(raw_text)
            block = raw_text[start:end].strip()

            wa_match = _WORKAROUND_RE.search(block)
            if wa_match:
                description = _normalize_block_text(block[:wa_match.start()])
                workaround = _normalize_block_text(block[wa_match.end():])
            else:
                description = _normalize_block_text(block)
                workaround = ""

            if description:
                issues.append({"id": issue_id, "description": description, "workaround": workaround, "section": None})
        return issues

    matches = list(_BRACKET_ITEM_RE.finditer(raw_text))
    if matches:
        section_headers = list(_SECTION_HEADER_RE.finditer(raw_text))

        def _section_at(pos):
            current = None
            for sm in section_headers:
                if sm.start() <= pos:
                    current = sm.group(1)
                else:
                    break
            return current

        issues = []
        for i, m in enumerate(matches):
            issue_id = f"[{m.group(1)}]"
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(raw_text)
            description = _normalize_block_text(raw_text[start:end])

            if description:
                issues.append({
                    "id": issue_id,
                    "description": description,
                    "workaround": "",
                    "section": _section_at(m.start()),
                })
        return issues

    section_headers = list(_SECTION_HEADER_RE.finditer(raw_text))
    if section_headers:
        issues = []
        for i, sm in enumerate(section_headers):
            section_name = sm.group(1)
            start = sm.end()
            end = section_headers[i + 1].start() if i + 1 < len(section_headers) else len(raw_text)
            section_text = raw_text[start:end]

            item_num = 0
            for chunk in _BLANK_LINE_RE.split(section_text):
                description = _normalize_block_text(chunk)
                if not description:
                    continue
                item_num += 1
                issues.append({
                    "id": f"[{item_num}]",
                    "description": description,
                    "workaround": "",
                    "section": section_name,
                })
        return issues

    return []


# カテゴリ名 → 判定に使うキーワード（説明文の小文字化テキストに対して部分一致で判定）。
# 技術用語（ipsec, vpn 等）は日本語の文章中でも半角英数字で書かれることが多いため、
# 英語（Palo Alto）・日本語（YAMAHA）どちらの説明文にも同じキーワードセットで対応できる。
# 1件が複数カテゴリに該当することもある。どれにも該当しなければ「一般 / その他」
VENDOR_ISSUE_CATEGORY_KEYWORDS = {
    "Panorama": ["panorama", "m-700", "template", "log collector"],
    "HA / クラスタ": [
        "ha pair", "high availability", "cluster", "hsf", "hsci",
        " leader", "follower", "standalone", "split brain", "active/passive",
    ],
    "クラウド (GCP/Azure)": ["gcp", "azure", " nsi ", "gvnic", "vm-series", "hotplug"],
    "GlobalProtect": ["globalprotect", "portal", "gateway"],
    "5G / セルラー": [
        "cellular", "5g", "apn", "ztp", "fail-to-wire", "fail-open",
        "zero touch provisioning", "-r-poe", "410r", "450r",
    ],
    "VPN / IPsec": ["ipsec", "vpn", "ike", "l2tp", "pptp"],
    "スイッチ連携 (L2MS)": ["l2ms", "swx", "wlx", "スイッチ"],
}


def categorize_vendor_issue(description):
    """
    説明文（英語・日本語どちらも可）からキーワードマッチで該当カテゴリを判定する。
    複数該当する場合は全て返す。どれにも該当しなければ ["一般 / その他"]。
    """
    text_lower = f" {description.lower()} "
    categories = [
        category for category, keywords in VENDOR_ISSUE_CATEGORY_KEYWORDS.items()
        if any(kw in text_lower for kw in keywords)
    ]
    return categories or ["一般 / その他"]


# ==================== EOL（サポート終了）情報取得 ====================
#
# ベンダー公式のEOLページ（例: paloaltonetworks.com）は自動取得できないことが多いが、
# endoflife.date プロジェクトが GitHub 上で構造化データ（YAML）として公開しており、
# raw.githubusercontent.com は本セッションでもブロックされずアクセスできることを確認済み。

ENDOFLIFE_RAW_BASE = "https://raw.githubusercontent.com/endoflife-date/endoflife.date/master/products"


def _yaml_value_to_str(value):
    """YAML パース後の値（datetime.date や bool 等）を文字列 or None に正規化する"""
    if value is None or value is False:
        return None
    if isinstance(value, _date):
        return value.isoformat()
    return str(value)


def get_eol_info(product_slug, timeout=15):
    """
    endoflife.date（GitHub上のYAMLデータ）から、指定プロダクトのバージョン系統ごとの
    リリース日・EOL日・最新パッチ・関連リンクを取得する。

    Args:
        product_slug: endoflife.date 上のプロダクトスラッグ
            （例: "pan-os" = Palo Alto PAN-OS。一覧は https://endoflife.date/ 参照）
        timeout: リクエストタイムアウト秒数

    Returns:
        成功時: [{"release_cycle": "12.2", "release_date": "2026-07-30",
                  "eol": "2028-08-28" または None（現役でEOL未定）,
                  "is_eol": bool（今日時点でEOL済みか）,
                  "latest": "12.2.2", "latest_release_date": "...", "link": "https://..."}, ...]
            release_date の新しい順（降順）で返す
        失敗時: {"error": "エラーメッセージ"}
    """
    url = f"{ENDOFLIFE_RAW_BASE}/{product_slug}.md"

    try:
        response = requests.get(url, timeout=timeout)
        response.raise_for_status()
        raw = response.text
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return {"error": f"'{product_slug}' が見つかりません（例: Cisco IOS XE は 'cisco-ios-xe'）。"
                              "正しいスラッグは https://endoflife.date/ で確認してください。"}
        return {"error": str(e)}
    except Exception as e:
        return {"error": str(e)}

    parts = raw.split("---", 2)
    if len(parts) < 3:
        return {"error": f"'{product_slug}' の YAML frontmatter が見つかりませんでした"}

    try:
        data = yaml.safe_load(parts[1])
    except Exception as e:
        return {"error": f"YAML 解析エラー: {e}"}

    if not data or "releases" not in data:
        return {"error": f"'{product_slug}' の releases データが見つかりませんでした"}

    today = datetime.now().date()
    results = []

    for r in data["releases"]:
        eol_str = _yaml_value_to_str(r.get("eol"))
        is_eol = False
        if eol_str:
            try:
                is_eol = _date.fromisoformat(eol_str) <= today
            except ValueError:
                is_eol = False

        results.append({
            "release_cycle": str(r.get("releaseCycle", "")),
            "release_label": r.get("releaseLabel"),
            "release_date": _yaml_value_to_str(r.get("releaseDate")),
            "eol": eol_str,
            "is_eol": is_eol,
            "latest": r.get("latest"),
            "latest_release_date": _yaml_value_to_str(r.get("latestReleaseDate")),
            "link": r.get("link"),
        })

    results.sort(key=lambda r: r["release_date"] or "", reverse=True)
    return results


# ==================== Cisco 公式 EOL/EOS 通知の貼り付け解析 ====================
# endoflife.date の Cisco 製品データは実測ではなく「リリース日 + 固定オフセット」の
# 推定式であることがあり、Cisco 公式のEOL通知（例: IOS XE 17.17 の Last Date of
# Support が実際には2029-01-30なのに、endoflife.date 側は2026-03-31という推定式の
# 値になっていた）と大きくずれることが確認されている。Cisco公式のEOL/EOS通知ページ
# （"End-of-life milestones" の表）は自動取得できないため、貼り付けたテキストから
# マイルストーンと日付を抽出する。

_CISCO_EOL_DATE_RE = re.compile(
    r'(?:January|February|March|April|May|June|July|August|September|October|November|December)'
    r'\s+\d{1,2},\s*\d{4}'
)

# (内部キー, 表示名（日本語）, ラベルを検出する正規表現)
_CISCO_EOL_MILESTONE_PATTERNS = [
    ("announcement", "EOL発表日", r'End-of-Life Announcement Date'),
    ("end_of_sale", "販売終了日(EOS)", r'End-of-Sale Date'),
    ("last_ship", "最終出荷日", r'Last Ship Date'),
    ("end_of_sw_maintenance", "SWメンテナンスリリース終了日", r'End of SW Maintenance Releases Date'),
    ("end_of_security_support", "脆弱性/セキュリティサポート終了日", r'End of Vulnerability/Security Support'),
    ("end_of_service_contract_renewal", "サービス契約更新終了日", r'End of Service Contract Renewal'),
    ("last_date_of_support", "サポート終了日（最終・実質的なEOL）", r'Last Date of Support'),
]


def parse_cisco_eol_milestones(raw_text):
    """
    Cisco公式のEOL/EOS通知ページ（"End-of-life milestones" の表）からコピーした
    テキストを解析し、マイルストーン名と日付のペアを抽出する。

    "Last Date of Support"（サポート終了日）が実質的な最終EOL日にあたる。
    endoflife.date 等の推定値より、こちらの方が正確な公式情報である点に注意。

    Args:
        raw_text: Cisco公式ページからコピーした生テキスト

    Returns:
        [{"milestone": "サポート終了日（最終・実質的なEOL）", "date": "January 30, 2029"}, ...]
        （表示順は _CISCO_EOL_MILESTONE_PATTERNS の並び順）
        該当するマイルストーンが1つも見つからなければ空リストを返す
    """
    if not raw_text or not raw_text.strip():
        return []

    rows = []
    for key, label_ja, label_pattern in _CISCO_EOL_MILESTONE_PATTERNS:
        m = re.search(label_pattern, raw_text, re.IGNORECASE)
        if not m:
            continue
        tail = raw_text[m.end():m.end() + 1000]
        date_match = _CISCO_EOL_DATE_RE.search(tail)
        if date_match:
            rows.append({"milestone": label_ja, "date": date_match.group(0)})

    return rows


# NX-OS は IOS XE と違い、バージョン専用ページではなく「NX-OS EoL Milestones」という
# 全メジャーリリース分をまとめた1つの表（NX-OS Major Release / EoSWM Date / EoVSS/LDoS）
# で公開されている。日付表記も "Nov 30 2023" のようにカンマ無しの短縮月名。
_CISCO_NXOS_RELEASE_RE = re.compile(r'\d+\.\d+\(x\)')
_CISCO_NXOS_DATE_RE = re.compile(
    r'(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s*\d{4}',
    re.IGNORECASE
)


def parse_cisco_nxos_eol_table(raw_text):
    """
    Cisco NX-OS ソフトウェアの「NX-OS EoL Milestones」表（全メジャーリリースをまとめた
    一覧表）からコピーしたテキストを解析する。IOS XEの「1バージョン=1ページ」形式とは
    異なり、こちらは "10.2(x)" のようなメジャーリリース番号ごとに
    EoSWM（ソフトウェアメンテナンス終了日）と EoVSS/LDoS（脆弱性サポート終了日/
    最終サポート終了日、2つの日付が "/" 区切りで書かれることがある）が並ぶ。

    Returns:
        [{"release": "10.2(x)", "eoswm": "Nov 30 2023",
          "eovss_ldos": "Feb 28 2025/Aug 31 2025"}, ...]
        該当するリリース行が1つも見つからなければ空リストを返す
    """
    if not raw_text or not raw_text.strip():
        return []

    matches = list(_CISCO_NXOS_RELEASE_RE.finditer(raw_text))
    rows = []
    for i, m in enumerate(matches):
        release = m.group(0)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else min(len(raw_text), start + 300)
        chunk = raw_text[start:end]
        dates = _CISCO_NXOS_DATE_RE.findall(chunk)
        if not dates:
            continue
        rows.append({
            "release": release,
            "eoswm": dates[0],
            "eovss_ldos": "/".join(dates[1:]),
        })

    return rows


# Cisco公式のEOL/EOS通知ページから貼り付けて確認済みの実データ。
# endoflife.date は Cisco 製品の EOL を推定式で計算しており不正確なことがあるため、
# 貼り付け解析で検証済みの値をここに蓄積し、OS名+バージョン入力だけで即座に参照できるようにする。
CISCO_EOL_KNOWN_DATA = {
    "cisco-ios-xe": {
        "17.14": {
            "milestones": [
                {"milestone": "EOL発表日", "date": "August 30, 2024"},
                {"milestone": "販売終了日(EOS)", "date": "August 30, 2024"},
                {"milestone": "最終出荷日", "date": "November 28, 2024"},
                {"milestone": "SWメンテナンスリリース終了日", "date": "August 30, 2025"},
                {"milestone": "脆弱性/セキュリティサポート終了日", "date": "August 30, 2025"},
                {"milestone": "サービス契約更新終了日", "date": "August 30, 2028"},
                {"milestone": "サポート終了日（最終・実質的なEOL）", "date": "August 30, 2028"},
            ],
            "note": None,
        },
        "17.15": {
            "milestones": [
                {"milestone": "EOL発表日", "date": "October 28, 2024"},
                {"milestone": "販売終了日(EOS)", "date": "October 28, 2024"},
                {"milestone": "最終出荷日", "date": "January 26, 2025"},
                {"milestone": "SWメンテナンスリリース終了日", "date": "October 28, 2025"},
                {"milestone": "脆弱性/セキュリティサポート終了日", "date": "October 28, 2025"},
                {"milestone": "サービス契約更新終了日", "date": "October 28, 2028"},
                {"milestone": "サポート終了日（最終・実質的なEOL）", "date": "October 28, 2028"},
            ],
            "note": "Cisco は 17.18 への移行を推奨（マイグレーション対象）。",
        },
        "17.16": {
            "milestones": [
                {"milestone": "EOL発表日", "date": "January 30, 2025"},
                {"milestone": "販売終了日(EOS)", "date": "January 30, 2025"},
                {"milestone": "最終出荷日", "date": "April 30, 2025"},
                {"milestone": "SWメンテナンスリリース終了日", "date": "January 30, 2026"},
                {"milestone": "脆弱性/セキュリティサポート終了日", "date": "January 30, 2026"},
                {"milestone": "サービス契約更新終了日", "date": "January 30, 2029"},
                {"milestone": "サポート終了日（最終・実質的なEOL）", "date": "January 30, 2029"},
            ],
            "note": None,
        },
        "17.17": {
            "milestones": [
                {"milestone": "EOL発表日", "date": "March 31, 2025"},
                {"milestone": "販売終了日(EOS)", "date": "March 31, 2025"},
                {"milestone": "最終出荷日", "date": "June 29, 2025"},
                {"milestone": "SWメンテナンスリリース終了日", "date": "March 31, 2026"},
                {"milestone": "脆弱性/セキュリティサポート終了日", "date": "March 31, 2026"},
                {"milestone": "サービス契約更新終了日", "date": "January 30, 2029"},
                {"milestone": "サポート終了日（最終・実質的なEOL）", "date": "January 30, 2029"},
            ],
            "note": None,
        },
    },
    "cisco-nx-os": {
        "10.2": {"eoswm": "Nov 30 2023", "eovss_ldos": "Nov 30 2025"},
        "10.3": {"eoswm": "May 31 2024", "eovss_ldos": "May 31 2026"},
        "10.4": {"eoswm": "Nov 30 2024", "eovss_ldos": "Nov 30 2026"},
        "10.5": {"eoswm": "May 31 2025", "eovss_ldos": "May 31 2027"},
        "10.6": {"eoswm": "Nov 30 2025", "eovss_ldos": "Nov 30 2027"},
        "10.7": {"eoswm": "May 31 2026", "eovss_ldos": "May 31 2028"},
    },
}


def _normalize_cisco_eol_version(version):
    """バージョン表記のゆらぎ（末尾の "(x)"、前後空白、大文字小文字）を吸収する。"""
    if not version:
        return ""
    v = version.strip().lower()
    v = re.sub(r'\(x\)\s*$', '', v)
    return v.strip()


def lookup_cisco_eol(os_family, version):
    """OS名(cisco-ios-xe / cisco-nx-os)とバージョンから、貼り付け解析で検証済みの
    EOLデータを直接返す。データが無ければ None を返す（呼び出し側で貼り付け解析への
    誘導メッセージを表示する）。"""
    if not os_family or not version:
        return None
    family_data = CISCO_EOL_KNOWN_DATA.get(os_family)
    if not family_data:
        return None
    key = _normalize_cisco_eol_version(version)
    for known_version, data in family_data.items():
        if _normalize_cisco_eol_version(known_version) == key:
            return {"os_family": os_family, "version": known_version, **data}
    return None


def _cisco_eol_version_matches(known_version, query):
    """
    query が known_version に一致する（完全一致、または上位系統としての前方一致）かを
    バージョン要素（ドット区切り）単位で判定する。

    例: query="17" は "17.14"/"17.15" 等すべてに一致するが、query="17.1" は
    "17.14" には一致しない（文字列としての前方一致だと "17.1" が "17.14" に
    誤って一致してしまうため、ドット区切りの要素単位で比較する）。
    """
    kv_parts = _normalize_cisco_eol_version(known_version).split(".")
    q_parts = _normalize_cisco_eol_version(query).split(".")
    if not q_parts or not q_parts[0]:
        return False
    if len(q_parts) > len(kv_parts):
        return False
    return kv_parts[:len(q_parts)] == q_parts


def lookup_cisco_eol_matches(os_family, version):
    """
    lookup_cisco_eol() の複数マッチ版。完全一致が無くても、"17" のようにバージョン
    系統の上位側だけを入力した場合、その系統に属する収録済みバージョン（例:
    17.14/17.15/17.16/17.17）を全て返す。1件もマッチしなければ空リストを返す。
    """
    if not os_family or not version:
        return []
    family_data = CISCO_EOL_KNOWN_DATA.get(os_family)
    if not family_data:
        return []
    return [
        {"os_family": os_family, "version": known_version, **data}
        for known_version, data in family_data.items()
        if _cisco_eol_version_matches(known_version, version)
    ]


# ==================== F5 BIG-IP バグ収集 ====================
#
# F5 BIG-IP 関連バグを、NVD（CVE/CVSSを集約する米国立脆弱性データベース）と、
# F5公式バグトラッカー（cdn.f5.com/product/bugtracker/ID<番号>.html、CVEに
# ならない一般的な既知の問題）の両方から収集する。
#
# バグトラッカーには https://cdn.f5.com/product/bugtracker/index.html に
# 全件一覧ページ（数千件のBug IDへのリンクを列挙した単純なHTML）があることが
# GitHub Actions経由の調査で判明した。fetch_f5_bug_tracker_index() でこの
# 一覧からBug ID全体を取得し、そのうち数値が大きい（＝新しく採番された）
# 上位 bugtracker_limit 件だけを実際に取得する。1件ずつ個別ページを取得する
# 方式は変わらないため、全件（数千件）を毎回取得するのはF5サーバーへの
# 負荷・収集ジョブの実行時間の両面で現実的でなく、上限を設けている。
# 一覧の取得自体に失敗した場合（開発環境からのブロック等）は、
# 従来通りKNOWN_TMM_BUG_IDS（本機能作成時点でTMM関連と確認できたBug IDの
# スナップショット）にフォールバックする。ユーザーが任意のBug IDを追加
# 指定することもできる。

KNOWN_TMM_BUG_IDS = [
    "1006509",  # TMM memory leak
    "993921",   # TMM SIGSEGV
    "1000973",  # Unanticipated restart of TMM due to heartbeat failure
    "912425",   # Modifying in-TMM monitor configuration may not take effect, or may result in a TMM crash
    "822245",   # Large number of in-TMM monitors results in some monitors being marked down
    "1319365",  # TMM may crash or return no result found when using contains external data group
]

F5_BUGTRACKER_URL = "https://cdn.f5.com/product/bugtracker/ID{bug_id}.html"
F5_BUG_LIST_URL = "https://cdn.f5.com/product/bugtracker/index.html"


def fetch_f5_bug_tracker_index(timeout=20):
    """
    F5公式バグトラッカーの全件一覧ページから、収録されている全Bug IDを取得する。
    このページには数千件のBug IDへのリンクが列挙されており、Web検索で偶然
    見つけた数件だけに限定されない、より広い範囲の収集が可能になる。

    Returns:
        Bug ID文字列のリスト。新しいものを優先する目安として、Bug ID数値が
        大きい順（F5では概ね新しいバグほど大きい番号が採番される）にソート
        済み。取得に失敗した場合や1件も見つからない場合は None。
    """
    try:
        response = requests.get(F5_BUG_LIST_URL, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
    except Exception:
        return None
    ids = re.findall(r'ID(\d+)\.html', response.text)
    if not ids:
        return None
    return sorted(set(ids), key=int, reverse=True)

# BIG-IPのバージョン表記（例: 17.1.2, 16.1.0, 15.1.4.1）を抽出する正規表現。
# メジャーバージョンは実在するリリース系統（12〜17番台）に絞り、日付や
# 無関係な数字の羅列を誤って拾わないようにする
_BIGIP_VERSION_RE = re.compile(r'\b(1[2-7]\.\d+(?:\.\d+){0,2})\b')

# F5バグトラッカーのページ本文から日付らしき文字列を拾うための正規表現。
# ラベル名（"Opened:" 等）が不明なため、英語の月名を含む日付表記を
# 汎用的に検出する（例: "January 15, 2025", "Jan 15 2025"）
_DATE_TEXT_RE = re.compile(
    r'\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|'
    r'Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+'
    r'\d{1,2},?\s+\d{4}\b'
)


def _extract_bigip_versions(text):
    """本文中からBIG-IPのバージョンらしき文字列を抽出し、重複を除いて返す"""
    if not text:
        return []
    seen = []
    for v in _BIGIP_VERSION_RE.findall(text):
        if v not in seen:
            seen.append(v)
    return seen


def _extract_first_date(text):
    """本文中から最初に見つかった日付らしき文字列を ISO 8601 (YYYY-MM-DD) に変換する。
    見つからない/パースできない場合は None を返す。"""
    if not text:
        return None
    m = _DATE_TEXT_RE.search(text)
    if not m:
        return None
    try:
        return _date_parser.parse(m.group(0)).date().isoformat()
    except Exception:
        return None


_BUG_ID_ONLY_RE = re.compile(r'^Bug ID\s*\d+\s*$', re.IGNORECASE)


def _clean_f5_bug_title(raw):
    """
    "Bug ID <番号>[: <見出し>][ - F5]" 形式の文字列から見出し部分だけを取り出す。
    見出し部分が無く "Bug ID <番号>" だけの場合は、見出しが取得できなかったものと
    みなして空文字列を返す（呼び出し側で他の候補ソースを試すため）。
    """
    if not raw:
        return ""
    title = unescape(re.sub(r'\s+', ' ', raw)).strip()
    title = re.sub(r'^Bug ID\s*\d+\s*:\s*', '', title, flags=re.IGNORECASE)
    title = re.sub(r'\s*[-|]\s*F5\s*$', '', title, flags=re.IGNORECASE)
    title = title.strip()
    if not title or _BUG_ID_ONLY_RE.match(title):
        return ""
    return title


def _f5_meta_content(html, name):
    """
    F5バグトラッカーページの <meta name="..." content="..."> の値を取り出す。
    見つからなければ None。
    """
    m = re.search(
        rf'<meta\s+name=["\']{re.escape(name)}["\']\s+content=["\'](.*?)["\']',
        html, re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return None
    return unescape(m.group(1)).strip()


def _f5_meta_content_all(html, name):
    """
    _f5_meta_content() と同様だが、同じ name の <meta> タグが複数存在する場合
    （例: <meta name="product" content="..."> がBIG-IP/BIG-IP TMOS/BIG-IP vCMP
    のように製品ごとに複数出現する）すべての値を重複除去して返す。
    """
    matches = re.findall(
        rf'<meta\s+name=["\']{re.escape(name)}["\']\s+content=["\'](.*?)["\']',
        html, re.IGNORECASE | re.DOTALL,
    )
    seen = []
    for v in matches:
        v = unescape(v).strip()
        if v and v not in seen:
            seen.append(v)
    return seen


def fetch_f5_bug_page(bug_id, timeout=15):
    """
    F5公式バグトラッカーの個別ページ（ID<bug_id>.html）を取得し、
    Bug ID・見出し（英語）・本文・対象OS（バージョン）候補・日付候補を抽出する。

    実際のページのHTMLをGitHub Actions経由で確認したところ、サーバ側で
    完全にレンダリングされた静的HTMLであり（JavaScriptでの描画ではない）、
    以下のメタタグに構造化データが入っていることが分かった:
      - <meta name="title" content="<見出し>">（<title>タグ自体は
        "Bug ID <番号>" のプレースホルダのみで見出しは入っていない）
      - <meta name="product_known_affected_versions" content="v1, v2, ...">
      - <meta name="original_date" content="YYYY-MM-DD HH:MM:SS">（Opened日時。
        本文中の最初の日付らしき文字列を拾う方式だと "Last Modified" 等の
        別の日付を誤って拾ってしまうため、こちらを優先する）
    本文の <h2 class="bug-title">Bug ID <番号>: <見出し></h2> をフォールバックに
    使う。どちらのメタタグも取得できない場合は、従来通り本文全体からの
    正規表現抽出にフォールバックする（サイト構造が将来変わった場合の保険）。

    Returns:
        {"bug_id": str, "headline_en": str, "versions": [...], "url": str,
         "date": str または None, "body_text": str}
        失敗時は {"bug_id": str, "url": str, "error": str}
    """
    url = F5_BUGTRACKER_URL.format(bug_id=bug_id)
    try:
        response = requests.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
    except Exception as e:
        return {"bug_id": bug_id, "url": url, "error": str(e)}

    html = response.text

    headline_en = _f5_meta_content(html, "title") or ""
    if not headline_en:
        h2_match = re.search(
            r'<h2[^>]+class=["\']bug-title["\'][^>]*>(.*?)</h2>', html, re.IGNORECASE | re.DOTALL
        )
        if h2_match:
            h2_text = re.sub(r'<[^>]+>', ' ', h2_match.group(1))
            headline_en = _clean_f5_bug_title(h2_text)

    versions_raw = _f5_meta_content(html, "product_known_affected_versions")
    versions = (
        [v.strip() for v in versions_raw.split(",") if v.strip()] if versions_raw else None
    )

    original_date = _f5_meta_content(html, "original_date")
    bug_date = original_date.split(" ")[0] if original_date else None

    # 対象製品（<meta name="product" content="..."> は製品ごとに複数出現する。
    # 例: "BIG-IP", "BIG-IP TMOS", "BIG-IP vCMP" や、BIG-IP以外の製品
    # （例: "BIG-IP Next (BNK)"）の場合もある。取得できなければ
    # product_family（単一値）にフォールバックする）
    products = _f5_meta_content_all(html, "product")
    if not products:
        product_family = _f5_meta_content(html, "product_family")
        products = [product_family] if product_family else []
    product = ", ".join(products) if products else None

    # HTMLタグを大まかに除去して本文テキストを取り出す（メタタグが無かった場合の
    # フォールバック抽出、および将来的なデバッグ用に保持しておく）
    body_text = re.sub(r'<script.*?</script>', ' ', html, flags=re.DOTALL | re.IGNORECASE)
    body_text = re.sub(r'<style.*?</style>', ' ', body_text, flags=re.DOTALL | re.IGNORECASE)
    body_text = re.sub(r'<[^>]+>', ' ', body_text)
    body_text = re.sub(r'\s+', ' ', body_text).strip()

    if versions is None:
        versions = _extract_bigip_versions(body_text)
    if bug_date is None:
        bug_date = _extract_first_date(body_text)

    return {
        "bug_id": bug_id,
        "headline_en": headline_en or (
            "(見出しを取得できませんでした。参考リンクから直接ご確認ください)"
        ),
        "versions": versions,
        "product": product,
        "url": url,
        "date": bug_date,
        "body_text": body_text,
    }


def collect_f5_bugtracker_rows(bug_ids, translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                                groq_api_key=None, open_router_api_key=None, delay=0.5):
    """
    複数のBug IDを取得し、翻訳もあわせて共通の行フォーマットのリストにする。
    F5への連続アクセスで負荷をかけすぎないよう、1件ごとに short delay を入れる。
    """
    rows = []
    total = len(bug_ids)
    for i, bug_id in enumerate(bug_ids, 1):
        result = fetch_f5_bug_page(bug_id)

        if "error" in result:
            rows.append({
                "source": "F5 Bug Tracker",
                "id": f"ID{bug_id}",
                "headline_en": "(取得失敗)",
                "headline_ja": "",
                "versions": "",
                "product": None,
                "url": F5_BUGTRACKER_URL.format(bug_id=bug_id),
                "date": None,
            })
        else:
            headline_ja = ""
            if translate_engine:
                headline_ja = translate_headline(
                    result["headline_en"], engine=translate_engine,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
                )
            rows.append({
                "source": "F5 Bug Tracker",
                "id": f"ID{result['bug_id']}",
                "headline_en": result["headline_en"],
                "headline_ja": headline_ja,
                "versions": ", ".join(result["versions"]) if result["versions"] else "(本文から検出できず)",
                "product": result.get("product"),
                "url": result["url"],
                "date": result["date"],
            })

        if i < total:
            time.sleep(delay)

    return rows


# CVSSスコア（例: "8.1"）のような2要素の小数と誤認識しないよう、3要素
# （X.Y.Z）のバージョン表記のみを対象にする汎用バージョン抽出正規表現。
# F5 BIG-IP以外（Palo Alto PAN-OS、FortiGate FortiOS等）で使う
_GENERIC_VERSION_RE = re.compile(r'\b(\d{1,2}\.\d+\.\d+)\b')


def _extract_generic_versions(text):
    """本文中から X.Y.Z 形式のバージョンらしき文字列を抽出する（重複除去）"""
    if not text:
        return []
    seen = []
    for v in _GENERIC_VERSION_RE.findall(text):
        if v not in seen:
            seen.append(v)
    return seen


# NX-OS のバージョンは "9.3(10)" "10.4(3)F" "7.0(3)I7(9)" のように括弧付きで、
# 汎用の X.Y.Z 抽出では拾えないため専用の正規表現で抽出する
_NXOS_VERSION_RE = re.compile(r'\b(\d{1,2}\.\d{1,2}\(\d+[a-z]?\)(?:[A-Z]\d*(?:\(\d+[a-z]?\))?)?)')


def _extract_nxos_versions(text):
    """本文中から NX-OS 形式のバージョンを抽出する（重複除去）。無ければ X.Y.Z 形式も拾う"""
    if not text:
        return []
    found = list(dict.fromkeys(_NXOS_VERSION_RE.findall(text)))
    return found or _extract_generic_versions(text)


# Ciscoの脆弱性説明文には個別バージョンが書かれないことが多いため、少なくとも
# どのOS系統（IOS XE / NX-OS 等）の脆弱性かを本文から判定して表示する
_CISCO_OS_FAMILY_PATTERNS = (
    ("IOS XE", re.compile(r"\bIOS[ -]XE\b", re.I)),
    ("NX-OS", re.compile(r"\bNX-?OS\b", re.I)),
    ("IOS XR", re.compile(r"\bIOS[ -]XR\b", re.I)),
    ("IOS", re.compile(r"\bIOS\b(?![ -]X[ER])")),
    # NX-OSと明記されず「Cisco Nexus 9000 Series Switches」のように機種名だけが
    # 書かれている脆弱性もあるため、その場合は「Nexus」と表示する
    ("Nexus", re.compile(r"\bNexus\b", re.I)),
)


def detect_cisco_os_families(text):
    """本文に現れる Cisco のOS系統を "IOS XE, NX-OS" のような文字列で返す。無ければ None"""
    if not text:
        return None
    found = [name for name, pattern in _CISCO_OS_FAMILY_PATTERNS if pattern.search(text)]
    if "NX-OS" in found and "Nexus" in found:
        found.remove("Nexus")
    return ", ".join(found) or None


# ==================== CISA KEV / FIRST EPSS（優先度判断の補助情報） ====================
#
# CVSSだけでは「本当に急ぐべきか」が分からないため、実際に悪用が確認された
# 既知の脆弱性カタログ（CISA KEV）と、悪用予測確率スコア（FIRST EPSS）を
# 合わせて表示する。どちらも取得に失敗しても致命的にせず、判定不可（None）
# として扱う（F5/NVDへの通信がブロックされる開発環境でも動作を止めないため）。

CISA_KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
FIRST_EPSS_API = "https://api.first.org/data/v1/epss"

_kev_cache = {"ids": None}


def fetch_cisa_kev_ids(timeout=15, force_refresh=False):
    """
    CISA KEV（Known Exploited Vulnerabilities）カタログから、実際に悪用が
    確認されているCVE IDの集合を取得する。プロセス内で一度取得した結果は
    キャッシュして使い回す。

    Returns:
        成功時: {"CVE-xxxx-xxxxx", ...} という set
        失敗時: None（KEV判定不可を意味する。False（KEV入りでない）とは区別する）
    """
    if not force_refresh and _kev_cache["ids"] is not None:
        return _kev_cache["ids"]
    try:
        response = requests.get(CISA_KEV_URL, timeout=timeout)
        response.raise_for_status()
        data = response.json()
        ids = {v["cveID"] for v in data.get("vulnerabilities", []) if v.get("cveID")}
    except Exception:
        return None
    _kev_cache["ids"] = ids
    return ids


def fetch_epss_scores(cve_ids, timeout=15, batch_size=100):
    """
    FIRST EPSS API から、各CVEの悪用予測確率（EPSSスコア、0〜1）を取得する。
    まとめて問い合わせできるよう batch_size 件ずつに分割してリクエストする。

    Returns:
        {cve_id: score(float)} の辞書。取得できなかったCVEは含まれない
        （呼び出し側は .get(cve_id) が None なら「判定不可」として扱う）。
    """
    scores = {}
    ids = [c for c in dict.fromkeys(cve_ids) if c]
    for i in range(0, len(ids), batch_size):
        batch = ids[i:i + batch_size]
        try:
            response = requests.get(
                FIRST_EPSS_API, params={"cve": ",".join(batch)}, timeout=timeout
            )
            response.raise_for_status()
            data = response.json()
        except Exception:
            continue
        for item in data.get("data", []):
            try:
                scores[item["cve"]] = float(item["epss"])
            except (KeyError, ValueError, TypeError):
                continue
    return scores


def _split_or_terms(keyword):
    """
    キーワードをOR検索の単位（語）に分解する。ダブルクォートで囲んだ部分は
    「Palo Alto」のような複合名として1つの語（単語同士はNVD側でAND扱い）に
    まとめ、それ以外はスペース区切りで個別の語にする。
    例: '"Palo Alto" PAN-OS' -> ['Palo Alto', 'PAN-OS']
    """
    try:
        terms = shlex.split(keyword)
    except ValueError:
        # 引用符の閉じ忘れ等、shlexで解釈できない場合は単純な空白区切りにフォールバックする
        terms = keyword.split()
    return [t for t in terms if t]


def _fetch_nvd_results_or(keyword, fetch_limit, api_key, target_version, timeout=60):
    """
    キーワードを複数語に分解し（_split_or_terms 参照）、語ごとに個別にNVDへ
    問い合わせて和集合（OR、CVE ID重複除去）にする。1語だけの場合は通常どおり
    1回の問い合わせで済ます。

    NVDの keywordSearch はスペース区切りの複数語を渡すとAND（すべての語を含むものだけ）
    になる仕様のため、「Fortinet FortiOS」のように片方の単語しか説明文に無いCVEを
    取りこぼさないよう、ここではOR（いずれかの語を含む）に広げている。
    ただし「Palo Alto」のように2語で1つの固有名詞になっているものをそのまま
    バラバラに分けてしまうと「Palo」「Alto」単体という無意味に広い検索語に
    なってしまうため、ダブルクォートで囲んだ部分は1つの語として扱う。

    ダブルクォートで囲んだ語（"Catalyst 9300" 等）自体が複数単語からなる
    フレーズの場合は、NVDの keywordExactMatch を付与し語順通りの完全一致に
    絞り込む。通常のAND検索のままだと「Catalyst」と「9300」が別々の文脈
    （例: Nexus 9300関連の脆弱性の説明文中にたまたまCatalystも登場する等）
    で登場するだけの無関係なCVEまで拾ってしまうため。

    fetch_limit は NVD の resultsPerPage にそのまま渡る値で、ここで1回に
    取得する件数の上限になる（ページネーションはしない）。NVDは日付降順で
    結果を返す保証が無いため、totalResults が fetch_limit を超える語
    （例: 「IOS XE」で総ヒット数585件に対しfetch_limit=300だった場合）では、
    実際には最新のCVEが1件も取得できず古い順の断片だけが返ってくることが
    あった。これを避けるため fetch_limit は既定でNVD側の上限である2000
    （resultsPerPageの最大値）まで引き上げている。件数が多い分、応答が
    遅くなることがあるため、既定より長めのタイムアウトを使う。また、複数語の
    うち一部だけがタイムアウト等で失敗しても、他の語で取得できていればその
    結果を返す（全ての語が失敗した場合のみエラーにする）。1語だけ失敗して
    検索全体が失敗扱いになるのを避けるため。
    """
    terms = _split_or_terms(keyword)
    if len(terms) <= 1:
        # ダブルクォートで囲んだだけの単一フレーズ（例: '"Catalyst 9300"'）の場合、
        # クォート文字を含んだ元の keyword をそのままNVDに渡すと、クォート文字も
        # 検索対象に含まれてしまい実際には一致しなくなる（0件になる）。
        # 必ずクォートを除去済みの terms[0] を使う
        term0 = terms[0] if terms else keyword
        return search_cve_by_keyword(
            term0, results_limit=fetch_limit, api_key=api_key, target_version=target_version, timeout=timeout,
            exact_match=" " in term0,
        )

    merged = {}
    errors = []
    for i, term in enumerate(terms):
        if i > 0:
            # 間隔を空けずに連続でNVDへ問い合わせると、NVD側が静かに
            # スロットリングすることがある（search_cve_by_keyword内の
            # リトライで検知・救済しているが、そもそも起きにくくする）
            time.sleep(1)
        result = search_cve_by_keyword(
            term, results_limit=fetch_limit, api_key=api_key, target_version=target_version, timeout=timeout,
            exact_match=" " in term,
        )
        if isinstance(result, dict) and "error" in result:
            errors.append(f'"{term}": {result["error"]}')
            continue
        for r in result:
            merged[r["cve_id"]] = r

    if not merged and errors:
        return {"error": "; ".join(errors)}
    return list(merged.values())


def collect_nvd_vendor_rows(keyword, version_extractor=_extract_generic_versions,
                             translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                             groq_api_key=None, open_router_api_key=None,
                             api_key=None, results_limit=20, target_version=None, fetch_limit=2000,
                             include_kev_epss=True):
    """
    NVD（CVE/CVSSを集約する米国立脆弱性データベース）をキーワード検索し、
    このモジュール共通の行フォーマットに変換する。

    NVD のキーワード検索は日付降順で結果を返すとは限らない（古い順・ID順など）ため、
    まず fetch_limit 件を未翻訳のまま取得し、published 日付が新しい順に並べ替えてから
    実際に表示する results_limit 件だけを切り出す。翻訳は、この切り出し後の件数分
    だけ行うことで、後で捨てられる古い行への無駄な翻訳API呼び出しを避ける。
    キーワードにスペースが含まれる場合は単語ごとのOR検索になる
    （_fetch_nvd_results_or 参照。NVD本来のAND仕様より広く拾う）。
    version_extractor を差し替えることで、ベンダーごとのバージョン表記の
    抽出方法を変えられる（既定は汎用の X.Y.Z 抽出）。
    """
    results = _fetch_nvd_results_or(keyword, fetch_limit, api_key, target_version)

    if isinstance(results, dict) and "error" in results:
        return {"error": results["error"]}

    results.sort(key=lambda r: r.get("published") or "", reverse=True)
    results = results[:results_limit]

    if translate_engine:
        for i, r in enumerate(results):
            if i > 0:
                # 間隔を空けずに大量の翻訳リクエストを連投すると、Groq等の
                # 無料枠APIがレート制限にかかり、そこから先が軒並み未翻訳の
                # ままになることがあるため、呼び出しごとに短い間隔を空ける
                time.sleep(0.3)
            r["description_ja"] = translate_headline(
                r["description_en"], engine=translate_engine,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
            )

    if target_version:
        affected_rank = {True: 0, None: 1, False: 2}
        results.sort(key=lambda r: (affected_rank[r["affected"]], -(r["cvss_score"] or 0)))

    kev_ids = fetch_cisa_kev_ids() if include_kev_epss else None
    epss_scores = fetch_epss_scores([r["cve_id"] for r in results]) if include_kev_epss and results else {}

    rows = []
    for r in results:
        versions = version_extractor(r["description_en"])
        row = {
            "source": f"NVD (CVSS {r['cvss_score'] if r['cvss_score'] is not None else '-'})",
            "id": r["cve_id"],
            "headline_en": r["description_en"],
            "headline_ja": r.get("description_ja", "") if translate_engine else "",
            "versions": ", ".join(versions) if versions else "(本文から検出できず)",
            "url": r["url"],
            "date": r["published"][:10] if r.get("published") else None,
            # CVSSスコア（数値、無ければNone）。sort_bug_rows_by_date_desc の
            # 同日内ソートで使う
            "cvss": r["cvss_score"],
            # KEV: True=CISA KEV入り（実際に悪用確認済み） / False=KEV入りでない / None=判定不可（取得失敗）
            "kev": (r["cve_id"] in kev_ids) if kev_ids is not None else None,
            # EPSS: 悪用予測確率（0〜1）。取得できなければ None
            "epss": epss_scores.get(r["cve_id"]),
        }
        if target_version:
            row["source"] += f" / {r.get('affected_ja', '判定不可')}"
        rows.append(row)

    return rows


def collect_nvd_tmm_rows(keyword, translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                          groq_api_key=None, open_router_api_key=None,
                          api_key=None, results_limit=20, target_version=None, fetch_limit=2000,
                          include_kev_epss=True):
    """collect_nvd_vendor_rows() のF5 BIG-IP専用版（バージョン抽出にBIG-IP形式を使う）"""
    return collect_nvd_vendor_rows(
        keyword, version_extractor=_extract_bigip_versions,
        translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
        groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
        api_key=api_key, results_limit=results_limit, target_version=target_version, fetch_limit=fetch_limit,
        include_kev_epss=include_kev_epss,
    )


# ==================== CVE List V5（NVDに繋がらない時の予備データ源） ====================
#
# NVD（services.nvd.nist.gov）は応答タイムアウトで日次収集が失敗することがある。
# CVE公式のcvelistV5リポジトリは、その日に公開・更新されたCVEレコード一式を
# 日次リリースのzip（1日分で数MB・2千件程度）として公開しているため、NVDの
# 取得に失敗した場合は、前回収集以降の差分をここから補う。CNA（Cisco/F5/
# Palo Alto/Fortinet自身）が登録したCVSSや影響バージョンも含まれている。
CVELIST_DELTA_ZIP_URL = (
    "https://github.com/CVEProject/cvelistV5/releases/download/"
    "cve_{date}_at_end_of_day/{date}_delta_CVEs_at_end_of_day.zip"
)


def fetch_cvelist_daily_records(date_str, timeout=120):
    """cvelistV5の指定日（YYYY-MM-DD、UTC）の差分zipを取得し、CVEレコードのリストを返す。
    失敗時は {"error": ...} を返す（まだ公開されていない当日分など）。"""
    try:
        response = requests.get(CVELIST_DELTA_ZIP_URL.format(date=date_str), timeout=timeout)
        response.raise_for_status()
        archive = zipfile.ZipFile(io.BytesIO(response.content))
    except Exception as e:
        return {"error": str(e)}
    records = []
    for name in archive.namelist():
        if not name.endswith(".json"):
            continue
        try:
            records.append(json.loads(archive.read(name)))
        except ValueError:
            continue
    return records


def _cvelist_cvss(record):
    """CNA→ADP（CISA等）の順に、CVSS v3.1 / v3.0 / v4.0 の基本値を探す"""
    containers = record.get("containers", {})
    for container in [containers.get("cna", {})] + containers.get("adp", []):
        for metric in container.get("metrics", []):
            for key in ("cvssV3_1", "cvssV3_0", "cvssV4_0"):
                score = (metric.get(key) or {}).get("baseScore")
                if isinstance(score, (int, float)):
                    return float(score)
    return None


def cvelist_records_to_rows(records, keyword, version_extractor=_extract_generic_versions):
    """
    cvelistV5のCVEレコードから、NVD検索と同じキーワード指定（スペース区切りの
    OR、ダブルクォートで複合語）に一致する公開済みレコードを、NVD由来と同じ
    行フォーマットに変換する。一致判定は英語の説明文と affected の
    vendor/product に対する大文字小文字を区別しない部分一致。
    """
    terms = [(quoted or word).lower() for quoted, word in re.findall(r'"([^"]+)"|(\S+)', keyword or "")]
    rows = []
    for record in records:
        meta = record.get("cveMetadata", {})
        if meta.get("state") != "PUBLISHED":
            continue
        cna = record.get("containers", {}).get("cna", {})
        description = next(
            (d.get("value", "") for d in cna.get("descriptions", []) if d.get("lang", "").startswith("en")),
            "",
        )
        products = " ".join(
            f"{a.get('vendor', '')} {a.get('product', '')}" for a in cna.get("affected", [])
        )
        haystack = f"{description} {products}".lower()
        if not description or not any(t in haystack for t in terms):
            continue
        cve_id = meta.get("cveId")
        references = cna.get("references", [])
        cvss = _cvelist_cvss(record)
        versions = version_extractor(description)
        rows.append({
            "source": f"CVE List (CVSS {cvss if cvss is not None else '-'})",
            "id": cve_id,
            "headline_en": description,
            "headline_ja": "",
            "versions": ", ".join(versions) if versions else "(本文から検出できず)",
            "url": references[0]["url"] if references else f"https://www.cve.org/CVERecord?id={cve_id}",
            "date": (meta.get("datePublished") or "")[:10] or None,
            "cvss": cvss,
            "kev": None,
            "epss": None,
        })
    return rows


def search_vendor_bugs(nvd_keyword, version_extractor=_extract_generic_versions,
                        translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                        groq_api_key=None, open_router_api_key=None,
                        nvd_api_key=None, target_version=None, results_limit=20, fetch_limit=2000,
                        include_kev_epss=True):
    """
    汎用のベンダーバグ収集（NVDのみ）。Palo Alto / FortiGate 等、F5のような
    個別バグIDページの公開トラッカーが確認できていないベンダー向け。
    見出し・対象OS（バージョン）を新しい順（日付降順、不明なものは末尾）に
    ソートして返す。NVD検索でエラーが発生した場合は {"error": ...} を返す。
    """
    rows = collect_nvd_vendor_rows(
        nvd_keyword, version_extractor=version_extractor,
        translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
        groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
        api_key=nvd_api_key, results_limit=results_limit, target_version=target_version, fetch_limit=fetch_limit,
        include_kev_epss=include_kev_epss,
    )
    if isinstance(rows, dict) and "error" in rows:
        return rows
    return sort_bug_rows_by_date_desc(rows)


# ==================== Cisco PSIRT openVuln API ====================
#
# NVDへの登録はCisco公式のセキュリティアドバイザリ公開より遅れることがあり、
# また「Catalyst 9300」のような具体的な製品名はNVDのCVE本文にほとんど
# 登場しないため、NVDのキーワード検索だけでは拾いきれないことがある。
# Cisco PSIRT openVuln API（Cisco公式のセキュリティアドバイザリAPI）を使うと、
# OS種別+バージョン（例: IOS XE 17.12.4）や製品名で直接アドバイザリを検索でき、
# NVD検索の弱点を補える。
#
# 利用にはCisco API Console（https://apiconsole.cisco.com/）でアプリを登録し、
# Client ID / Client Secret を取得する必要がある（無料）。未設定の場合は
# この節の関数は空リストを返すか静かにスキップし、NVD検索結果のみで
# 従来通り動作する。
CISCO_PSIRT_TOKEN_URL = "https://id.cisco.com/oauth2/default/v1/token"
CISCO_PSIRT_API_BASE = "https://apix.cisco.com/security/advisories/v2"

_cisco_psirt_token_cache = {"token": None, "expires_at": 0}


def _get_cisco_psirt_token(client_id, client_secret, timeout=15):
    """
    OAuth2 client_credentials フローでアクセストークンを取得する。
    トークンは1時間有効なため、期限切れ間近になるまでプロセス内でキャッシュして
    再利用する（アドバイザリを複数回問い合わせるたびに毎回トークン取得しない）。
    """
    now = time.time()
    if _cisco_psirt_token_cache["token"] and _cisco_psirt_token_cache["expires_at"] > now + 30:
        return _cisco_psirt_token_cache["token"]
    try:
        response = requests.post(
            CISCO_PSIRT_TOKEN_URL,
            data={"client_id": client_id, "client_secret": client_secret, "grant_type": "client_credentials"},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
    except Exception:
        return None
    token = data.get("access_token")
    if token:
        _cisco_psirt_token_cache["token"] = token
        _cisco_psirt_token_cache["expires_at"] = now + data.get("expires_in", 3599)
    return token


def _fetch_cisco_psirt_advisories(path_and_query, client_id, client_secret, timeout=20):
    """CISCO_PSIRT_API_BASE 配下のエンドポイントを叩き、advisories配列を返す。
    APIキー未設定・トークン取得失敗・通信エラー時は {"error": ...} を返す。"""
    if not client_id or not client_secret:
        return {"error": "Cisco PSIRT APIキー（Client ID/Secret）が設定されていません"}
    token = _get_cisco_psirt_token(client_id, client_secret, timeout=timeout)
    if not token:
        return {"error": "Cisco PSIRT APIのアクセストークン取得に失敗しました"}
    try:
        response = requests.get(
            f"{CISCO_PSIRT_API_BASE}/{path_and_query}",
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
    except Exception as e:
        return {"error": str(e)}
    return data.get("advisories", [])


def fetch_cisco_psirt_by_os_version(os_type, version, client_id, client_secret, timeout=20):
    """OS種別（例: 'iosxe'）とバージョンで、影響するアドバイザリ一覧を取得する。"""
    return _fetch_cisco_psirt_advisories(
        f"OSType/{os_type}?version={quote(version)}", client_id, client_secret, timeout=timeout,
    )


def fetch_cisco_psirt_by_product(product, client_id, client_secret, timeout=20):
    """製品名（例: 'Cisco Catalyst 9300'）でアドバイザリ一覧を取得する。"""
    return _fetch_cisco_psirt_advisories(
        f"product?product={quote(product)}", client_id, client_secret, timeout=timeout,
    )


def _psirt_advisory_to_row(advisory):
    """
    Cisco PSIRT openVuln APIのアドバイザリ1件を、このモジュール共通の行フォーマット
    に変換する。フィールド名はCisco公式ドキュメント記載の代表的なもの
    （advisoryId, advisoryTitle, firstPublished, cvssBaseScore, publicationUrl,
    firstFixed, cves）を想定しているが、実際のAPIレスポンスと差異があり得るため、
    存在しないキーは安全に空/Noneへフォールバックする。
    """
    cve_ids = advisory.get("cves") or []
    cvss = advisory.get("cvssBaseScore")
    try:
        cvss = float(cvss) if cvss not in (None, "") else None
    except (TypeError, ValueError):
        cvss = None
    return {
        "source": f"Cisco PSIRT (CVSS {cvss if cvss is not None else '-'})",
        "id": (cve_ids[0] if cve_ids else advisory.get("advisoryId")) or "-",
        "headline_en": _reorder_cisco_hardening_headline(
            unescape(advisory.get("advisoryTitle") or advisory.get("summary") or "")
        ),
        "headline_ja": "",
        "versions": ", ".join(advisory.get("firstFixed") or []) or "(不明)",
        "url": advisory.get("publicationUrl", ""),
        "date": (advisory.get("firstPublished") or "")[:10] or None,
        "cvss": cvss,
        "kev": None,
        "epss": None,
        "_psirt_cve_ids": cve_ids,
    }


def collect_cisco_psirt_rows(os_type=None, product=None, version=None, client_id=None, client_secret=None,
                              translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                              groq_api_key=None, open_router_api_key=None, include_kev_epss=True,
                              results_limit=None):
    """
    Cisco PSIRT openVuln APIからアドバイザリを取得し、このモジュール共通の行
    フォーマットのリストに変換する。os_type+version（OS種別+バージョン指定）を
    優先し、無ければproduct（製品名）で検索する。APIキー未設定やAPIエラー時は
    致命的にせず、空リストを返す（呼び出し元はNVD検索結果のみで表示を継続できる）。
    """
    if not client_id or not client_secret:
        return []
    if os_type and version:
        advisories = fetch_cisco_psirt_by_os_version(os_type, version, client_id, client_secret)
        # Cisco側が認識しないバージョン表記（例: NX-OS の "10.2(5)"、正しくは "10.2(5)M"）は
        # 406 Not Acceptable で拒否されるため、その場合は製品名での検索に切り替える
        if isinstance(advisories, dict) and "error" in advisories and product:
            advisories = fetch_cisco_psirt_by_product(product, client_id, client_secret)
    elif product:
        advisories = fetch_cisco_psirt_by_product(product, client_id, client_secret)
    else:
        return []
    if isinstance(advisories, dict) and "error" in advisories:
        return []

    rows = [_psirt_advisory_to_row(a) for a in advisories if isinstance(a, dict)]
    # 製品名検索では100件前後のアドバイザリが返るため、全件を翻訳すると
    # ライブ検索が数分以上「検索中…」のまま止まって見える。NVD側と同じく
    # 新しい順に並べて results_limit 件だけを翻訳・表示する
    if results_limit:
        rows.sort(key=lambda r: r.get("date") or "", reverse=True)
        rows = rows[:results_limit]

    if translate_engine:
        for i, r in enumerate(rows):
            if r["headline_en"]:
                if i > 0:
                    time.sleep(0.3)
                r["headline_ja"] = translate_headline(
                    r["headline_en"], engine=translate_engine,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
                )

    if include_kev_epss:
        all_cve_ids = [cid for r in rows for cid in (r.get("_psirt_cve_ids") or [])]
        kev_ids = fetch_cisa_kev_ids()
        epss_scores = fetch_epss_scores(all_cve_ids) if all_cve_ids else {}
        for r in rows:
            cids = r.pop("_psirt_cve_ids", [])
            if cids:
                r["kev"] = any(c in kev_ids for c in cids) if kev_ids is not None else None
                scores = [epss_scores[c] for c in cids if epss_scores.get(c) is not None]
                r["epss"] = max(scores) if scores else None
    else:
        for r in rows:
            r.pop("_psirt_cve_ids", None)

    return rows


def search_vendor_bugs_with_psirt(nvd_keyword, version_extractor=_extract_generic_versions,
                                   translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                                   groq_api_key=None, open_router_api_key=None,
                                   nvd_api_key=None, target_version=None, results_limit=20, fetch_limit=2000,
                                   include_kev_epss=True, psirt_os_type=None, psirt_product=None,
                                   cisco_psirt_client_id=None, cisco_psirt_client_secret=None):
    """
    search_vendor_bugs()（NVD検索）に、Cisco PSIRT openVuln APIのアドバイザリを
    追加で合流させる版。Cisco PSIRT APIキー（Client ID/Secret）が未設定、または
    psirt_os_type/psirt_product のいずれも指定されていない場合は、PSIRT部分を
    単純にスキップしてNVD検索結果のみを返す（既存の挙動を維持）。
    CVE IDが重複する行はNVD側を優先し、PSIRT側の重複行は除外する。
    """
    rows = search_vendor_bugs(
        nvd_keyword, version_extractor=version_extractor,
        translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
        groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
        nvd_api_key=nvd_api_key, target_version=target_version, results_limit=results_limit, fetch_limit=fetch_limit,
        include_kev_epss=include_kev_epss,
    )
    if isinstance(rows, dict) and "error" in rows:
        return rows

    if cisco_psirt_client_id and cisco_psirt_client_secret and (psirt_os_type or psirt_product):
        psirt_rows = collect_cisco_psirt_rows(
            os_type=psirt_os_type, product=psirt_product, version=target_version,
            client_id=cisco_psirt_client_id, client_secret=cisco_psirt_client_secret,
            translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
            include_kev_epss=include_kev_epss, results_limit=results_limit,
        )
        # rowsの"id"は_merge_same_advisory_rows()でカンマ区切りに統合済みのことが
        # あるため、単純な完全一致ではなくカンマ区切りを展開して比較する
        existing_ids = set()
        for r in rows:
            existing_ids.update(cid.strip() for cid in r["id"].split(","))
        rows += [r for r in psirt_rows if r["id"] not in existing_ids]

    return sort_bug_rows_by_date_desc(rows)


# ==================== FortiGuard PSIRT アドバイザリ（RSSフィード） ====================
#
# FortiGuard（Fortinet公式PSIRT）は、Cisco PSIRTのようなOAuth2 APIは無いが、
# 認証不要のRSS/XMLフィードで直近のセキュリティアドバイザリを公開している。
# ただしこのフィードは全Fortinet製品（FortiGate/FortiClient/FortiSOAR等）
# 横断で直近50件のみを返す仕様のため、FortiGate向けにはタイトル・本文に
# 「FortiGate」「FortiOS」等が含まれるものだけをキーワードで絞り込んで使う。
# また、CVE IDが含まれておらずFortinet独自のアドバイザリID（FG-IR-XX-XXX）
# のみのため、NVD由来の行とはID空間が異なる別行として扱う
# （KEV/EPSSもCVEベースのため対象外＝None）。F5公式バグトラッカーを
# NVD結果に追加合流させているのと同じ考え方。
FORTIGUARD_RSS_URL = "https://filestore.fortinet.com/fortiguard/rss/ir.xml"


def fetch_fortiguard_psirt_advisories(timeout=20):
    """
    FortiGuard PSIRTアドバイザリのRSSフィードを取得し、直近のアドバイザリ一覧を
    返す（直近50件程度、日付降順とは限らない）。失敗時は {"error": ...} を返す。
    """
    try:
        response = requests.get(FORTIGUARD_RSS_URL, timeout=timeout)
        response.raise_for_status()
        root = ET.fromstring(response.content)
    except Exception as e:
        return {"error": str(e)}

    advisories = []
    for item in root.findall(".//item"):
        link = item.findtext("link") or ""
        title = item.findtext("title") or ""
        description_html = item.findtext("description") or ""
        pub_date = item.findtext("pubDate") or ""

        cvss_match = re.search(r"CVSSv3 Score:\s*</strong>\s*([\d.]+)", description_html)
        cvss = None
        if cvss_match:
            try:
                cvss = float(cvss_match.group(1))
            except ValueError:
                cvss = None

        try:
            date_iso = _date_parser.parse(pub_date).date().isoformat() if pub_date else None
        except (ValueError, OverflowError):
            date_iso = None

        advisories.append({
            "id": link.rstrip("/").rsplit("/", 1)[-1] or link,
            "title": title,
            "description_en": clean_html_tags(description_html),
            "cvss": cvss,
            "date": date_iso,
            "url": link,
        })
    return advisories


def _fortiguard_advisory_to_row(advisory):
    """FortiGuard PSIRTアドバイザリ1件を、このモジュール共通の行フォーマットに変換する。"""
    product_match = re.search(r"\bForti[A-Za-z]+\b", f"{advisory['title']} {advisory['description_en']}")
    return {
        "source": f"FortiGuard PSIRT (CVSS {advisory['cvss'] if advisory['cvss'] is not None else '-'})",
        "id": advisory["id"],
        "headline_en": advisory["title"],
        "headline_ja": "",
        "versions": "(不明)",
        "product": product_match.group(0) if product_match else None,
        "url": advisory["url"],
        "date": advisory["date"],
        "cvss": advisory["cvss"],
        "kev": None,
        "epss": None,
    }


def collect_fortiguard_psirt_rows(keyword_filter=None, translate_engine=None, deepl_api_key=None,
                                   nvidia_api_key=None, groq_api_key=None, open_router_api_key=None):
    """
    FortiGuard PSIRTアドバイザリRSSフィードを取得し、行フォーマットのリストに
    変換する。keyword_filter（文字列のリスト）を指定すると、タイトルまたは
    本文にいずれかのキーワードを含む行だけに絞り込む（大文字小文字区別なし）。
    フィード取得に失敗しても致命的にせず、空リストを返す。
    """
    advisories = fetch_fortiguard_psirt_advisories()
    if isinstance(advisories, dict) and "error" in advisories:
        return []

    if keyword_filter:
        needles = [k.lower() for k in keyword_filter]
        advisories = [
            a for a in advisories
            if any(n in f"{a['title']} {a['description_en']}".lower() for n in needles)
        ]

    rows = [_fortiguard_advisory_to_row(a) for a in advisories]

    if translate_engine:
        for i, r in enumerate(rows):
            if r["headline_en"]:
                if i > 0:
                    time.sleep(0.3)
                r["headline_ja"] = translate_headline(
                    r["headline_en"], engine=translate_engine,
                    deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                    groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
                )

    return rows


def search_fortigate_bugs(nvd_keyword="FortiOS", source="both",
                           version_extractor=_extract_generic_versions,
                           translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                           groq_api_key=None, open_router_api_key=None,
                           nvd_api_key=None, target_version=None, results_limit=20, fetch_limit=2000,
                           include_kev_epss=True, fortiguard_keywords=("FortiGate", "FortiOS")):
    """
    FortiGate関連バグを NVD / FortiGuard PSIRTアドバイザリRSSフィードの
    指定した組み合わせで収集し、最近の日付順（新しい順、日付不明は末尾）に
    並べて返す。search_f5_bigip_tmm_bugs のFortiGate版。

    Args:
        source: "both" | "nvd" | "fortiguard"
        fortiguard_keywords: FortiGuardの全製品横断フィードから、FortiGate関連
            とみなすタイトル/本文キーワード（いずれかを含めば採用）
    """
    all_rows = []

    if source in ("both", "nvd"):
        nvd_rows = collect_nvd_vendor_rows(
            nvd_keyword, version_extractor=version_extractor,
            translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
            api_key=nvd_api_key, target_version=target_version, results_limit=results_limit, fetch_limit=fetch_limit,
            include_kev_epss=include_kev_epss,
        )
        if isinstance(nvd_rows, dict) and "error" in nvd_rows:
            return nvd_rows
        all_rows += nvd_rows

    if source in ("both", "fortiguard"):
        all_rows += collect_fortiguard_psirt_rows(
            keyword_filter=list(fortiguard_keywords),
            translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
        )

    return sort_bug_rows_by_date_desc(all_rows)


# ==================== Palo Alto PAN-OS リリースノート（Known Issues） ====================
#
# NVDはCVE（セキュリティ脆弱性）しか扱わないため、PAN-OSの一般的な不具合
# （PAN-XXXXXX）は拾えない。docs.paloaltonetworks.com のリリースノートは
# 静的HTML（ボット対策なし）で、各トレインの「X.Y.0 Known Issues」ページ
# （12.x以降は各メンテナンスリリースのKnown Issuesページ）が、そのトレイン
# 全体の既知バグを継続更新する累積リストになっている。修正済みの項目には
# 「This issue is now resolved. See PAN-OS 11.1.10-h28 Addressed Issues」の
# ように修正バージョンが併記されるため、ここから未修正/修正済みも分かる。
# 各行にはリリース日が無いため date=None（表では日付不明として末尾に並ぶ）。
PANOS_DOCS_BASE = "https://docs.paloaltonetworks.com"
# 追跡するPAN-OSトレイン（サポート終了したものは外し、新トレインは追加する）
PANOS_TRACKED_TRAINS = ("10-2", "11-1", "11-2", "12-1", "12-2")

_PANOS_KNOWN_ISSUES_HREF_RE = re.compile(r'href="(/content/techdocs/en_US/[^"#]*?-known-issues)\.html')
_PANOS_TR_RE = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
_PANOS_TD_RE = re.compile(r'<td[^>]*>(.*?)</td>', re.S)
_PANOS_ID_RE = re.compile(r'PAN-\d{5,7}(?!\d)')
_PANOS_FIXED_IN_RE = re.compile(r'PAN-OS\s+(\d+\.\d+\.\d+(?:-h\d+)?)\s+Addressed Issues')
_PANOS_PAGE_VERSION_RE = re.compile(r'pan-os-(\d+)-(\d+)-(\d+)-known-issues$')


def _html_fragment_to_text(fragment):
    """タグを空白に置き換えてからテキスト化する（隣接要素の文字がくっつかないように）"""
    text = re.sub(r'\s+', ' ', unescape(re.sub(r'<[^>]+>', ' ', fragment or ''))).strip()
    text = re.sub(r'\(\s+', '(', text)
    return re.sub(r'\s+([).,;:])', r'\1', text)


def _panos_train_base_path(train):
    if int(train.split("-")[0]) >= 12:
        return f"/ngfw/release-notes/{train}"
    return f"/pan-os/{train}/pan-os-release-notes"


def _panos_train_landing_url(train):
    return PANOS_DOCS_BASE + _panos_train_base_path(train)


def parse_panos_known_issues_html(html, page_url, train):
    """
    PAN-OS Known Issues ページのHTML（Issue ID / Description の2列の表）を解析し、
    共通の行フォーマットのリストにする。ヘッダー行（th）やIDの無い行は除外する。
    """
    train_label = train.replace("-", ".")
    rows = []
    for tr in _PANOS_TR_RE.findall(html):
        cells = _PANOS_TD_RE.findall(tr)
        if len(cells) < 2:
            continue
        ids = list(dict.fromkeys(_PANOS_ID_RE.findall(cells[0])))
        if not ids:
            continue
        fixed_in = list(dict.fromkeys(_PANOS_FIXED_IN_RE.findall(_html_fragment_to_text(cells[0]))))
        description = _html_fragment_to_text(cells[1])
        description = re.split(r'\s*Workaround:', description, maxsplit=1)[0].strip()
        if not description:
            continue
        status = f"修正済み: {', '.join(fixed_in)}" if fixed_in else "未修正（Known Issue）"
        rows.append({
            "source": f"PAN-OS Known Issues ({train_label})",
            "id": ", ".join(ids),
            "headline_en": description,
            "headline_ja": "",
            "versions": f"PAN-OS {train_label}系 / {status}",
            "product": None,
            "url": page_url,
            "date": None,
            "cvss": None,
            "kev": None,
            "epss": None,
        })
    return rows


def fetch_panos_known_issue_rows(trains=PANOS_TRACKED_TRAINS, timeout=30, delay=0.5):
    """
    各トレインのリリースノートの入口ページからKnown Issuesページへのリンクを
    探し、全て取得・解析して返す。入口が「新機能」ページ等にリダイレクトされて
    リンクが見つからないトレイン（11.2 / 12.1 等）は、バージョン別の親ページ
    （pan-os-11-2-{n}-known-and-addressed-issues）を n=0 から順に試して探す
    （3回連続で見つからなければ打ち切る。12.1のように .0/.1 が無いトレインもある）。
    同じトレインで同じIDが複数ページに載る場合は、より新しいバージョンの
    ページの内容を優先する。取得に失敗したトレイン・ページは飛ばす。
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }
    all_rows = []
    for train in trains:
        try:
            landing = requests.get(_panos_train_landing_url(train), headers=headers, timeout=timeout)
            landing.raise_for_status()
        except Exception:
            continue

        paths = [p for p in dict.fromkeys(_PANOS_KNOWN_ISSUES_HREF_RE.findall(landing.text)) if f"/{train}/" in p]

        if not paths:
            major, minor = train.split("-")
            misses = 0
            for n in range(0, 30):
                if misses >= 3:
                    break
                parent_url = (f"{PANOS_DOCS_BASE}{_panos_train_base_path(train)}"
                              f"/pan-os-{major}-{minor}-{n}-known-and-addressed-issues")
                time.sleep(delay)
                try:
                    parent = requests.get(parent_url, headers=headers, timeout=timeout)
                except Exception:
                    misses += 1
                    continue
                if parent.status_code != 200:
                    misses += 1
                    continue
                misses = 0
                paths += [p for p in _PANOS_KNOWN_ISSUES_HREF_RE.findall(parent.text)
                          if f"/{train}/" in p and p not in paths]

        def _version_key(path):
            m = _PANOS_PAGE_VERSION_RE.search(path)
            return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)

        by_id = {}
        for path in sorted(paths, key=_version_key):
            page_url = PANOS_DOCS_BASE + path.replace("/content/techdocs/en_US", "")
            time.sleep(delay)
            try:
                page = requests.get(page_url, headers=headers, timeout=timeout)
                page.raise_for_status()
            except Exception:
                continue
            for row in parse_panos_known_issues_html(page.text, page_url, train):
                by_id[row["id"]] = row
        all_rows += list(by_id.values())
    return all_rows


def collect_panos_known_issue_rows(target_version=None, trains=PANOS_TRACKED_TRAINS,
                                    translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                                    groq_api_key=None, open_router_api_key=None):
    """
    fetch_panos_known_issue_rows() の結果を、対象バージョン指定時はそのトレイン
    （例: 11.1.2 → 11.1系）に絞り込み、必要なら翻訳して返す。
    """
    if target_version:
        m = re.match(r'\s*(\d+)\.(\d+)', target_version)
        if m:
            train = f"{m.group(1)}-{m.group(2)}"
            trains = [t for t in trains if t == train] or [train]

    rows = fetch_panos_known_issue_rows(trains=trains)

    if translate_engine:
        for i, r in enumerate(rows):
            if i > 0:
                time.sleep(0.3)
            r["headline_ja"] = translate_headline(
                r["headline_en"], engine=translate_engine,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
            )
    return rows


# ==================== Cisco NX-OS リリースノート（Open / Resolved Issues） ====================
#
# CVEにならないCiscoの一般バグ（CSCxxNNNNN）は、本来は保守契約が必要なBug APIでしか
# 取れないが、Nexus 9000 の各リリースノート（cisco.com の公開HTML）には、その版の
# 「Open Issues（未修正）」「Resolved Issues（修正済み）」がバグIDと見出しの表で
# 載っている。ここから集めることで、契約なしでも一般バグを一覧に出せる。
#
# cisco.com はブラウザを装ったUser-Agentや独自のUser-Agentを403で弾く一方、
# Python標準（urllib）のUser-Agentのままなら取得できることをGitHub Actionsで
# 確認したため、ここでは urllib を素のまま使う（ヘッダーを足さないこと）。
# 取得できなくなった場合も例外にせず空リストを返し、CVE側の収集には影響させない。
NXOS_RN_INDEX_URL = (
    "https://www.cisco.com/c/en/us/support/switches/nexus-9000-series-switches/"
    "products-release-notes-list.html"
)
NXOS_RN_BASE = "https://www.cisco.com"
# 追跡するNX-OSトレイン（10.3系以降。古いトレインは外し、新トレインは追加する）
NXOS_TRACKED_TRAINS = ("10.3", "10.4", "10.5", "10.6", "10.7")

_NXOS_RN_LINK_RE = re.compile(
    r'<a[^>]+href="(/c/en/us/td/docs/dcn/nx-os/nexus9000/\d+x/release-notes/[^"]+\.html)"[^>]*>(.*?)</a>', re.S
)
_NXOS_RN_RELEASE_RE = re.compile(r'Release\s+((\d+)\.(\d+)\(([^)]+)\)\s*[A-Za-z]?)')
_NXOS_RN_SECTION_RE = re.compile(r'>\s*(Open Issues|Resolved Issues|Known Issues)\s*<', re.I)
_NXOS_RN_TR_RE = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
_NXOS_RN_TD_RE = re.compile(r'<t[dh][^>]*>(.*?)</t[dh]>', re.S)
_NXOS_RN_BUG_ID_RE = re.compile(r'^CSC[a-z]{2}\d{5}$')
_NXOS_RN_META_DATE_RE = re.compile(r'<meta name="date" content="[A-Za-z]{3} ([A-Za-z]{3}) (\d{1,2}) [\d:]+ \w+ (\d{4})"')


def _nxos_release_sort_key(release):
    """'10.4(7)M' -> (10, 4, 7, 'M') のような並べ替え用キー"""
    m = re.match(r'(\d+)\.(\d+)\((\d+)([a-z]*)\)\s*([A-Za-z]?)', release or "")
    if not m:
        return (0, 0, 0, "", "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4), m.group(5))


def parse_nxos_release_note_index(html, trains=NXOS_TRACKED_TRAINS):
    """リリースノート一覧ページから [(トレイン '10.4', 版 '10.4(7)M', URL), ...] を返す"""
    pages = {}
    for href, text in _NXOS_RN_LINK_RE.findall(html):
        m = _NXOS_RN_RELEASE_RE.search(_html_fragment_to_text(text))
        if not m:
            continue
        train = f"{m.group(2)}.{m.group(3)}"
        if train not in trains:
            continue
        release = re.sub(r'\s+', '', m.group(1))
        pages.setdefault(release, (train, release, NXOS_RN_BASE + href))
    return sorted(pages.values(), key=lambda p: _nxos_release_sort_key(p[1]))


def _nxos_release_date(html):
    """「Release X became available.」の行の日付（無ければページのmeta date）を YYYY-MM-DD で返す"""
    candidates = []
    for tr in _NXOS_RN_TR_RE.findall(html):
        if "became available" in tr:
            cells = _NXOS_RN_TD_RE.findall(tr)
            if cells:
                candidates.append(_html_fragment_to_text(cells[0]))
            break
    meta = _NXOS_RN_META_DATE_RE.search(html)
    if meta:
        candidates.append(f"{meta.group(1)} {meta.group(2)}, {meta.group(3)}")
    for text in candidates:
        for fmt in ("%B %d, %Y", "%b %d, %Y"):
            try:
                return datetime.strptime(text.strip(), fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return None


def parse_nxos_release_note_html(html):
    """
    1つのリリースノートのHTMLから [(バグID, 見出し, 'open' | 'resolved'), ...] を返す。
    表は「バグID / 見出し」の2列。どの節の表かは、その行より前にある最後の
    「Open Issues」「Resolved Issues」見出しで判定する（目次の同名リンクは本文より前に
    あるため、最後の見出しを使えば本文側の節になる）。
    """
    sections = [(m.start(), m.group(1).lower()) for m in _NXOS_RN_SECTION_RE.finditer(html)]
    bugs = []
    for m in _NXOS_RN_TR_RE.finditer(html):
        cells = _NXOS_RN_TD_RE.findall(m.group(1))
        if len(cells) < 2:
            continue
        bug_id = _html_fragment_to_text(cells[0])
        if not _NXOS_RN_BUG_ID_RE.match(bug_id):
            continue
        # 古い版のページは見出しに「Headline:」が付いていることがある
        headline = re.sub(r'^Headline:\s*', '', _html_fragment_to_text(cells[1]), flags=re.I)
        if not headline:
            continue
        preceding = [name for pos, name in sections if pos < m.start()]
        section = "resolved" if preceding and preceding[-1].startswith("resolved") else "open"
        bugs.append((bug_id, headline, section))
    return bugs


def _fetch_cisco_doc_html(url, timeout=30):
    """cisco.com のドキュメントを取得する（上記の理由で urllib を素のまま使う）"""
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def fetch_nxos_release_note_rows(trains=NXOS_TRACKED_TRAINS, max_pages_per_train=None, timeout=30, delay=1.0):
    """
    Nexus 9000 のリリースノートから、追跡トレインの Open / Resolved Issues を集め、
    バグIDごとに1行へまとめて返す。同じバグが複数の版・トレインに載る場合は、
    トレインごとに「修正済み: 修正された版」または「未修正（最新の確認版）」を並べる。
    日付は、修正済みなら修正された版、未修正なら最初に載った版のリリース日。
    max_pages_per_train を指定すると、各トレインの新しい版から指定数のページだけを読む
    （ライブ検索で待ち時間を抑えるため。日次収集では全ページを読む）。
    """
    try:
        index_html = _fetch_cisco_doc_html(NXOS_RN_INDEX_URL, timeout=timeout)
    except Exception:
        return []
    pages = parse_nxos_release_note_index(index_html, trains=trains)
    if max_pages_per_train:
        by_train = {}
        for p in pages:
            by_train.setdefault(p[0], []).append(p)
        pages = sorted(
            [p for ps in by_train.values() for p in ps[-max_pages_per_train:]],
            key=lambda p: _nxos_release_sort_key(p[1]),
        )

    bugs = {}
    for i, (train, release, url) in enumerate(pages):
        if i > 0:
            time.sleep(delay)
        try:
            html = _fetch_cisco_doc_html(url, timeout=timeout)
        except Exception:
            continue
        date = _nxos_release_date(html)
        for bug_id, headline, section in parse_nxos_release_note_html(html):
            b = bugs.setdefault(bug_id, {"headline": headline, "trains": {}, "url": url,
                                         "open_date": None, "resolved_date": None})
            t = b["trains"].setdefault(train, {"open": [], "resolved": []})
            t[section].append(release)
            if section == "resolved":
                b["headline"], b["url"] = headline, url
                b["resolved_date"] = max(filter(None, [b["resolved_date"], date]), default=None)
            elif b["open_date"] is None:
                b["open_date"] = date
                if not b["trains"][train]["resolved"]:
                    b["url"] = url

    rows = []
    for bug_id, b in bugs.items():
        parts = []
        any_open = False
        for train in sorted(b["trains"], key=lambda t: tuple(int(x) for x in t.split("."))):
            t = b["trains"][train]
            if t["resolved"]:
                parts.append(f"NX-OS {train}系 / 修正済み: {', '.join(dict.fromkeys(t['resolved']))}")
            else:
                any_open = True
                parts.append(f"NX-OS {train}系 / 未修正（{t['open'][-1]} 時点）")
        rows.append({
            "source": "NX-OS リリースノート",
            "id": bug_id,
            "headline_en": b["headline"],
            "headline_ja": "",
            "versions": " | ".join(parts),
            "product": "NX-OS",
            "url": b["url"],
            "date": (b["open_date"] if any_open else None) or b["resolved_date"] or b["open_date"],
            "cvss": None,
            "kev": None,
            "epss": None,
        })
    return sort_bug_rows_by_date_desc(rows)


def collect_nxos_release_note_rows(target_version=None, trains=NXOS_TRACKED_TRAINS, max_pages_per_train=None,
                                    limit=None, resolved_within_days=None,
                                    translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                                    groq_api_key=None, open_router_api_key=None):
    """
    fetch_nxos_release_note_rows() の結果を、対象バージョン指定時はそのトレイン
    （例: 10.4(3)F → 10.4系）に絞り、新しい順に limit 件まで翻訳して返す。
    resolved_within_days を指定すると、修正済みのバグはその日数以内に修正版が出たものだけ
    残す（未修正のバグは全て残す）。全トレインでは1100件を超え、翻訳の無料枠を
    一度に使い切ってしまうため、日次収集ではこれで件数を抑える。
    """
    if target_version:
        m = re.match(r'\s*(\d+)\.(\d+)', target_version)
        if m:
            trains = (f"{m.group(1)}.{m.group(2)}",)
    rows = fetch_nxos_release_note_rows(trains=trains, max_pages_per_train=max_pages_per_train)
    if resolved_within_days:
        cutoff = (_date.today() - timedelta(days=resolved_within_days)).isoformat()
        rows = [r for r in rows if "未修正" in r["versions"] or (r.get("date") or "") >= cutoff]
    if limit:
        rows = rows[:limit]
    if translate_engine:
        for i, r in enumerate(rows):
            if i > 0:
                time.sleep(0.3)
            r["headline_ja"] = translate_headline(
                r["headline_en"], engine=translate_engine,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
            )
    return rows


def search_nxos_bugs(nvd_keyword='NX-OS NXOS "Cisco Nexus"', source="both",
                     translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                     groq_api_key=None, open_router_api_key=None,
                     nvd_api_key=None, target_version=None, results_limit=20, fetch_limit=2000,
                     include_kev_epss=True, cisco_psirt_client_id=None, cisco_psirt_client_secret=None,
                     release_notes_pages_per_train=None, release_notes_limit=None,
                     release_notes_resolved_within_days=None):
    """
    Cisco NX-OS のバグを、NVD（CVE）+ Cisco PSIRT / NX-OSリリースノート（CSCの一般バグ）
    の指定した組み合わせで集め、日付の新しい順に返す。

    Args:
        source: "both" | "nvd" | "release_notes"
    """
    all_rows = []
    if source in ("both", "nvd"):
        rows = search_vendor_bugs_with_psirt(
            nvd_keyword, version_extractor=_extract_nxos_versions,
            translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
            nvd_api_key=nvd_api_key, target_version=target_version, results_limit=results_limit,
            fetch_limit=fetch_limit, include_kev_epss=include_kev_epss,
            psirt_os_type="nxos", psirt_product="Cisco NX-OS Software",
            cisco_psirt_client_id=cisco_psirt_client_id, cisco_psirt_client_secret=cisco_psirt_client_secret,
        )
        if isinstance(rows, dict) and "error" in rows:
            # 日次収集はこのエラーを見てcvelistV5での補完に切り替えるため、
            # PAN-OSと同じくNVD側の失敗はそのまま返す
            return rows
        all_rows += rows
    if source in ("both", "release_notes"):
        all_rows += collect_nxos_release_note_rows(
            target_version=target_version, max_pages_per_train=release_notes_pages_per_train,
            limit=release_notes_limit, resolved_within_days=release_notes_resolved_within_days,
            translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
        )
    return sort_bug_rows_by_date_desc(all_rows)


# ==================== Cisco IOS XE リリースノート（Open / Resolved Caveats） ====================
#
# NX-OSと同じく、Catalyst 9300 の各系統（17.x）のリリースノート（cisco.com の公開HTML）に
# 載っている「Open Caveats」「Resolved Caveats in Cisco IOS XE 17.18.3」の表から、
# CVEにならない一般バグ（CSCxxNNNNN）を集める。1系統1ページで、修正済みの節の見出しに
# 修正版が入っている。新しいページには「版・リリース日」の表があるため、修正版の
# リリース日を日付にする（古いページには無いので日付不明になる）。
# 取得方法（urllibを素のまま使う）はNX-OSと同じ理由。
# なお 17.9〜17.14系のページにはバグの表自体が無く、最近の系統も数件ずつしか載らない。
# Catalyst 9200 / 9400 / 9500 のリリースノートも同じ形式のため、機種を指定して読めるようにしている
# （Catalyst 9000 共通のバグが多く、半分以上は機種間で重複する。重複は1行にまとめ、載っている機種を併記する）。
IOSXE_RN_MODELS = ("9300", "9200", "9400", "9500")
# サポートが終わった 16.x 系は読まない（9200/9500 の一覧には 16.x 系も載っている）
IOSXE_RN_MIN_MAJOR = 17


def iosxe_rn_index_url(model):
    return (f"https://www.cisco.com/c/en/us/support/switches/catalyst-{model}-series-switches/"
            "products-release-notes-list.html")


IOSXE_RN_INDEX_URL = iosxe_rn_index_url("9300")
_IOSXE_RN_TRAIN_RE = re.compile(r'IOS XE (?:[A-Za-z]+ )?(\d+)\.(\d+)\.x')
_IOSXE_RN_SECTION_RE = re.compile(r'>\s*(Open|Resolved) Caveats in Cisco IOS XE (?:[A-Za-z]+ )?([\d.]+[a-z]?x?)\s*<')
_IOSXE_RN_DATE_ROW_RE = re.compile(
    r'((?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4})'
    r'\s+(\d+\.\d+\.\d+[a-z]?)\b'
)


def parse_iosxe_release_note_index(html, model="9300"):
    """リリースノート一覧ページから [(系統 '17.18', URL), ...] を古い順に返す（16.x 系は除く）"""
    link_re = re.compile(
        rf'<a[^>]+href="([^"]*/catalyst{re.escape(model)}/[^"]*release_notes/[^"]+\.html)"[^>]*>(.*?)</a>', re.S
    )
    pages = {}
    for href, text in link_re.findall(html):
        m = _IOSXE_RN_TRAIN_RE.search(_html_fragment_to_text(text))
        if not m or int(m.group(1)) < IOSXE_RN_MIN_MAJOR:
            continue
        train = f"{m.group(1)}.{m.group(2)}"
        pages.setdefault(train, href if href.startswith("http") else NXOS_RN_BASE + href)
    return sorted(pages.items(), key=lambda p: tuple(int(x) for x in p[0].split(".")))


def parse_iosxe_release_note_html(html):
    """
    1系統分のリリースノートから、[(バグID, 見出し, 修正版 or None), ...] と
    {版: 'YYYY-MM-DD'}（版ごとのリリース日）を返す。修正版が None なら未修正。
    どの節の表かは、その行より前にある最後の「Open / Resolved Caveats in ...」見出しで判定する。
    """
    sections = [(m.start(), m.group(1), m.group(2)) for m in _IOSXE_RN_SECTION_RE.finditer(html)]
    dates = {}
    bugs = []
    for m in _NXOS_RN_TR_RE.finditer(html):
        row_text = _html_fragment_to_text(m.group(1))
        dm = _IOSXE_RN_DATE_ROW_RE.match(row_text)
        if dm:
            try:
                dates.setdefault(dm.group(2), datetime.strptime(dm.group(1), "%B %d, %Y").strftime("%Y-%m-%d"))
            except ValueError:
                pass
            continue
        cells = _NXOS_RN_TD_RE.findall(m.group(1))
        if len(cells) < 2:
            continue
        bug_id = _html_fragment_to_text(cells[0])
        if not _NXOS_RN_BUG_ID_RE.match(bug_id):
            continue
        headline = _html_fragment_to_text(cells[1])
        if not headline:
            continue
        preceding = [(kind, ver) for pos, kind, ver in sections if pos < m.start()]
        fixed_in = preceding[-1][1] if preceding and preceding[-1][0] == "Resolved" else None
        bugs.append((bug_id, headline, fixed_in))
    return bugs, dates


def fetch_iosxe_release_note_rows(trains=None, max_trains=None, models=("9300",), timeout=30, delay=1.0):
    """
    Catalyst（9300 / 9200 / 9400 / 9500）のリリースノート（IOS XE 17.x系以降）から
    Open / Resolved Caveats を集め、バグIDごとに1行へまとめて返す。trains で系統
    （'17.18' 等）を絞れる。max_trains を指定すると機種ごとに新しい系統から指定数だけ
    読む（ライブ検索用）。一覧の取得に失敗した機種は飛ばす。
    """
    pages = []
    for model in models:
        try:
            index_html = _fetch_cisco_doc_html(iosxe_rn_index_url(model), timeout=timeout)
        except Exception:
            continue
        model_pages = parse_iosxe_release_note_index(index_html, model=model)
        if trains:
            model_pages = [p for p in model_pages if p[0] in trains]
        if max_trains:
            model_pages = model_pages[-max_trains:]
        pages += [(model, train, url) for train, url in model_pages]

    bugs = {}
    for i, (model, train, url) in enumerate(pages):
        if i > 0:
            time.sleep(delay)
        try:
            html = _fetch_cisco_doc_html(url, timeout=timeout)
        except Exception:
            continue
        page_bugs, dates = parse_iosxe_release_note_html(html)
        latest_date = max(dates.values()) if dates else None
        for bug_id, headline, fixed_in in page_bugs:
            b = bugs.setdefault(bug_id, {"headline": headline, "url": url, "trains": {}, "dates": [], "models": []})
            if model not in b["models"]:
                b["models"].append(model)
            t = b["trains"].setdefault(train, [])
            if fixed_in and fixed_in not in t:
                t.append(fixed_in)
            b["dates"].append(dates.get(fixed_in) if fixed_in else latest_date)

    rows = []
    for bug_id, b in bugs.items():
        parts = []
        for train in sorted(b["trains"], key=lambda t: tuple(int(x) for x in t.split("."))):
            fixed = b["trains"][train]
            parts.append(f"IOS XE {train}系 / 修正済み: {', '.join(fixed)}" if fixed
                         else f"IOS XE {train}系 / 未修正（{train}.x の Open Caveats）")
        known_dates = [d for d in b["dates"] if d]
        model_label = ", ".join(sorted(b["models"]))
        rows.append({
            "source": f"IOS XE リリースノート (Catalyst {model_label})",
            "id": bug_id,
            "headline_en": b["headline"],
            "headline_ja": "",
            "versions": " | ".join(parts),
            "product": f"IOS XE（Catalyst {model_label}）" if models != ("9300",) else "IOS XE",
            "url": b["url"],
            "date": max(known_dates) if known_dates else None,
            "cvss": None,
            "kev": None,
            "epss": None,
        })
    return sort_bug_rows_by_date_desc(rows)


def collect_iosxe_release_note_rows(target_version=None, max_trains=None, limit=None, resolved_within_days=None,
                                     models=("9300",), translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                                     groq_api_key=None, open_router_api_key=None):
    """
    fetch_iosxe_release_note_rows() の結果を、対象バージョン指定時はその系統
    （例: 17.12.4 → 17.12系）に絞り、新しい順に limit 件まで翻訳して返す。
    resolved_within_days を指定すると、修正済みのバグは修正版のリリース日がその日数以内の
    ものだけ残す（未修正は全て残す。古い系統のページには日付が無く、その修正済みバグは
    外れる）。全系統では600件を超えるため、日次収集ではこれで件数を抑える。
    """
    trains = None
    if target_version:
        m = re.match(r'\s*(\d+)\.(\d+)', target_version)
        if m:
            trains = (f"{m.group(1)}.{m.group(2)}",)
    rows = fetch_iosxe_release_note_rows(trains=trains, max_trains=None if trains else max_trains,
                                         models=tuple(models))
    if resolved_within_days:
        cutoff = (_date.today() - timedelta(days=resolved_within_days)).isoformat()
        rows = [r for r in rows if "未修正" in r["versions"] or (r.get("date") or "") >= cutoff]
    if limit:
        rows = rows[:limit]
    if translate_engine:
        for i, r in enumerate(rows):
            if i > 0:
                time.sleep(0.3)
            r["headline_ja"] = translate_headline(
                r["headline_en"], engine=translate_engine,
                deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
                groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
            )
    return rows


def search_iosxe_bugs(nvd_keyword='"IOS XE"', source="both", version_extractor=_extract_generic_versions,
                      translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                      groq_api_key=None, open_router_api_key=None,
                      nvd_api_key=None, target_version=None, results_limit=20, fetch_limit=2000,
                      include_kev_epss=True, psirt_os_type=None, psirt_product=None,
                      cisco_psirt_client_id=None, cisco_psirt_client_secret=None,
                      release_notes_max_trains=None, release_notes_limit=None,
                      release_notes_resolved_within_days=None, release_notes_models=("9300",)):
    """
    release_notes_models: リリースノートを読む Catalyst の機種（例: ("9300", "9200", "9500")）。

    Cisco IOS XE / Catalyst 9300 のバグを、NVD（CVE）+ Cisco PSIRT / IOS XEリリースノート
    （Catalyst 9300 の Open / Resolved Caveats、CSCの一般バグ）の指定した組み合わせで集め、
    日付の新しい順に返す。

    Args:
        source: "both" | "nvd" | "release_notes"
    """
    all_rows = []
    if source in ("both", "nvd"):
        rows = search_vendor_bugs_with_psirt(
            nvd_keyword, version_extractor=version_extractor,
            translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
            nvd_api_key=nvd_api_key, target_version=target_version, results_limit=results_limit,
            fetch_limit=fetch_limit, include_kev_epss=include_kev_epss,
            psirt_os_type=psirt_os_type, psirt_product=psirt_product,
            cisco_psirt_client_id=cisco_psirt_client_id, cisco_psirt_client_secret=cisco_psirt_client_secret,
        )
        if isinstance(rows, dict) and "error" in rows:
            # 日次収集はこのエラーを見てcvelistV5での補完に切り替えるため、そのまま返す
            return rows
        all_rows += rows
    if source in ("both", "release_notes"):
        all_rows += collect_iosxe_release_note_rows(
            target_version=target_version, max_trains=release_notes_max_trains, limit=release_notes_limit,
            resolved_within_days=release_notes_resolved_within_days, models=release_notes_models,
            translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
        )
    return sort_bug_rows_by_date_desc(all_rows)


def search_paloalto_bugs(nvd_keyword='"Palo Alto" PAN-OS', source="both",
                          version_extractor=_extract_generic_versions,
                          translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                          groq_api_key=None, open_router_api_key=None,
                          nvd_api_key=None, target_version=None, results_limit=20, fetch_limit=2000,
                          include_kev_epss=True):
    """
    Palo Alto関連バグを NVD（CVE） / PAN-OSリリースノートのKnown Issues（一般不具合）
    の指定した組み合わせで収集し、日付の新しい順（日付不明は末尾）に並べて返す。

    Args:
        source: "both" | "nvd" | "release_notes"
    """
    all_rows = []

    if source in ("both", "nvd"):
        nvd_rows = collect_nvd_vendor_rows(
            nvd_keyword, version_extractor=version_extractor,
            translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
            api_key=nvd_api_key, target_version=target_version, results_limit=results_limit, fetch_limit=fetch_limit,
            include_kev_epss=include_kev_epss,
        )
        if isinstance(nvd_rows, dict) and "error" in nvd_rows:
            return nvd_rows
        all_rows += nvd_rows

    if source in ("both", "release_notes"):
        all_rows += collect_panos_known_issue_rows(
            target_version=target_version,
            translate_engine=translate_engine, deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
        )

    return sort_bug_rows_by_date_desc(all_rows)


def _merge_same_advisory_rows(rows):
    """
    同じアドバイザリ（url）・完全に同じ説明文（headline_en）を指しているのに
    別々のCVE IDが割り当てられている行（例: Ciscoの1つのセキュリティ
    アドバイザリに複数の技術的に異なる脆弱性がCVE単位で採番されている場合）を
    1行にまとめる。IDはカンマ区切りで連結し、CVSS/EPSSはより深刻な方
    （最大値）、KEVはいずれかの行がTrueならTrueを採用する。

    url または headline_en が空の行、あるいは説明文の一部だけが偶然一致する
    行（Ciscoの定期ハードニングリリースのように、複数のCVEが同じ定型文から
    始まるが内容自体は別物のケース）は完全一致しない限り統合しない。
    """
    groups = {}
    order = []
    for r in rows:
        url, headline = r.get("url"), r.get("headline_en")
        key = (url, headline) if url and headline else ("__no_merge__", id(r))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(r)

    merged_rows = []
    for key in order:
        group = groups[key]
        if len(group) == 1:
            merged_rows.append(group[0])
            continue
        ids = sorted({r["id"] for r in group})
        cvss_values = [r["cvss"] for r in group if r.get("cvss") is not None]
        epss_values = [r["epss"] for r in group if r.get("epss") is not None]
        kev_values = [r.get("kev") for r in group]
        merged = dict(group[0])
        merged["id"] = ", ".join(ids)
        merged["cvss"] = max(cvss_values) if cvss_values else None
        merged["epss"] = max(epss_values) if epss_values else None
        if any(k is True for k in kev_values):
            merged["kev"] = True
        elif any(k is None for k in kev_values):
            merged["kev"] = None
        else:
            merged["kev"] = False
        cvss_str = f"{merged['cvss']}" if merged["cvss"] is not None else "-"
        merged["source"] = re.sub(r"\(CVSS [^)]*\)", f"(CVSS {cvss_str})", merged.get("source") or "")
        merged_rows.append(merged)
    return merged_rows


def sort_bug_rows_by_date_desc(rows):
    """
    F5 BIG-IP バグ収集結果（NVD・F5バグトラッカー混在）を、日付が新しい順に
    並べ替える。日付が取得できなかった行（date=None）は末尾にまとめる。
    同じ日付の行同士は、CVSSスコアが高い順（CVSSが無い行は最後）にする。
    並べ替えの前に、同じアドバイザリを指す行を_merge_same_advisory_rows()で
    1行にまとめる。
    """
    rows = _merge_same_advisory_rows(rows)
    return sorted(
        rows,
        key=lambda r: (r.get("date") or "0000-00-00", r.get("cvss") if r.get("cvss") is not None else -1),
        reverse=True,
    )


# ==================== Shodan（インターネット露出数の確認） ====================
#
# 対象バージョンが実際にインターネット上にどれだけ露出しているかを確認する。
# Shodanの /shodan/host/count エンドポイントは、検索結果そのもの（ホストの
# 詳細情報）を返さずヒット件数だけを返すため、通常の検索と違ってクエリ
# クレジットを消費しない（Shodan公式ドキュメント記載の仕様）。
#
# 製品ごとのShodanクエリ文字列（Shodanのプロダクトフィンガープリント）は
# 一般的に使われているものだが、Shodan側のデータベース更新で変わる可能性が
# あるため、結果と一緒に実際に使ったクエリとShodan上で直接確認できる
# リンクも返す（クエリが古くなっていた場合にユーザー側で調整できるように）。
SHODAN_PRODUCT_QUERIES = {
    "f5": 'product:"F5 BIG-IP"',
    "paloalto": 'product:"Palo Alto Networks PAN-OS"',
    "fortigate": 'product:"Fortinet FortiGate Firewall Http Config"',
}


def fetch_shodan_exposure_count(product_query, version=None, api_key=None, timeout=15):
    """
    Shodanで、指定した製品（・バージョン）がインターネット上に何件露出して
    いるかを調べる。version を指定すると、製品クエリにバージョン文字列を
    自由語として追加する（Shodan側のバージョン検出精度に依存するため、
    あくまで目安の件数になる）。

    Returns:
        {"total": int, "query": str, "shodan_url": str} 成功時
        {"error": str} 失敗時（APIキー未設定・無効、通信エラー等）
    """
    if not api_key:
        return {"error": "Shodan APIキーが設定されていません"}

    query = f'{product_query} "{version}"' if version else product_query
    try:
        response = requests.get(
            "https://api.shodan.io/shodan/host/count",
            params={"key": api_key, "query": query},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
    except Exception as e:
        return {"error": str(e)}

    return {
        "total": data.get("total", 0),
        "query": query,
        "shodan_url": f"https://www.shodan.io/search?query={quote(query)}",
    }


def search_f5_bigip_tmm_bugs(source="both", nvd_keyword="BIG-IP", bug_ids=None,
                              translate_engine=None, deepl_api_key=None, nvidia_api_key=None,
                              groq_api_key=None, open_router_api_key=None,
                              nvd_api_key=None, target_version=None, results_limit=20, fetch_limit=2000,
                              include_kev_epss=True, bugtracker_limit=100):
    """
    F5 BIG-IP関連バグを NVD / F5公式バグトラッカーの指定した組み合わせで収集し、
    最近の日付順（新しい順、日付不明は末尾）に並べて返す。

    Args:
        source: "both" | "nvd" | "bugtracker"
        bug_ids: F5バグトラッカーから取得するBug IDのリスト。省略時は
            fetch_f5_bug_tracker_index() で全件一覧を取得し、Bug ID数値が
            大きい（＝新しい）順に bugtracker_limit 件を使う。一覧の取得に
            失敗した場合は KNOWN_TMM_BUG_IDS にフォールバックする。
        bugtracker_limit: bug_ids省略時に、一覧から実際に取得する件数の上限
            （多いほどF5サーバーへのリクエスト数・収集時間が増える）

    Returns:
        行のリスト（sort_bug_rows_by_date_desc 済み）。NVD検索でエラーが
        発生した場合は {"error": ...} を返す。
    """
    all_rows = []

    if source in ("both", "nvd"):
        nvd_rows = collect_nvd_tmm_rows(
            nvd_keyword, translate_engine=translate_engine,
            deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
            api_key=nvd_api_key, target_version=target_version,
            results_limit=results_limit, fetch_limit=fetch_limit,
            include_kev_epss=include_kev_epss,
        )
        if isinstance(nvd_rows, dict) and "error" in nvd_rows:
            return nvd_rows
        all_rows += nvd_rows

    if source in ("both", "bugtracker"):
        ids = bug_ids
        if not ids:
            index_ids = fetch_f5_bug_tracker_index()
            ids = index_ids[:bugtracker_limit] if index_ids else KNOWN_TMM_BUG_IDS
        all_rows += collect_f5_bugtracker_rows(
            ids, translate_engine=translate_engine,
            deepl_api_key=deepl_api_key, nvidia_api_key=nvidia_api_key,
            groq_api_key=groq_api_key, open_router_api_key=open_router_api_key,
        )

    return sort_bug_rows_by_date_desc(all_rows)


def search_vendor_bugs_parallel(jobs, max_workers=None, on_done=None):
    """
    複数ベンダーのバグ検索（search_f5_bigip_tmm_bugs / search_vendor_bugs 等）を
    スレッドで並列実行する。いずれもNVD等へのHTTP通信待ちが支配的なI/Oバウンドな
    処理のため、GILがあってもスレッド並列化で総待ち時間を短縮できる
    （3ベンダーを順番に検索する場合の「一番遅い1件を待つだけ」に近づく）。

    Args:
        jobs: {"キー": (関数, {キーワード引数}), ...} の辞書。
              例: {"f5": (search_f5_bigip_tmm_bugs, {...}), "paloalto": (search_vendor_bugs, {...})}
        max_workers: 同時実行数（省略時はジョブ数に合わせる）
        on_done: 1件終わるごとに on_done(キー, 結果, 完了件数, 全件数) を呼ぶ関数（任意）。
                 呼び出し元のスレッドで呼ばれるため、Streamlitの画面更新に使える
                 （終わった機種から順に結果と進捗率を表示する用途）

    Returns:
        {"キー": 結果（行のリスト、または失敗時は {"error": ...}）, ...}
        個別のジョブで例外が発生した場合も、そのキーの結果を {"error": str(e)} にするだけで
        他のジョブの結果には影響しない。
    """
    if not jobs:
        return {}

    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers or len(jobs)) as executor:
        future_to_key = {
            executor.submit(func, **kwargs): key
            for key, (func, kwargs) in jobs.items()
        }
        for future in concurrent.futures.as_completed(future_to_key):
            key = future_to_key[future]
            try:
                results[key] = future.result()
            except Exception as e:
                results[key] = {"error": str(e)}
            if on_done:
                on_done(key, results[key], len(results), len(jobs))

    return results


# GitHub Actions（.github/workflows/collect-vendor-bugs.yml）が定期的に
# scripts/collect_vendor_bug_cache.py を実行し、書き出す先のディレクトリ。
# この開発・実行環境（サンドボックス）からはNVDやF5公式サイトへの通信が
# ネットワークポリシーでブロックされることがあるため、ネットワーク制限の
# 無いGitHub Actions上で事前収集したデータをここから読み込み、Streamlit
# アプリはまずこのキャッシュを表示してから、必要に応じてライブ検索する。
VENDOR_BUG_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "vendor_bugs")


def load_vendor_bug_cache(key):
    """
    data/vendor_bugs/<key>.json を読み込む。

    Returns:
        {"label": str, "generated_at": str, "count": int, "rows": [...]}
        ファイルが無い、または壊れている場合は None
    """
    path = os.path.join(VENDOR_BUG_CACHE_DIR, f"{key}.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None
