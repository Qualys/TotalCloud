"""run_sync(): pull a fresh posture snapshot for TODAY and store it (idempotent).

Flow
----
1. Load creds → mint a gateway JWT.
2. Enumerate cloud accounts (paged per-CSP connector lists). CSPM only — no Kubernetes/KSPM.
3. Fetch each account's paged posture and the passing and failing resources for eligible controls.
4. Save each account's posture and resources together, then prune >30 days.

User-driven (the Refresh button). Reaching the pagination limit on a required fetch stops the
refresh. A module lock makes overlapping refreshes safe.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, date
from typing import Callable, Dict, List, Optional

import db
import qualys

logger = logging.getLogger("sync")

_SYNC_LOCK = threading.Lock()
_STATE: Dict[str, object] = {"running": False, "progress": "", "started_at": None, "error": None}

# Full pass+fail coverage: fetch resources for EVERY control that has any (total>0), not just
# failing ones. The cap is a runaway backstop far above the real per-CSP control count (~500).
MAX_CONTROLS_FOR_RESOURCES = 3000
KUBERNETES = qualys.KUBERNETES


def sync_state() -> Dict[str, object]:
    return dict(_STATE)


def is_running() -> bool:
    return bool(_STATE.get("running"))


def _set(progress: str) -> None:
    _STATE["progress"] = progress
    logger.info("sync: %s", progress)


def run_sync(progress_cb: Optional[Callable[[str], None]] = None) -> Dict:
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "skipped": True, "reason": "A refresh is already in progress."}
    _STATE.update({"running": True, "progress": "starting", "started_at": datetime.now().isoformat(), "error": None})

    def report(msg: str) -> None:
        _set(msg)
        if progress_cb:
            progress_cb(msg)

    try:
        creds = db.get_creds()
        if not creds:
            raise qualys.QualysError("No Qualys credentials configured.")
        report("Authenticating with Qualys gateway…")
        gw, jwt = qualys.mint_jwt(creds["gateway_url"], creds["username"], creds["password"])

        report("Enumerating cloud accounts…")
        accounts = qualys.enumerate_accounts(gw, jwt)
        # CSPM-only: we deliberately do NOT append the synthetic KUBERNETES account — this dashboard
        # covers cloud posture (AWS/Azure/GCP CSPM) only. The kspm_* helpers stay in qualys.py unused.
        db.upsert_account_names(accounts)  # capture id→alias so the UI can show "name (account-id)"

        snapshot_date = date.today().isoformat()
        db.set_setting("last_sync_accounts", str(len(accounts)))
        db.set_setting("demo_mode", "0")

        # Publish each account only after its paginated fetches finish. The dashboard
        # can show completed accounts while the rest of the refresh is still running.
        total_p = total_r = 0
        control_idx_cache: Dict[str, Dict] = {}
        resource_providers = set()
        n = len(accounts)

        for i, acct in enumerate(accounts, 1):
            csp, account_id = acct["csp"], acct["id"]
            report(f"Posture [{i}/{n}] {csp} · {account_id}")
            prows, scanned = _collect_posture(gw, jwt, csp, account_id, control_idx_cache)
            if not prows:
                continue
            rrows = None
            if scanned:
                report(f"Resources [{i}/{n}] {csp} · {account_id}")
                rrows = _collect_resources(gw, jwt, csp, account_id, scanned)
                resource_providers.add(csp)
            counts = db.write_account_snapshot(snapshot_date, account_id, csp, prows, rrows)
            total_p += counts["posture_rows"]
            total_r += counts["resource_rows"]
            db.set_setting("last_sync", datetime.now().isoformat())

        # Qualys's OWN asset tags live on the resource-INVENTORY API (the evaluations
        # response carries only the provider's cloudTags), which is keyed by resource TYPE and spans
        # all accounts — so it runs once per CSP, after the refresh has written the rows whose resource
        # types tell us which inventory endpoints to call. Best-effort: failures leave tags blank.
        for csp in sorted(resource_providers):
            _attach_qualys_tags(gw, jwt, csp, snapshot_date, report)

        pruned = db.prune()
        db.set_setting("last_sync", datetime.now().isoformat())

        summary = {"ok": True, "date": snapshot_date, "accounts": n,
                   "posture_rows": total_p, "resource_rows": total_r, "pruned": pruned}
        report("Done")
        return summary
    except Exception as e:  # noqa: BLE001
        _STATE["error"] = str(e)
        raise
    finally:
        _STATE["running"] = False
        _SYNC_LOCK.release()


def _attach_qualys_tags(gw: str, jwt: str, csp: str, snapshot_date: str, report) -> int:
    """Pass 3 — join inventory-sourced tags (Qualys asset tags, plus cloud tags for the resource
    types the evaluations response omits them for) onto this snapshot's rows, one call per
    resource type. The type list comes from the rows pass 2 just wrote (the inventory endpoint uses
    the same enum, e.g. SNS_TOPIC, that the evaluation payload reports). Types with no inventory
    endpoint answer 400 and are skipped."""
    types = db.distinct_resource_types_for_csp(csp, snapshot_date)
    tagged = 0
    for k, rtype in enumerate(types, 1):
        report(f"Qualys tags · {csp} [{k}/{len(types)}]")
        try:
            mapping = qualys.resource_inventory_tags(gw, jwt, csp, rtype)
            if mapping:
                tagged += db.update_inventory_tags(snapshot_date, csp, rtype, mapping)
        except Exception as e:  # noqa: BLE001
            logger.info("qualys-tag pass skipped %s/%s: %s", csp, rtype, e)
    logger.info("qualys tags: %s → %d rows tagged across %d types", csp, tagged, len(types))
    return tagged


def _collect_posture(gw: str, jwt: str, csp: str, account_id: str,
                     control_idx_cache: Dict[str, Dict]):
    """Fetch one account's control posture. Returns (posture_rows, scanned) where
    `scanned` identifies controls with resources, up to the per-account control limit.
    Other posture fetch errors skip the account, but a pagination limit stops the refresh."""
    posture_rows: List[Dict] = []
    scanned: List[tuple] = []

    if csp not in control_idx_cache:
        control_idx_cache[csp] = qualys.cspm_control_index(gw, jwt, csp)
        db.upsert_control_meta(csp, control_idx_cache[csp])  # capture remediation guidance
    catalog = control_idx_cache[csp]
    try:
        evals = qualys.cspm_posture(gw, jwt, csp, account_id)
    except qualys.PaginationLimitError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("posture fetch failed for %s/%s: %s — skipping account", csp, account_id, e)
        return [], []

    for raw_ev in evals:
        ev = qualys.parse_posture_eval(raw_ev)
        cid = ev["control_id"]
        if not cid:
            continue
        meta = catalog.get(cid, {})
        criticality = meta.get("criticality") or ev["criticality"]
        posture_rows.append({
            "account": account_id, "csp": csp, "control_id": cid,
            "control_name": meta.get("control_name") or ev["control_name"] or f"Control {cid}",
            "criticality": criticality, "service": meta.get("service") or ev["service"],
            "policies": meta.get("policies") or [],
            "passed": ev["passed"], "failed": ev["failed"], "total": ev["total"],
        })
        if ev["total"] > 0 and len(scanned) < MAX_CONTROLS_FOR_RESOURCES:
            scanned.append((cid, criticality))
    return posture_rows, scanned


def _collect_resources(gw: str, jwt: str, csp: str, account_id: str, scanned: List[tuple]):
    """Fetch resources for one account's scanned controls.
    Stores BOTH passing and failing resources for full pass/fail coverage. Cloud tags ride along
    here; Qualys's own asset tags are attached after the account snapshots are saved."""
    resource_rows: List[Dict] = []
    for cid, criticality in scanned:
        try:
            raw_resources = qualys.cspm_posture_resources(gw, jwt, csp, account_id, cid)
        except qualys.PaginationLimitError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("resource fetch failed %s/%s/%s: %s", csp, account_id, cid, e)
            raw_resources = []
        for raw_res in raw_resources:
            res = qualys.parse_resource(raw_res)
            resource_rows.append({
                "account": account_id, "csp": csp, "control_id": cid,
                "resource_id": res["resource_id"] or f"{res['resource_type']}:{account_id}",
                "resource_type": res["resource_type"], "region": res["region"],
                "criticality": criticality, "result": res["result"] or "FAIL",
                "first_evaluated": res["first_evaluated"], "last_evaluated": res["last_evaluated"],
                "date_fixed": res["date_fixed"], "date_reopen": res["date_reopen"],
                "prev_result": res["prev_result"],
                "evidence_json": res["evidences"],
                "tags_json": res["tags"],          # cloud provider tags (cloudTags)
            })
    return resource_rows
