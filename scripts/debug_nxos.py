"""
一時デバッグ: NX-OS追加とNVDキー不良対策の動作確認。確認後に削除する。
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import requests  # noqa: E402

import analyzer  # noqa: E402


def main():
    nvd_key = os.environ.get("NVD_API_KEY")
    cid, csec = os.environ.get("PSIRT_CLIENT_ID"), os.environ.get("PSIRT_CLIENT_SECRET")

    print("== 1. NVD invalid key -> status code")
    r = requests.get(analyzer.NVD_API_BASE, params={"keywordSearch": "NX-OS", "resultsPerPage": 1},
                     headers={"apiKey": "00000000-0000-0000-0000-000000000000"}, timeout=60)
    print("  raw status with bogus key:", r.status_code, r.headers.get("message", "")[:120])
    res = analyzer.search_cve_by_keyword("NX-OS", results_limit=5, api_key="00000000-0000-0000-0000-000000000000")
    print("  search_cve_by_keyword with bogus key ->", res if isinstance(res, dict) else f"{len(res)} rows (recovered)")
    res = analyzer.search_cve_by_keyword("NX-OS", results_limit=5, api_key=(nvd_key or "") + "\n")
    print("  with valid key + trailing newline ->", res if isinstance(res, dict) else f"{len(res)} rows")

    print("== 2. NVD \"NX-OS\" via collect_nvd_vendor_rows")
    rows = analyzer.collect_nvd_vendor_rows('"NX-OS"', version_extractor=analyzer._extract_nxos_versions,
                                            api_key=nvd_key, results_limit=200, include_kev_epss=False)
    if isinstance(rows, dict):
        print("  ERROR", rows)
    else:
        print("  rows:", len(rows), "date range:", rows[-1]["date"] if rows else None, "->", rows[0]["date"] if rows else None)
        for r in rows[:4]:
            print("   ", r["date"], r["id"], "|", r["versions"][:60], "|", r["headline_en"][:90])
        no_ver = sum(1 for r in rows if r["versions"].startswith("("))
        print("  rows without detected version:", no_ver)

    print("== 3. Cisco PSIRT")
    if cid and csec:
        for label, fn in [
            ("product 'Cisco NX-OS Software'", lambda: analyzer.fetch_cisco_psirt_by_product("Cisco NX-OS Software", cid, csec)),
            ("OSType nxos 10.2(5)", lambda: analyzer.fetch_cisco_psirt_by_os_version("nxos", "10.2(5)", cid, csec)),
            ("OSType nxos 9.3(10)", lambda: analyzer.fetch_cisco_psirt_by_os_version("nxos", "9.3(10)", cid, csec)),
        ]:
            out = fn()
            if isinstance(out, dict):
                print(f"  {label}: ERROR {str(out)[:200]}")
            else:
                print(f"  {label}: {len(out)} advisories; latest:",
                      sorted((a.get('firstPublished') or '')[:10] for a in out)[-3:] if out else [])
        merged = analyzer.search_vendor_bugs_with_psirt(
            '"NX-OS"', version_extractor=analyzer._extract_nxos_versions, nvd_api_key=nvd_key,
            results_limit=200, include_kev_epss=False, psirt_os_type="nxos", psirt_product="Cisco NX-OS Software",
            cisco_psirt_client_id=cid, cisco_psirt_client_secret=csec)
        if isinstance(merged, dict):
            print("  merged ERROR", merged)
        else:
            psirt_only = [r for r in merged if not r["source"].startswith("NVD")]
            print("  merged rows:", len(merged), "of which PSIRT-only:", len(psirt_only))
    else:
        print("  PSIRT keys not set")
    return 0


if __name__ == "__main__":
    sys.exit(main())
