#!/usr/bin/env python3
"""Qualys Posture Dashboard — connectivity / data diagnostic.

Run this on the SAME machine where the dashboard is installed, using the SAME credentials you
saved in the app. It reuses the app's own Qualys client and reports, per account, exactly where
the data becomes empty — and surfaces any HTTP error the normal Refresh silently skips.

    cd qualys-posture-dashboard
    python3 diagnose.py            # uses the creds already saved in the app

It prints NO passwords or tokens. Share the output (it contains only account ids + counts).
"""
from __future__ import annotations
import json
import os
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "backend"))

import db          # noqa: E402
import qualys      # noqa: E402


def _raw(gw: str, jwt: str, path: str):
    """Raw GET that RETURNS (http_status, parsed_or_text) — does not swallow errors."""
    req = urllib.request.Request(gw + path, headers={"Authorization": "Bearer " + jwt,
                                                     "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=45, context=qualys._ssl_ctx(gw)) as r:
            body = r.read().decode()
        try:
            return r.status, json.loads(body) if body.strip() else {}
        except json.JSONDecodeError:
            return r.status, body[:300]
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read().decode()[:300]
        except Exception:  # noqa: BLE001
            return e.code, "<no body>"
    except urllib.error.URLError as e:
        return 0, f"URLError: {e.reason}"


def main() -> int:
    creds = db.get_creds()
    if not creds:
        print("No credentials saved in the app. Open the dashboard → Settings → enter credentials first.")
        return 2

    print("Gateway input :", creds.get("gateway_url"))
    try:
        gw, jwt = qualys.mint_jwt(creds["gateway_url"], creds["username"], creds["password"])
    except Exception as e:  # noqa: BLE001
        print("AUTH FAILED  :", e)
        return 1
    print("Resolved GW  :", gw)
    print("Auth         : OK (JWT minted)\n")

    accounts = qualys.enumerate_accounts(gw, jwt)
    print(f"Accounts enumerated from connectors: {len(accounts)}")
    by_csp: dict = {}
    for a in accounts:
        by_csp.setdefault(a["csp"], []).append(a)
    for csp, lst in by_csp.items():
        print(f"  {csp}: {len(lst)}  e.g. {', '.join(x['id'] for x in lst[:3])}")
    print()

    # control catalog per CSP
    for csp in sorted(by_csp):
        ctrls = qualys.fetch_cspm_controls(gw, jwt, csp)
        print(f"Controls catalog {csp}: {len(ctrls)}")
    print()

    # posture per account — THE key check. Non-empty here => the dashboard should have data.
    grand = 0
    print("Posture (evaluations) per account:")
    for a in accounts:
        csp, aid = a["csp"], a["id"]
        path = f"/cloudview-api/rest/v1/{csp.lower()}/evaluations/{aid}?pageSize=5&pageNo=0"
        code, body = _raw(gw, jwt, path)
        if isinstance(body, dict):
            content = body.get("content")
            total = body.get("totalElements")
            n = len(content) if isinstance(content, list) else "?"
            print(f"  [{csp}] {aid}: HTTP {code}  page_items={n}  totalElements={total}")
            if isinstance(total, int):
                grand += total
        else:
            print(f"  [{csp}] {aid}: HTTP {code}  body={body}")
    print(f"\nTOTAL evaluations across accounts (sampled totalElements): {grand}")
    print("\nInterpretation:")
    print("  * totalElements > 0 everywhere but dashboard empty -> app/storage bug (share this output).")
    print("  * totalElements = 0 everywhere -> no CSPM posture data for these connectors:")
    print("      - the connectors likely have ONLY AssetView enabled (not CSPM / Cloud Security")
    print("        Posture Management), OR CSPM is enabled but no evaluation has run yet.")
    print("      - In Qualys TotalCloud, confirm CSPM is ON for these connectors and a scan completed.")
    print("  * HTTP 401/403 -> the user lacks CloudView/CSPM API access (entitlement/role).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
