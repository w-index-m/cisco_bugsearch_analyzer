"""
一時デバッグ: 翻訳・AI解説で使っている各APIのモデルが今も使えるか、より新しい
モデルがあるかを確認する（DeepLは DeepLClient への移行後の動作確認）。確認後に削除する。
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import requests  # noqa: E402

import analyzer  # noqa: E402

TEXT = "A vulnerability in the web UI of Cisco IOS XE Software could allow an attacker to cause a reload."


def main():
    deepl_key = os.environ.get("DEEPL_API_KEY")
    groq_key = os.environ.get("GROQ_API_KEY")

    print("== DeepL (DeepLClient)")
    if deepl_key:
        try:
            import deepl
            print("  deepl version:", deepl.__version__)
            r = deepl.DeepLClient(deepl_key).translate_text("ping", source_lang="EN", target_lang="JA")
            print("  translate OK:", r.text)
        except Exception as e:
            print("  translate FAILED:", type(e).__name__, str(e)[:200])
    else:
        print("  key not set")

    print("== Groq models")
    if groq_key:
        r = requests.get("https://api.groq.com/openai/v1/models",
                         headers={"Authorization": f"Bearer {groq_key}"}, timeout=30)
        ids = sorted(m["id"] for m in r.json().get("data", []) if m.get("active", True))
        print("  ", r.status_code, ids)
        print("  translate_headline_groq:", (analyzer.translate_headline_groq(TEXT, groq_key) or "None")[:80])
    else:
        print("  key not set")

    print("== OpenRouter models (public list)")
    r = requests.get("https://openrouter.ai/api/v1/models", timeout=30)
    models = r.json().get("data", [])
    ids = {m["id"] for m in models}
    print("  status", r.status_code, "total", len(models))
    print("  mistralai/mistral-7b-instruct listed:", "mistralai/mistral-7b-instruct" in ids)
    free = sorted(m["id"] for m in models if m["id"].endswith(":free"))
    print("  free models:", free[:40])
    print("  mistral models:", sorted(i for i in ids if i.startswith("mistralai/"))[:30])

    print("== NVIDIA models (public list)")
    try:
        r = requests.get("https://integrate.api.nvidia.com/v1/models", timeout=30)
        ids = sorted(m["id"] for m in r.json().get("data", []))
        print("  status", r.status_code, "total", len(ids))
        print("  riva models:", [i for i in ids if "riva" in i or "translate" in i])
    except Exception as e:
        print("  FAILED:", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
