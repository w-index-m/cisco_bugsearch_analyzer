"""
一時デバッグ: google-genai への移行後、GEMINI_MODEL で実際に応答が返るか、
またこのキーで使えるモデル名を確認する。確認後に削除する。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import analyzer  # noqa: E402


def main():
    key = sys.argv[1] if len(sys.argv) > 1 else ""
    if not key:
        print("GEMINI_API_KEY is not set")
        return 1
    client = analyzer.genai.Client(api_key=key)
    names = []
    for m in client.models.list():
        actions = getattr(m, "supported_actions", None) or []
        if "generateContent" in actions and "flash" in m.name:
            names.append(m.name)
    print("flash models with generateContent:", sorted(names))
    print("GEMINI_MODEL =", analyzer.GEMINI_MODEL)
    try:
        print("direct call:", analyzer._gemini_generate("Reply with the single word OK.", key)[:80])
    except Exception as e:
        print("direct call FAILED:", type(e).__name__, str(e)[:300])
    print("_call_gemini_prompt:", analyzer._call_gemini_prompt("Reply with the single word OK.", key))
    return 0


if __name__ == "__main__":
    sys.exit(main())
