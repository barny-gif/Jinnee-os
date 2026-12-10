"""Big-print labels to the site, so the owner prints them with one button on the packing list.
For every parcel uploaded to the carrier after the switch-on moment: label_pdf (the carrier gives a label ONCE and marks the
parcel printed) → label_big.compose (100x150 mm sticker) → saved in brain/labels/<order>.pdf → POST /api/ecom/label.
The file is saved before the upload, so a failed upload is retried from disk next round and never asks the carrier again.
Switch: GLS_BIG_LABEL=yes (off by default). Only parcels uploaded after the first round with the switch on
(brain/label_big_start.json) are handled. State: brain/label_big.json, one entry per order.
Note: a printed parcel can no longer be deleted through the API; a correction then needs a new label (see the PR)."""
import os, sys, json, time, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import requests
from cbase import ConnectorError, need

BRAIN = pathlib.Path(__file__).resolve().parent.parent / "brain"
STATE, START, DIR = BRAIN / "label_big.json", BRAIN / "label_big_start.json", BRAIN / "labels"

def _on(): return os.getenv("GLS_BIG_LABEL", "").strip().lower() == "yes"

def _read(p, default):
    try: return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError): return default

def _write(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp"); tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8"); tmp.replace(p)

def _ts(iso):
    try:
        import datetime as dt
        return dt.datetime.fromisoformat(str(iso)).timestamp()
    except ValueError: return None

def _safe(order): return "".join(c for c in str(order) if c.isalnum() or c in "-_") or "order"

def upload(order, pdf):
    site, secret = need("ECOM_SITE_URL", "ECOM_INGEST_SECRET")
    if not site.lower().startswith("https://"): raise ConnectorError("[label to site] ECOM_SITE_URL must start with https://")
    try:
        r = requests.post(site.rstrip("/") + "/api/ecom/label", headers={"x-ecom-secret": secret}, timeout=30,
                          data={"order": order}, files={"file": (_safe(order) + ".pdf", pdf, "application/pdf")})
    except requests.RequestException as e:
        raise ConnectorError(f"[label to site] the site did not answer: {type(e).__name__}")
    if not r.ok: raise ConnectorError(f"[label to site] the site answered {r.status_code}")

def run(uploaded, now=None, gls=None, big=None, send=upload):
    """uploaded: brain/gls_uploaded.json. → {"enabled", "made", "sent", "skipped", "errors"} (order numbers only)."""
    out = {"enabled": _on(), "made": [], "sent": [], "skipped": [], "errors": []}
    if not out["enabled"]: return out
    now = now or time.time()
    start = _read(START, {}).get("at")
    if start is None: start = now; _write(START, {"at": now})
    state = _read(STATE, {})
    if gls is None: from gls import ops as gls
    if big is None: import label_big as big
    for order, entry in uploaded.items():
        if not str(order).startswith("#") or not isinstance(entry, dict) or not entry.get("parcel_id"): continue
        rec = state.get(order) or {}
        if rec.get("state") in ("sent", "skipped"): continue
        if not rec:
            at = _ts(entry.get("at"))
            if at is None or at < start: continue
        path = DIR / (_safe(order) + ".pdf")
        try:
            if not path.exists():
                raw = gls.label_pdf(entry["parcel_id"])  # once only: the carrier now counts it printed
                try: pdf, _ = big.compose(raw)
                except ConnectorError as e:
                    state[order] = {"state": "skipped", "parcel_id": entry["parcel_id"], "why": str(e), "at": now}
                    out["skipped"].append(order); _write(STATE, state); continue
                path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(pdf); out["made"].append(order)
            send(order, path.read_bytes())
            state[order] = {"state": "sent", "parcel_id": entry["parcel_id"], "at": now}; out["sent"].append(order)
        except ConnectorError as e:
            tries = rec.get("tries", 0) + 1  # a label the carrier will not give (e.g. printed by hand) is left after 3 tries
            st = "made" if path.exists() else ("skipped" if tries >= 3 else "error")
            state[order] = {"state": st, "parcel_id": entry["parcel_id"], "tries": tries, "at": now, "why": str(e)}
            (out["skipped"] if st == "skipped" else out["errors"]).append(f"{order}: {e}")
        _write(STATE, state)
    return out
