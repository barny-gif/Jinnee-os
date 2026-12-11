"""Shop -> the admin site (jinnee-os.com). Sends the last days' orders (plus older ones up to OPEN_DAYS while still open) with their payment, invoice and parcel state, and the
product list, the store's visitors and the Shopify app's scopes. It reads Shopify, Billingo, MyGLS tracking (each parcel at most
hourly, state in brain/gls_status.json) and brain/gls_uploaded.json. Its one write: when GLS has picked a parcel up, the order is
marked fulfilled in Shopify with the parcel number, without e-mailing the customer (owner, 2026-10-15), once per order
(brain/shopify_fulfilled.json); only when really sending, never in a dry run. OFF unless SHOPIFY_AUTO_FULFILL=yes, and once on
it only fulfills parcels picked up after it was switched on (brain/shopify_fulfill_start.json; SHOPIFY_FULFILL_SINCE back-fills).
The site never calls this machine.
Customer contact data (name, e-mail, phone, addresses) is sent too, in a separate "private" block per order: the owner decided
on 2026-10-12 that it may live in the site's protected table. It goes nowhere else: this file never prints or logs it, and the
CLI only ever shows counts. The order note is not fetched.
Product costs tab (owner, 2026-10-23): products carry `unit_cost` (Shopify "Cost per item", inventory item, asked hourly;
when that is empty, the owner's procurement price from brain/unit_costs.json, with `unit_cost_source` shopify / owner) and
`image_url` (the product photo, 2026-10-28); ECOM_UNIT_COST_FALLBACK=no / ECOM_PRODUCT_IMAGES=no switch these two off;
orders carry `shipping_paid`, `discounts` (automatic discounts too, from discount_allocations) and `payment_type`; and two daily
aggregates go with them, with no personal data at all: `sales_daily` and `product_sales_daily`. Each round sends the last DAYS
days (from the orders already read); the full history (ECOM_HISTORY_DAYS, default 180) goes once a day (brain/ecom_sales_history.json).
Not revenue, so left out of the aggregates: cancelled, test, refunded / voided, 0 Ft, and orders carrying one of the owner's
not-revenue tags (config/business.yaml shop.not_revenue_tags, e.g. test / gift / barter). A partially refunded order counts with the refunded money and units taken off.
Dry run by default.
CLI: python3 connectors/ecom_sync.py push              (says what WOULD be sent: counts only)
     python3 connectors/ecom_sync.py push --history yes (dry run with the full sales history: totals per month only)
     python3 connectors/ecom_sync.py push --send yes
     python3 connectors/ecom_sync.py loop              (push every ECOM_SYNC_SECONDS, default 60)
A round whose payload equals the last one the site took is not sent (keep-alive every 30 min, at night every 2 h);
ECOM_SYNC_SKIP_UNCHANGED=no turns that off."""
import sys, os, re, json, math, time, pathlib, datetime as dt, importlib.util
import requests
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from cbase import ConnectorError, need, run_cli, setting
import business
import order_checks
import order_auto
import label_print
import complaints
import cod_paid
import cod_invoice_paid
import gls_ledger
import order_events
import site_commands
import bill_watch
LEDGER_EVERY = 3600  # seconds between two reads of the carrier's mails
_ledger_try = {"at": 0.0}

def _load(name):
    spec = importlib.util.spec_from_file_location(f"sync_{name}", HERE / name / "ops.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m

ORDER_FIELDS = ("id,name,created_at,total_price,currency,financial_status,fulfillment_status,cancelled_at,line_items,fulfillments,"
                "payment_gateway_names,shipping_lines,test,email,phone,shipping_address,billing_address,tags,total_discounts,refunds")
# The sales history: amounts, lines, refunds and the not-revenue tags only. No customer field is asked for (no email, phone,
# addresses, customer, note), so none can reach the aggregates.
HISTORY_FIELDS = ("id,created_at,total_price,currency,financial_status,cancelled_at,test,tags,line_items,shipping_lines,"
                  "payment_gateway_names,total_discounts,refunds")
HISTORY_DAYS = "180"   # default; ECOM_HISTORY_DAYS overrides (read_all_orders is on, so older than 60 days is readable)
HISTORY = HERE.parent / "brain" / "ecom_sales_history.json"  # when the full history last reached the site
HISTORY_EVERY = 86400  # the full history goes once a day; every round sends the last DAYS days
HISTORY_RETRY = 600    # after a failed full-history round, the next try waits 10 minutes
HISTORY_PAGES = 200    # at most 200 x 250 orders
BANK = ("bank deposit", "átutal", "atutal", "wire", "bank transfer")  # the same words as order_flow.payment_method
COST_TTL = 3600  # Shopify "Cost per item" is asked once an hour
_cost_cache = {"at": 0.0, "costs": None}
_hist_try = {"at": 0.0}
PRODUCT_FIELDS = "id,title,status,variants,image,images"  # image / images: the product photo's URL only (no customer data)
# The owner's procurement price per Shopify product id (owner, 2026-10-27/28), used when Shopify's "Cost per item" is empty.
# Live store: brain/ (not in git: purchase prices are business data). Format: config/unit_costs.example.json.
UNIT_COSTS = HERE.parent / "brain" / "unit_costs.json"
IMAGE_MAX = 2000  # longest image URL sent
ADDRESS_KEYS = ("name", "company", "address1", "address2", "zip", "city", "province", "country_code", "phone")
COD = ("cash on delivery", "cod", "utánvét", "utanvet")  # the same words as order_flow.COD
DAYS = "7"   # the owner asked for the last 7 days only; Shopify gives 60 without read_all_orders
OPEN_DAYS = "30"  # an older order still goes while it is open (not delivered, no invoice, or not paid): a COD parcel often takes longer than 7 days (2026-10-20)
PAGE = 250   # Shopify's largest page; more than this in the window is reported, not silently cut
BILL_TTL = 300  # Billingo is asked every 5 minutes, not every round
UPLOADED = HERE.parent / "brain" / "gls_uploaded.json"  # order name -> parcel id, or {"parcel_id", "cod_amount", "at"}
ACTIONS = False  # the site keeps its step buttons switched off until the command runner says otherwise
GLS_STATUS = HERE.parent / "brain" / "gls_status.json"  # order name -> parcel id, parcel number, GLS state, when last asked
GLS_TTL = 3600       # a parcel is asked from GLS at most once an hour
GLS_RETRY = 600      # after a failed GLS call, wait 10 minutes before asking again
GLS_FINAL = ("delivered", "returned")  # never asked again
HIGHLIGHTS = HERE.parent / "brain" / "highlights.json"  # id -> {order_name, title, note, trigger, complaint_id, created, done}: the Overview's "Kiemelt figyelés"
MANUAL_KINDS = ("emag", "barter", "influencer", "gift", "test")
# An exchange parcel (replacement sent, wrong item taken back by the courier). The site must know the kind before it is sent
# (its table checks the kind): ECOM_EXCHANGE_KIND=yes once the site accepts 'exchange'; until then it goes as before.
EXCHANGE = "exchange"

def _manual_kinds():
    return MANUAL_KINDS + ((EXCHANGE,) if os.getenv("ECOM_EXCHANGE_KIND", "").strip().lower() == "yes" else ())
FULFILLED = HERE.parent / "brain" / "shopify_fulfilled.json"  # order name -> {order_id, tracking, at, fulfillment_id} or {..., error, tried}
FULFILL_RETRY = 1800  # a failed Shopify fulfillment is tried again after 30 minutes, not every round
PICKED_UP = ("handed_to_gls", "in_transit", "out_for_delivery", "delivered", "returned", "problem")  # GLS had the parcel
# When automatic fulfillment was first switched on: only parcels GLS picked up at or after this moment are fulfilled, so turning
# it on never back-fills older orders. SHOPIFY_FULFILL_SINCE (ISO date/time) in .env is the explicit way to ask for older ones.
FULFILL_START = HERE.parent / "brain" / "shopify_fulfill_start.json"
PAY_TTL = 3600  # the Payments tab (bank accounts, paid / open / overdue invoices) is asked from Billingo once an hour
_bill_cache = {"at": 0.0, "days": None, "docs": None}
_pay_cache = {"at": 0.0, "data": None}
_gls_fail = {"at": 0.0, "error": None}

def _try(label, fn):
    try: return fn(), None
    except ConnectorError as e: return None, f"[{label}] {e}"

def _uploaded():
    try: return json.loads(UPLOADED.read_text(encoding="utf-8"))
    except (OSError, ValueError): return {}

def _manual_parcels(uploaded, shipping):
    """Parcels outside Shopify (eMAG, influencer / barter packages) for the site's packing queue: reference, kind, contents,
    COD and GLS state. No address, name or phone: those never leave parcel_manual. Older records carry no contents ("")."""
    out = []
    for ref, entry in uploaded.items():
        if ref.startswith("#"): continue  # Shopify orders go in "orders"
        rec = entry if isinstance(entry, dict) else {"parcel_id": entry}
        info = rec.get("manual") or {}
        channel = "emag" if ref.lower().startswith("emag") else "manual"
        kinds = _manual_kinds()
        kind = (info.get("kind") or "").lower()
        if kind not in kinds:  # records from before 2026-10-30: the kind is the reference's first word
            kind = "emag" if channel == "emag" else next((k for k in kinds if ref.lower().startswith(k)), "barter")
        s = shipping.get(ref) or {}
        out.append({"ref": ref, "channel": channel, "kind": kind, "items": info.get("items") or "",
                    "cod_amount": float(rec.get("cod_amount") or 0), "uploaded_at": rec.get("at"), "parcel_id": rec.get("parcel_id"),
                    "gls_state": s.get("state"), "handed_at": s.get("handed_at"), "delivered_at": s.get("delivered_at")})
    return out

def _highlights():
    """brain/highlights.json for the Overview. The site never reopens an item the owner closed there."""
    try: d = json.loads(HIGHLIGHTS.read_text(encoding="utf-8"))
    except FileNotFoundError: return []
    if not isinstance(d, dict): raise ConnectorError("[highlights] brain/highlights.json is not an object")
    return [{"id": k, "order_name": v.get("order_name"), "title": v.get("title"), "note": v.get("note"), "trigger": v.get("trigger"),
             "complaint_id": v.get("complaint_id"), "created_on": v.get("created"), "done": bool(v.get("done")),
             "owner_only": bool(v.get("owner_only"))}  # the owner's private bill (connectors/bill_watch.py): the partner never sees it
            for k, v in d.items() if isinstance(v, dict)]

def _invoices(bill, days, now):
    """Billingo's list, at most BILL_TTL old. A failed call is never cached: unknown stays unknown until it answers."""
    c = _bill_cache
    if c["docs"] is not None and c["days"] == days and now - c["at"] < BILL_TTL: return c["docs"], None
    docs, err = _try("Billingo invoices", lambda: bill.list_invoices(days=str(int(days) + 7)))
    if docs is not None: c.update(at=now, days=days, docs=docs)
    return docs, err

def _billing(bill, now):
    """The Payments tab, at most PAY_TTL old. None = Billingo did not answer: the site keeps what it has (never zero).
    Holds no partner data: invoice and order numbers, dates, totals, and the bank account's name and last 4 characters."""
    c = _pay_cache
    if c["data"] is not None and now - c["at"] < PAY_TTL: return c["data"], None
    data, err = _try("Billingo payments", bill.payments)
    if data is None: return None, err
    c.update(at=now, data={**data, "checked_at": _iso(now)})
    return c["data"], None

def _invoice(name, invoices):
    """unknown = Billingo did not answer (never shown as 'no invoice'). '#1001' must not match a comment about '#10015'."""
    if invoices is None: return {"state": "unknown", "number": None, "paid": None}
    inv = next((i for i in invoices if name and re.search(re.escape(name) + r"(?!\d)", i.get("comment") or "")), None)
    if not inv: return {"state": "none", "number": None, "paid": None}
    return {"state": "draft" if inv.get("type") == "draft" else "issued", "number": inv.get("number") or None, "paid": inv.get("paid")}

def _label(entry):
    """What went to MyGLS. Old entries hold only the parcel id (or True): the COD amount of those is not known, so it is not sent,
    and the site shows 'check payment mode' instead of guessing."""
    if not entry: return {"state": "none", "parcel_id": None}
    if isinstance(entry, dict):
        out = {"state": "uploaded", "parcel_id": str(entry["parcel_id"]) if entry.get("parcel_id") not in (None, True) else None}
        if isinstance(entry.get("cod_amount"), (int, float)): out["cod_amount"] = float(entry["cod_amount"])
        if entry.get("at"): out["sent_at"] = entry["at"]
        return out
    return {"state": "uploaded", "parcel_id": None if entry is True else str(entry)}

def _parcel_id(entry):
    pid = entry.get("parcel_id") if isinstance(entry, dict) else entry
    return None if pid in (None, True, "") else str(pid)

def _shipping(uploaded, gls, now):
    """GLS state per uploaded order, kept in brain/gls_status.json. Each parcel is asked at most once an hour, never again once
    delivered or returned. A failed call keeps the stored state (unknown stays unknown) and is retried after GLS_RETRY.
    A replaced label (new parcel id) starts over."""
    try: state = json.loads(GLS_STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError): state = {}
    if now - _gls_fail["at"] < GLS_RETRY: return state, _gls_fail["error"]
    numbers, changed = None, False
    try:
        for name, entry in uploaded.items():
            pid = _parcel_id(entry)
            if not pid: continue
            s = state.get(name) if (state.get(name) or {}).get("parcel_id") == pid else {"parcel_id": pid}
            if s.get("state") in GLS_FINAL or now - s.get("checked", 0) < GLS_TTL: state[name] = s; continue
            if not s.get("parcel_number"):
                if numbers is None: numbers = gls.parcel_numbers("30")
                s["parcel_number"] = numbers.get(pid)
            s.update(gls.classify(gls.statuses(s["parcel_number"])) if s["parcel_number"] else gls.classify([]))
            s["checked"] = int(now); s["checked_at"] = dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(timespec="seconds")
            state[name] = s; changed = True
    except ConnectorError as e:
        _gls_fail.update(at=now, error=f"[GLS tracking] {e}")
        return state, _gls_fail["error"]
    finally:
        if changed:
            GLS_STATUS.parent.mkdir(parents=True, exist_ok=True)
            tmp = GLS_STATUS.with_suffix(".tmp"); tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8"); tmp.replace(GLS_STATUS)
    _gls_fail.update(at=0.0, error=None)
    return state, None

def _ship_fields(s, is_cod, invoice):
    """What the site gets. 'delivered' only when GLS was asked: absent means the site keeps what it has."""
    if not s or not s.get("checked_at"): return {}
    out = {"shipping": {k: s.get(k) for k in ("state", "code", "text", "status_at", "handed_at", "delivered_at", "checked_at", "parcel_number")},
           "delivered": {"state": "yes" if s.get("state") == "delivered" else "no", "at": s.get("delivered_at")}}
    # COD: the invoice is due once the customer took the parcel (lessons 2026-10-13). A flag only: nothing is issued from here.
    out["cod_invoice_due"] = bool(is_cod and s.get("state") == "delivered" and invoice.get("state") == "none")
    return out

def _auto_fulfill():
    """OFF by default (owner, 2026-10-15): only SHOPIFY_AUTO_FULFILL=yes in .env switches the automatic Shopify fulfillment on."""
    return os.getenv("SHOPIFY_AUTO_FULFILL", "").strip().lower() == "yes"

def _iso(ts): return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds")

def _ts(value):
    """ISO date or date/time -> epoch seconds (a date or a time without zone counts as UTC); None if unreadable."""
    try: d = dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError: return None
    return (d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp()

def _fulfill_since(now, write=True):
    """→ (epoch seconds, error). SHOPIFY_FULFILL_SINCE wins (explicit back-fill); otherwise the moment recorded in
    brain/shopify_fulfill_start.json, written the first time this really runs with fulfillment switched on (a dry run
    only assumes 'now' and writes nothing)."""
    env = os.getenv("SHOPIFY_FULFILL_SINCE", "").strip()
    if env:
        t = _ts(env)
        return (t, None) if t is not None else (None, "[Shopify fulfillment] SHOPIFY_FULFILL_SINCE is not a date: nothing fulfilled")
    try:
        t = _ts(json.loads(FULFILL_START.read_text(encoding="utf-8"))["since"])
        if t is not None: return t, None
    except (OSError, ValueError, KeyError, TypeError): pass
    if not write: return now, None
    FULFILL_START.parent.mkdir(parents=True, exist_ok=True)
    FULFILL_START.write_text(json.dumps({"since": _iso(now), "note": "auto fulfillment switched on; older pickups are not back-filled"}), encoding="utf-8")
    return now, None

def _fulfilled():
    try: return json.loads(FULFILLED.read_text(encoding="utf-8"))
    except (OSError, ValueError): return {}

def _fulfillments(raw, shipping, shop, now, act=False):
    """Shopify fulfillment once GLS has picked the parcel up, with its parcel number, never e-mailing the customer.
    Never twice: an order already fulfilled in Shopify, or recorded in brain/shopify_fulfilled.json, is not sent again, and
    shop.fulfill only uses fulfillment orders that are still open. A failure is recorded and retried after FULFILL_RETRY.
    The site's not-revenue mark (e.g. barter / gift) is not visible from here: such orders are not skipped, only noted
    (they normally have no GLS label, so they never reach this point). act=False (dry run): nothing is sent or written, the
    names are only listed. → (record, errors, names fulfilled (or, in a dry run, to be fulfilled) in this round)"""
    done, errors, new, changed = _fulfilled(), [], [], False
    if raw is None or not _auto_fulfill(): return done, errors, new  # off by default: nothing is read, written or sent
    since, err = _fulfill_since(now, write=act)
    if err: return done, [err], new
    try:
        for o in raw:
            name = o.get("name") or ""
            s = (shipping or {}).get(name) or {}
            rec = done.get(name) or {}
            if rec.get("at") or o.get("cancelled_at"): continue
            if (o.get("fulfillment_status") or "") == "fulfilled": continue  # done in Shopify by hand: nothing to do
            if not (s.get("handed_at") or s.get("state") in PICKED_UP) or not s.get("parcel_number"): continue
            # Picked up before fulfillment was switched on (or pickup time unknown): never back-filled unless SHOPIFY_FULFILL_SINCE asks
            handed = _ts(s["handed_at"]) if s.get("handed_at") else None
            if handed is None or handed < since: continue
            if rec.get("error") and now - rec.get("tried", 0) < FULFILL_RETRY: errors.append(rec["error"]); continue
            if not act: new.append(name); continue
            kind = any(c.get("field") == "kind" for c in order_checks.check(o))
            if kind: print(f"ecom sync: {name} may be barter / influencer / gift / test (0 Ft or test order); fulfilled anyway, the site mark is not visible here", flush=True)
            try:
                out = shop.fulfill(str(o["id"]), s["parcel_number"], confirm="yes")
            except ConnectorError as e:
                done[name] = {"order_id": str(o["id"]), "tracking": s["parcel_number"], "error": f"[Shopify fulfillment {name}] {e}", "tried": int(now)}
                errors.append(done[name]["error"]); changed = True; continue
            done[name] = {"order_id": str(o["id"]), "tracking": s["parcel_number"], "fulfillment_id": out.get("fulfillment_id") or None,
                          "already": bool(out.get("already")), "at": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(timespec="seconds")}
            changed = True
            if not out.get("already"): new.append(name)
    finally:
        if changed:
            FULFILLED.parent.mkdir(parents=True, exist_ok=True)
            tmp = FULFILLED.with_suffix(".tmp"); tmp.write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding="utf-8"); tmp.replace(FULFILLED)
    return done, errors, new

def _fulfill_fields(o, rec):
    """What the site shows on the 'Shopify: teljesítve' step: fulfilled when Shopify says so or this machine did it."""
    if (o.get("fulfillment_status") or "") == "fulfilled":
        tr = [t for f in o.get("fulfillments") or [] for t in (f.get("tracking_numbers") or [])]
        return {"state": "fulfilled", "tracking": (rec or {}).get("tracking") or (tr[0] if tr else None), "at": (rec or {}).get("at"), "by": "shopify" if not (rec or {}).get("at") else "auto", "error": None}
    if (rec or {}).get("at"): return {"state": "fulfilled", "tracking": rec.get("tracking"), "at": rec["at"], "by": "auto", "error": None}
    if (rec or {}).get("error"): return {"state": "failed", "tracking": rec.get("tracking"), "at": None, "by": None, "error": rec["error"]}
    return {"state": "pending", "tracking": None, "at": None, "by": None, "error": None}

def _address(a):
    return {k: a.get(k) for k in ADDRESS_KEYS if a.get(k)} if isinstance(a, dict) and a else None

def _private(o):
    sh, b = o.get("shipping_address") or {}, o.get("billing_address") or {}
    return {"customer_name": sh.get("name") or b.get("name") or None, "email": o.get("email") or None,
            "phone": sh.get("phone") or o.get("phone") or b.get("phone") or None,
            "shipping_address": _address(sh), "billing_address": _address(b)}

def _money(v):
    """A Shopify amount (string) -> float; unreadable, negative or not finite -> 0 (the site refuses negative amounts)."""
    try: x = float(v or 0)
    except (TypeError, ValueError): return 0.0
    return x if math.isfinite(x) and x > 0 else 0.0

def _alloc(x):
    """Discount on a line: an automatic or order-level discount is only in discount_allocations (total_discount stays 0 for it)."""
    return sum(_money(a.get("amount")) for a in x.get("discount_allocations") or [])

def _line_off(l): return _alloc(l) or _money(l.get("total_discount"))

def shipping_paid(o):
    """What the customer paid for shipping, after any shipping discount."""
    return round(sum(max(_money(s.get("price")) - _alloc(s), 0.0) for s in o.get("shipping_lines") or []), 2)

def discounts(o):
    """All discounts of the order: per line (automatic ones included) and on shipping; total_discounts only if nothing is allocated."""
    d = sum(_line_off(l) for l in o.get("line_items") or []) + sum(_alloc(s) for s in o.get("shipping_lines") or [])
    return round(d or _money(o.get("total_discounts")), 2)

def payment_type(o):
    """card / bank_transfer / cod. The gateway decides; a pending order with no known gateway is COD (team rule). None = unknown."""
    g = " ".join(x for x in o.get("payment_gateway_names") or [] if x).lower()
    if any(c in g for c in COD): return "cod"
    if any(w in g for w in BANK): return "bank_transfer"
    if (o.get("financial_status") or "") == "pending": return "cod"
    return "card" if g else None

def _order(o, invoices, uploaded, shipping=None, fulfilled=None):
    name = o.get("name") or ""
    gateways = [g for g in o.get("payment_gateway_names") or [] if g]
    ships = o.get("fulfillments") or []
    is_cod = any(c in " ".join(gateways).lower() for c in COD); invoice = _invoice(name, invoices)
    return {**_ship_fields((shipping or {}).get(name), is_cod, invoice), "id": str(o["id"]), "name": name, "created_at": o.get("created_at"), "total": float(o.get("total_price") or 0),
            "shipping_paid": shipping_paid(o), "discounts": discounts(o), "payment_type": payment_type(o),
            "currency": o.get("currency"), "paid": o.get("financial_status"), "shipped": o.get("fulfillment_status") or "unfulfilled",
            "cancelled": bool(o.get("cancelled_at")),
            "payment_method": ", ".join(gateways) or None,
            "shipping_method": ", ".join(l.get("title") for l in o.get("shipping_lines") or [] if l.get("title")) or None,
            "is_cod": is_cod, "shopify_test": bool(o.get("test")),
            "shipped_at": min((f.get("created_at") for f in ships if f.get("created_at")), default=None),
            "tracking": [t for f in ships for t in (f.get("tracking_numbers") or [])],
            "invoice": invoice, "label": _label(uploaded.get(name)),
            "shopify_fulfillment": _fulfill_fields(o, (fulfilled or {}).get(name)),
            # what is missing before the draft / the label: field names only, never the data. Once the label is in MyGLS its
            # data was settled there (often fixed by hand on the label), so label problems are no longer shown for that order
            "checks": [p for p in order_checks.check(o) if not (uploaded.get(name) and p["step"] == "label")],
            "lines": [{"title": l.get("title"), "variant_id": str(l["variant_id"]) if l.get("variant_id") else None, "sku": l.get("sku") or None,
                       "qty": l.get("quantity", 1), "price": float(l.get("price") or 0)} for l in o.get("line_items") or []],
            "private": _private(o)}

def _closed(row):
    """Nothing left to happen: cancelled, or the parcel's journey is over (delivered / returned) and its invoice is issued and paid.
    Unknown (Billingo or GLS did not answer) counts as open, so the order keeps going to the site."""
    if row["cancelled"]: return True
    inv = row["invoice"]
    return (row.get("shipping") or {}).get("state") in GLS_FINAL and inv["state"] == "issued" and inv["paid"] == "paid"

def _in_window(o, since):
    return (_ts(o.get("created_at")) or 0) >= since

def _on(name):
    """A switch in .env that is ON unless set to 'no'."""
    return os.getenv(name, "").strip().lower() != "no"

def _image(p, v):
    """The variant's own photo if it has one, else the product's main photo: an https URL, or None (then the key is left out)."""
    src = None
    if v.get("image_id") is not None:
        src = next((i.get("src") for i in p.get("images") or [] if isinstance(i, dict) and i.get("id") == v["image_id"]), None)
    if not src: src = (p.get("image") or {}).get("src") if isinstance(p.get("image"), dict) else None
    return src if isinstance(src, str) and src.startswith("https://") and len(src) <= IMAGE_MAX else None

def _variants(p, costs=None, owner=None, images=True):
    """costs: inventory item id -> Shopify cost per item (None = not filled in Shopify). owner: product id -> the owner's
    procurement price (brain/unit_costs.json). Shopify's value wins; an empty Shopify cost falls back to the owner's price.
    No value from either, or Shopify could not be read: no unit_cost key at all, so the site keeps the cost it already has
    (sending null would wipe it). image_url likewise: left out when there is none."""
    out = []
    for v in p.get("variants") or []:
        row = {"variant_id": str(v["id"]), "product_id": str(p["id"]), "title": p.get("title"),
               "variant_title": None if (v.get("title") or "") == "Default Title" else v.get("title"), "sku": v.get("sku") or None,
               "price": float(v.get("price") or 0), "stock": v.get("inventory_quantity"), "status": p.get("status")}
        inv = str(v.get("inventory_item_id") or "")
        if costs is not None and inv in costs:
            if costs[inv] is not None: row.update(unit_cost=costs[inv], unit_cost_source="shopify")
            elif (owner or {}).get(str(p["id"])) is not None: row.update(unit_cost=owner[str(p["id"])], unit_cost_source="owner")
        img = _image(p, v) if images else None
        if img: row["image_url"] = img
        out.append(row)
    return out

def _owner_costs():
    """brain/unit_costs.json → {product id: HUF per unit}. No file = {}. An entry without a valid HUF amount is skipped;
    a file that is not JSON raises (reported in errors, never guessed)."""
    if not UNIT_COSTS.exists(): return {}
    try: data = json.loads(UNIT_COSTS.read_text(encoding="utf-8"))
    except ValueError as e: raise ConnectorError(f"[owner unit costs] {UNIT_COSTS.name} is not valid JSON: {e}")
    out = {}
    for pid, entry in (data.items() if isinstance(data, dict) else []):
        if not str(pid).isdigit() or not isinstance(entry, dict): continue
        if str(entry.get("currency") or "HUF").upper() != "HUF": continue
        cost = _cost(entry.get("unit_cost"))
        if cost is not None: out[str(pid)] = cost
    return out

def _cost(value):
    try: x = float(value)
    except (TypeError, ValueError): return None
    return round(x, 2) if math.isfinite(x) and x >= 0 else None

def _unit_costs(shop, prods, now):
    """Shopify "Cost per item" per inventory item (GET inventory_items.json, read_inventory; at most 100 ids per call), at most
    COST_TTL old. → {inventory item id: cost or None}. A failed call is never cached and raises (the site keeps what it has)."""
    ids = sorted({str(v["inventory_item_id"]) for p in prods for v in p.get("variants") or [] if v.get("inventory_item_id")})
    c = _cost_cache
    if c["costs"] is not None and now - c["at"] < COST_TTL and c.get("ids") == ids: return c["costs"]
    costs = {}
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        for it in shop._get("inventory_items.json", {"ids": ",".join(chunk), "limit": 100}).get("inventory_items", []):
            if it.get("id") is not None: costs[str(it["id"])] = _cost(it.get("cost"))
    c.update(at=now, costs=costs, ids=ids)
    return costs

def _day(created_at):
    """The order's day in the shop's time zone (the site's days are the shop's days)."""
    d = dt.datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).astimezone(_tz()).date().isoformat()

def _today(now): return dt.datetime.fromtimestamp(now, dt.timezone.utc).astimezone(_tz()).date()

def not_revenue(o):
    """Why an order is left out of the sales figures, or None when it counts."""
    if o.get("cancelled_at"): return "cancelled"
    if o.get("test"): return "test"
    if (o.get("financial_status") or "") in ("refunded", "voided"): return "refunded"
    if _money(o.get("total_price")) <= 0: return "zero"
    tags = [t.strip().lower() for t in str(o.get("tags") or "").split(",") if t.strip()]
    marks = setting(business.not_revenue_tags) if tags else []
    if any(k in t for t in tags for k in marks): return "tagged"
    return None

def _unit_net(l):
    """Gross price of one unit of a line after its discounts."""
    q = int(l.get("quantity") or 0)
    return max(_money(l.get("price")) * q - _line_off(l), 0.0) / q if q > 0 else 0.0

def _refunded(o):
    """→ (money refunded, {line item id: units refunded}). Money = successful refund transactions; when a refund has no
    transaction (e.g. settled by hand), the refunded units at the line's discounted unit price."""
    money, units = 0.0, {}
    lines = {str(l.get("id")): l for l in o.get("line_items") or []}
    for r in o.get("refunds") or []:
        paid = sum(_money(t.get("amount")) for t in r.get("transactions") or [] if t.get("kind") == "refund" and t.get("status") == "success")
        by_lines = 0.0
        for rl in r.get("refund_line_items") or []:
            lid, q = str(rl.get("line_item_id")), int(rl.get("quantity") or 0)
            units[lid] = units.get(lid, 0) + q
            by_lines += _unit_net(lines.get(lid) or rl.get("line_item") or {}) * q
        money += paid or by_lines
    return money, units

def aggregate(orders, first, last):
    """Daily totals for every day from first to last (dates), zero days included, so a day whose only order was cancelled is
    cleared on the site. → (sales_daily, product_sales_daily, {reason: excluded orders}). Amounts are gross HUF.
    revenue_gross = what the customer pays for the order (shipping included, discounts off) minus refunds; per variant it is the
    lines' price after discounts minus refunded units. A variant seen in an excluded order still gets a zero row for that day."""
    days, d = {}, first
    while d <= last:
        days[d.isoformat()] = {"day": d.isoformat(), "orders": 0, "units": 0, "revenue_gross": 0.0, "shipping_paid": 0.0, "discounts": 0.0, "cod_orders": 0}
        d += dt.timedelta(days=1)
    prod, excluded = {}, {}
    for o in orders or []:
        try: day = _day(o.get("created_at"))
        except ValueError: continue
        if day not in days: continue
        for l in o.get("line_items") or []:
            if l.get("variant_id"): prod.setdefault((day, str(l["variant_id"])), {"day": day, "variant_id": str(l["variant_id"]), "units": 0, "revenue_gross": 0.0})
        why = not_revenue(o)
        if why: excluded[why] = excluded.get(why, 0) + 1; continue
        money, back = _refunded(o)
        row = days[day]
        row["orders"] += 1; row["revenue_gross"] += max(_money(o.get("total_price")) - money, 0.0)
        row["shipping_paid"] += shipping_paid(o); row["discounts"] += discounts(o)
        row["cod_orders"] += payment_type(o) == "cod"
        for l in o.get("line_items") or []:
            q = max(int(l.get("quantity") or 0) - back.get(str(l.get("id")), 0), 0)
            row["units"] += q
            if l.get("variant_id"):
                p = prod[(day, str(l["variant_id"]))]
                p["units"] += q; p["revenue_gross"] += _unit_net(l) * q
    for r in days.values():
        for k in ("revenue_gross", "shipping_paid", "discounts"): r[k] = round(r[k], 2)
    for r in prod.values(): r["revenue_gross"] = round(r["revenue_gross"], 2)
    return list(days.values()), sorted(prod.values(), key=lambda r: (r["day"], r["variant_id"])), excluded

def _history_days():
    try: return max(int(os.getenv("ECOM_HISTORY_DAYS", "").strip() or HISTORY_DAYS), 1)
    except ValueError: return int(HISTORY_DAYS)

def _history_orders(shop, first):
    """Every order created since the first day's midnight (shop time), page after page by since_id (the id only grows).
    Only HISTORY_FIELDS are asked for: no customer data."""
    start = dt.datetime.combine(first, dt.time(0), _tz()).isoformat(timespec="seconds")
    out, seen, since_id = [], set(), 1
    for _ in range(HISTORY_PAGES):
        page = shop._get("orders.json", {"status": "any", "limit": PAGE, "created_at_min": start, "since_id": since_id,
                                         "fields": HISTORY_FIELDS}).get("orders", [])
        new = [o for o in page if o.get("id") is not None and int(o["id"]) not in seen]
        for o in new: seen.add(int(o["id"])); out.append(o)
        if len(page) < PAGE or not new: return out
        since_id = max(int(o["id"]) for o in new)
    raise ConnectorError(f"[Shopify sales history] more than {HISTORY_PAGES * PAGE} orders: history not sent")

def _history_due(now):
    if now - _hist_try["at"] < HISTORY_RETRY: return False
    try: last = float(json.loads(HISTORY.read_text(encoding="utf-8"))["sent"])
    except (OSError, ValueError, KeyError, TypeError): return True
    return now - last >= HISTORY_EVERY

def _history_sent(now, days):
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    tmp = HISTORY.with_suffix(".tmp"); tmp.write_text(json.dumps({"sent": int(now), "at": _iso(now), "days": days}), encoding="utf-8"); tmp.replace(HISTORY)

def _sales(shop, every, now, days, history):
    """→ (sales_daily, product_sales_daily, window info, error). Full history when asked ('yes'), or once a day when really
    sending ('auto' + act); otherwise the last `days` days from the orders this round already read. None = not sent this round
    (the site keeps what it has): also when the round's order list was cut at PAGE, as cut totals would be wrong."""
    today = _today(now)
    if history == "yes":
        first = today - dt.timedelta(days=_history_days() - 1)
        try:
            raw = _history_orders(shop, first)
        except ConnectorError as e:
            _hist_try["at"] = now
            err = str(e) if str(e).startswith("[") else f"[Shopify sales history] {e}"
        else:
            s, p, ex = aggregate(raw, first, today)
            return s, p, {"full": True, "from": first.isoformat(), "to": today.isoformat(), "excluded": ex}, None
    else: err = None
    if every is None or len(every) >= PAGE: return None, None, None, err
    first = today - dt.timedelta(days=int(days) - 1)
    s, p, ex = aggregate(every, first, today)
    return s, p, {"full": False, "from": first.isoformat(), "to": today.isoformat(), "excluded": ex}, err

def _traffic(shop, days):
    """Store sessions and online store visitors per day (shopify ops `sessions`, read_reports). Totals only."""
    return shop.sessions(str(days))

def _visitors(traffic, now):
    """The Overview tile's numbers: today and the last 7 days (today included), from the daily rows. None when unreadable."""
    if traffic is None: return None
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).astimezone(_tz()).date()
    week = {(today - dt.timedelta(days=i)).isoformat() for i in range(7)}
    t = next((r for r in traffic if r["day"] == today.isoformat()), {"sessions": 0, "visitors": 0})
    w = [r for r in traffic if r["day"] in week]
    return {"today": {"sessions": t["sessions"], "visitors": t["visitors"]},
            "last_7_days": {"sessions": sum(r["sessions"] for r in w), "visitors": sum(r["visitors"] for r in w)},
            "days": [r for r in traffic if r["day"] in week], "day": today.isoformat()}

def _tz():
    """The shop's day boundary (Shopify analytics days are in the shop's time zone): JINNEE_TZ, else Europe/Budapest."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(os.getenv("JINNEE_TZ", "").strip() or "Europe/Budapest")
    except Exception:
        return dt.timezone.utc

def build(days=DAYS, shop=None, bill=None, now=None, gls=None, act=False, history="auto"):
    """The whole payload. A list that could not be read is None, never an empty list: the site then keeps what it has.
    act=True also fulfills picked-up orders in Shopify (only when the payload is really sent).
    history: 'auto' = the full sales history once a day when really sending, 'yes' = now, 'no' = only the last days.
    NOT a CLI op: the result holds customer data and must only go to the site."""
    shop = shop or _load("shopify"); bill = bill or _load("billingo"); gls = gls or _load("gls")
    now = now or time.time()
    reach = str(max(int(days), int(OPEN_DAYS)))  # read back far enough to keep sending the orders that are still open
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=int(reach))).isoformat(timespec="seconds")
    every, shop_err = _try("Shopify orders", lambda: shop._get("orders.json", {"status": "any", "limit": PAGE, "created_at_min": since,
                                                                                 "order": "created_at desc", "fields": ORDER_FIELDS}).get("orders", []))
    recent_since = now - int(days) * 86400
    raw = None if every is None else [o for o in every if _in_window(o, recent_since)]  # the new-order chain (label + draft) sees the last days only
    invoices, bill_err = _invoices(bill, reach, now)
    billing, pay_err = _billing(bill, now)
    prods, prod_err = _try("Shopify products", lambda: shop._get("products.json", {"limit": PAGE, "fields": PRODUCT_FIELDS}).get("products", []))
    costs, cost_err = (None, None) if not prods else _try("Shopify unit cost", lambda: _unit_costs(shop, prods, now))
    # ECOM_UNIT_COST_FALLBACK=no switches the owner's prices off; ECOM_PRODUCT_IMAGES=no stops sending image_url
    owner, owner_err = (_try("owner unit costs", _owner_costs) if _on("ECOM_UNIT_COST_FALLBACK") else ({}, None))
    full = history == "yes" or (history == "auto" and act and _history_due(now))
    if full and act: _hist_try["at"] = now  # a failed send is not retried every round, only after HISTORY_RETRY
    sales, product_sales, sales_window, sales_err = _sales(shop, every, now, min(int(days), int(reach) - 1), "yes" if full else "no")
    traffic, traffic_err = _try("Shopify visitors", lambda: _traffic(shop, days))
    scopes, scopes_err = _try("Shopify scopes", shop.scopes)
    # New orders: MyGLS label and invoice draft at once, only when the autonomy table allows it and no required field is missing
    auto = order_auto.run(raw, now, act=act, uploaded=_uploaded())
    auto_err = "; ".join(dict.fromkeys(auto["errors"])) or None
    uploaded = _uploaded()  # read again: the automatic upload may have just added an order
    # Big-print label for the site's print button (GLS_BIG_LABEL=yes, off by default): real rounds only
    big = label_print.run(uploaded, now) if act else {"enabled": label_print._on(), "made": [], "sent": [], "skipped": [], "errors": []}
    shipping, gls_err = _shipping(uploaded, gls, now)
    fulfilled, fulfill_errs, fulfilled_now = _fulfillments(every, shipping, shop, now, act)  # an older open order may still be picked up; the switch-on moment still limits it
    fulfill_err = "; ".join(dict.fromkeys(fulfill_errs)) or None
    # COD orders GLS delivered AND transferred (carrier ledger) → paid in Shopify (SHOPIFY_AUTO_MARK_PAID, off by default):
    # one approval item a day, or auto at level 2
    try: cod = cod_paid.run(every, shipping, uploaded, now, act=act, shop=shop)
    except Exception as e: cod = {"mode": cod_paid.mode(), "ready": [], "queued": None, "marked": [], "mismatch": [], "unclear": [],
                                  "waiting": [], "late": [], "marked_rows": [], "note": None, "errors": [f"[COD paid] {type(e).__name__}: {e}"]}
    cod_err = "; ".join(dict.fromkeys(cod["errors"])) or None
    # COD invoices the carrier settled → paid in Billingo (BILLINGO_AUTO_MARK_PAID, off by default): one approval item a day,
    # or auto at issue_invoice level 2. Billingo is read at most once an hour, only while a settled row is not handled.
    try: cod_inv = cod_invoice_paid.run(now, act=act)
    except Exception as e: cod_inv = {"mode": cod_invoice_paid.mode(), "ready": [], "queued": None, "marked": [], "mismatch": [],
                                      "unclear": [], "note": None, "errors": [f"[COD invoice paid] {type(e).__name__}: {e}"]}
    if cod_inv["errors"]: cod_err = "; ".join(x for x in (cod_err, *dict.fromkeys(cod_inv["errors"])) if x)
    # The owner's news (new order, GLS pickup, COD set paid) and the COD invoice once GLS delivered (connectors/order_events.py):
    # an approval item per order at issue_invoice level 1, issued and sent at level 2. Only when really sending.
    try: events = order_events.run(every, shipping, uploaded, auto, cod, invoices, now, act=act)
    except Exception as e: events = {"news": [], "invoice": {"queued": [], "issued": [], "no_draft": [], "errors": [f"[order news] {type(e).__name__}: {e}"]}}
    events_err = "; ".join(dict.fromkeys(events["invoice"]["errors"])) or None
    # Carrier ledger from the carrier's e-mails (GLS_LEDGER_ACCOUNT set): read at most once an hour, only when really sending
    ledger_err = None
    if act and os.getenv("GLS_LEDGER_ACCOUNT", "").strip() and now - _ledger_try["at"] >= LEDGER_EVERY:
        _ledger_try["at"] = now
        try: gls_ledger.sync()
        except Exception as e: ledger_err = f"[carrier ledger] {type(e).__name__}: {e}"
    # The Complaints page; None = could not be read, the site keeps what it has. A broken complaint never stops the round.
    try: complaint_rows, complaints_err = complaints.payload(every), None
    except Exception as e: complaint_rows, complaints_err = None, f"[complaints] {type(e).__name__}: {e}"
    highlights, highlights_err = _try("highlights", _highlights)
    errors = [e for e in (shop_err, bill_err, pay_err, prod_err, cost_err, owner_err, sales_err, traffic_err, gls_err, scopes_err, fulfill_err, auto_err, complaints_err, highlights_err, cod_err, ledger_err, events_err) if e]
    if billing is not None and not billing["complete"]: errors.append("[Billingo payments] more than 1000 invoices in the window: only the newest are shown")
    if scopes and scopes["missing"]: errors.append(f"[Shopify scopes] missing: {', '.join(scopes['missing'])}")
    if every is not None and len(every) >= PAGE: errors.append(f"[Shopify orders] more than {PAGE} orders in {reach} days: only the newest {PAGE} are shown")
    if prods is not None and len(prods) >= PAGE: errors.append(f"[Shopify products] more than {PAGE} products: only the first {PAGE} are shown")
    return {"source": "jinnee-ecom", "sent_at": int(now), "window_days": int(days), "actions_enabled": ACTIONS, "errors": errors,
            "automations": [{"key": "shopify_orders", "label": "Shopify orders", "ok": shop_err is None, "error": shop_err},
                            {"key": "billingo", "label": "Billingo invoices", "ok": bill_err is None, "error": bill_err},
                            {"key": "billingo_payments", "label": "Billingo payments (bank sync)", "ok": pay_err is None, "error": pay_err},
                            {"key": "shopify_products", "label": "Shopify products", "ok": prod_err is None, "error": prod_err},
                            {"key": "shopify_unit_cost", "label": "Shopify cost per item", "ok": cost_err is None, "error": cost_err},
                            {"key": "sales_daily", "label": "Daily sales totals", "ok": sales_err is None and sales is not None, "error": sales_err},
                            {"key": "shopify_visitors", "label": "Shopify visitors", "ok": traffic_err is None, "error": traffic_err},
                            {"key": "gls_tracking", "label": "GLS tracking", "ok": gls_err is None, "error": gls_err},
                            {"key": "shopify_fulfillment", "label": "Shopify fulfillment" if _auto_fulfill() else "Shopify fulfillment (off)",
                             "ok": fulfill_err is None, "error": fulfill_err},
                            {"key": "cod_paid", "label": "COD set to paid" + ("" if cod["mode"] != "off" else " (off)"),
                             "ok": cod_err is None, "error": cod_err},
                            {"key": "order_auto", "label": "Auto label + draft" + ("" if auto["enabled"]["label"] else " (label off)"),
                             "ok": auto_err is None, "error": auto_err},
                            {"key": "shopify_scopes", "label": "Shopify scopes", "ok": bool(scopes and scopes["ok"]),
                             "error": scopes_err or (f"missing: {', '.join(scopes['missing'])}" if scopes and scopes["missing"] else None)}],
            "traffic": traffic,  # None = could not be read: the site keeps what it has and says so, never shows zero
            "visitors": _visitors(traffic, now),  # the Overview tile: today and last 7 days; None = unreadable, never zero
            # None = could not be read (the site keeps the last known state and says when it was checked)
            "shopify_scopes": None if scopes is None else {**scopes, "checked_at": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(timespec="seconds")},
            "fulfilled_now": fulfilled_now,
            "cod_paid": cod,  # order numbers and amounts only: ready, queued approval id, marked, mismatches
            "cod_invoice_paid": cod_inv,  # invoice and order numbers and amounts only; for the log, not the site
            "order_events": events,  # for the log only (popped in push): news keys and the COD invoice step, order numbers only
            "label_big": big,  # popped in push(): for the log only
            "order_auto": auto,  # order numbers and field names only: what got a label / draft this round and what is held
            "billing": billing,  # the Payments tab; None = Billingo did not answer, the site keeps what it has
            # the last days' orders, plus any older one (up to OPEN_DAYS) that is still open; a closed older order keeps its last state on the site
            "orders": None if every is None else [r for o in every for r in [_order(o, invoices, uploaded, shipping, fulfilled)]
                                                  if _in_window(o, recent_since) or not _closed(r)],
            "products": None if prods is None else [v for p in prods for v in _variants(p, costs, owner, _on("ECOM_PRODUCT_IMAGES"))],
            # daily totals without personal data; None = not sent this round, the site keeps what it has
            "sales_daily": sales, "product_sales_daily": product_sales,
            "sales_window": sales_window,  # which days the totals cover and why orders were left out (counts only)
            # brain/complaints.json: the reply text and the order's e-mail only once the owner approved the reply (connectors/complaints.py)
            "complaints": complaint_rows,
            # the packing queue: parcels outside Shopify (no personal data); and the Overview's watch list (None = unreadable, the site keeps it)
            "manual_parcels": _manual_parcels(uploaded, shipping), "highlights": highlights,
            # the carrier ledger (COD collected / kept for invoices / transferred, open invoices, balance); None = not set up or
            # unreadable: the site keeps what it has. References, amounts and dates only.
            "carrier_ledger": _carrier_ledger(),
            # the bank statement report the finance agent writes from the owner's statement file (brain/bank_statement.json):
            # weeks, categories and items with dates, amounts and plain labels. None = no report: the site keeps what it has.
            "bank_statement": _bank_statement()}

BANK_FILE = "bank_statement.json"
BANK_KEYS = {"updated", "from", "to", "currency", "weeks", "months", "categories_in", "categories_out", "items",
             "owner_paid", "contributions", "split", "notes"}
ACCOUNT_NO = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{10,30}\b|\b\d{8}-\d{8}(?:-\d{8})?\b|\b\d{16,24}\b")

def _bank_statement(path=None):
    """brain/bank_statement.json → the report as written, known keys only. A file that is missing, unreadable, not a report
    (no weeks list) or that holds anything shaped like an account number is not sent at all: the site keeps the last good one."""
    p = pathlib.Path(path) if path else HERE.parent / "brain" / BANK_FILE
    try: d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError): return None
    if not isinstance(d, dict) or not isinstance(d.get("weeks"), list): return None
    out = {k: v for k, v in d.items() if k in BANK_KEYS}
    if ACCOUNT_NO.search(json.dumps(out, ensure_ascii=False)): return None
    return out

def _carrier_ledger():
    if not os.getenv("GLS_LEDGER_ACCOUNT", "").strip(): return None
    try: return gls_ledger.balance()
    except Exception: return None

def _sales_count(payload):
    """Totals only (no order is named): days, rows, sums, left-out orders by reason, and orders / revenue per month."""
    s, w = payload["sales_daily"], payload["sales_window"]
    if s is None: return None
    months = {}
    for r in s:
        m = months.setdefault(r["day"][:7], {"orders": 0, "units": 0, "revenue_gross": 0.0, "cod_orders": 0})
        for k in m: m[k] += r[k]
    for m in months.values(): m["revenue_gross"] = round(m["revenue_gross"], 2)
    return {"full_history": w["full"], "from": w["from"], "to": w["to"], "days": len(s), "product_rows": len(payload["product_sales_daily"]),
            "orders": sum(r["orders"] for r in s), "units": sum(r["units"] for r in s),
            "revenue_gross": round(sum(r["revenue_gross"] for r in s), 2), "shipping_paid": round(sum(r["shipping_paid"] for r in s), 2),
            "discounts": round(sum(r["discounts"] for r in s), 2), "cod_orders": sum(r["cod_orders"] for r in s),
            "excluded": w["excluded"], "by_month": months}

def push(send="no", days=DAYS, shop=None, bill=None, gls=None, history="auto"):
    if history not in ("auto", "yes", "no"): raise ConnectorError("[sales history] --history is auto, yes or no")
    now = time.time()
    payload = build(days, shop, bill, now=now, gls=gls, act=send == "yes", history=history)
    count = {k: None if payload[k] is None else len(payload[k]) for k in ("orders", "products")}
    count["unit_cost_known"] = None if payload["products"] is None else sum(1 for p in payload["products"] if p.get("unit_cost") is not None)
    count["unit_cost_from_owner"] = None if payload["products"] is None else sum(1 for p in payload["products"] if p.get("unit_cost_source") == "owner")
    count["image_url_known"] = None if payload["products"] is None else sum(1 for p in payload["products"] if p.get("image_url"))
    count["sales"] = _sales_count(payload)
    count["traffic_days"] = None if payload["traffic"] is None else len(payload["traffic"])
    count["visitors"] = None if payload["traffic"] is None else sum(t["visitors"] for t in payload["traffic"])
    count["visitors_today"] = None if payload["visitors"] is None else payload["visitors"]["today"]
    count["visitors_7d"] = None if payload["visitors"] is None else payload["visitors"]["last_7_days"]
    count["scopes_missing"] = None if payload["shopify_scopes"] is None else payload["shopify_scopes"]["missing"]
    count["fulfilled_now" if send == "yes" else "would_fulfill"] = payload["fulfilled_now"]
    a = payload["order_auto"]
    count["order_auto"] = {"enabled": a["enabled"], ("labels" if send == "yes" else "would_label"): a["labels"],
                           ("drafts" if send == "yes" else "would_draft"): a["drafts"], "held": a["held"]}
    c = payload.pop("cod_paid")  # for the log only: the site's payload stays as it was
    count["cod_paid"] = {"mode": c["mode"], "ready": c["ready"], "queued": c["queued"], "marked": c["marked"],
                         "mismatch": c["mismatch"], "unclear": c.get("unclear", []), "waiting_for_transfer": c.get("waiting", []),
                         "late": c.get("late", []), "note": c["note"]}
    ci = payload.pop("cod_invoice_paid", None)  # for the log only: the site's payload stays as it was
    if ci: count["cod_invoice_paid"] = {k: ci[k] for k in ("mode", "ready", "queued", "marked", "mismatch", "unclear", "note")}
    count["label_big"] = payload.pop("label_big", None)  # for the log only: the site's payload stays as it was
    ev = payload.pop("order_events")  # for the log only: the site's payload stays as it was
    count["order_events"] = {"news": ev["news"], "cod_invoice": {k: v for k, v in ev["invoice"].items() if k != "errors"}}
    b = payload["billing"]
    count["billing"] = None if b is None else {"bank_accounts": len(b["bank_accounts"]), "invoices": len(b["invoices"]),
                                               "paid": sum(1 for i in b["invoices"] if i["payment_status"] == "paid"),
                                               "overdue": [i["number"] for i in b["invoices"] if i["overdue"]]}
    cs = payload["complaints"]
    count["complaints"] = None if cs is None else {"count": len(cs), "reply_ready": [c["complaint_id"] for c in cs if c.get("reply_body")]}
    count["manual_parcels"] = [p["ref"] for p in payload["manual_parcels"] if not p["handed_at"]]  # still to be packed / picked up
    count["highlights"] = None if payload["highlights"] is None else [h["id"] for h in payload["highlights"] if not h["done"]]
    count["shopify_fulfilled"] = sum(1 for o in payload["orders"] or [] if o["shopify_fulfillment"]["state"] == "fulfilled")
    private = [o["private"] for o in payload["orders"] or []]  # how many orders came with contact data: numbers only
    count.update(with_name=sum(1 for p in private if p["customer_name"]), with_address=sum(1 for p in private if p["shipping_address"]),
                 cod=sum(1 for o in payload["orders"] or [] if o["is_cod"]), paid=sum(1 for o in payload["orders"] or [] if o["paid"] == "paid"),
                 gls_tracked=sum(1 for o in payload["orders"] or [] if o.get("shipping")),
                 delivered=sum(1 for o in payload["orders"] or [] if (o.get("shipping") or {}).get("state") == "delivered"),
                 cod_invoice_due=[o["name"] for o in payload["orders"] or [] if o.get("cod_invoice_due")],
                 missing_data={o["name"]: [f"{p['step']}: {p['label']}" for p in o["checks"] if p["level"] == "stop"]
                               for o in payload["orders"] or [] if any(p["level"] == "stop" for p in o["checks"])})
    if send != "yes":  # counts only: the payload itself holds customer data and is never printed
        return {"dry_run": True, **count, "errors": payload["errors"], "next": "run again with --send yes to send it to the site"}
    site, secret = need("ECOM_SITE_URL", "ECOM_INGEST_SECRET")
    if not site.lower().startswith("https://"): raise ConnectorError("[send to site] ECOM_SITE_URL must start with https://: customer data is not sent unencrypted")
    fp = fingerprint(payload)
    if _skip(fp, now):  # nothing changed since the last send: the site already has it (every send costs the site's cloud quota)
        return {"sent": False, "unchanged": True, **count, "new_orders": 0, "errors": payload["errors"]}
    try:
        r = requests.post(site.rstrip("/") + "/api/ecom/ingest", json=payload, timeout=30, headers={"x-ecom-secret": secret})
    except requests.RequestException as e:
        raise ConnectorError(f"[send to site] the site did not answer: {type(e).__name__}")
    if r.status_code == 401: raise ConnectorError("[send to site] the site refused the secret (401): ECOM_INGEST_SECRET differs on the two sides")
    if r.status_code == 503: raise ConnectorError("[send to site] the site has no ECOM_INGEST_SECRET set (503)")
    if not r.ok: raise ConnectorError(f"[send to site] the site answered {r.status_code}")
    try: new = len(r.json().get("new_order_ids") or [])
    except ValueError: new = None
    if (payload["sales_window"] or {}).get("full"): _history_sent(now, _history_days())  # only once the site took it
    _sent.update(fp=fp, at=now)  # only once the site took it: a failed send is tried again next round
    return {"sent": True, **count, "new_orders": new, "errors": payload["errors"]}

# Send only on change (owner, 2026-12-04: every send runs on the site's metered cloud). The work of a round (labels, drafts,
# fulfilment, COD steps, the owner's news) runs every round as before; only the POST is left out when the payload is the same
# as the last one the site took. A keep-alive send still goes every ECOM_SYNC_KEEPALIVE seconds (default 1800), at night
# (ECOM_SYNC_NIGHT, default 23-7, local time) every ECOM_SYNC_NIGHT_KEEPALIVE (default 7200).
# ECOM_SYNC_SKIP_UNCHANGED=no turns this off: then every round sends, as before.
VOLATILE = ("sent_at",)  # changes every round without the data changing
_sent = {"fp": None, "at": 0.0}

def fingerprint(payload):
    """A hash of what the site would store, without the per-round timestamps."""
    import hashlib
    data = {k: v for k, v in payload.items() if k not in VOLATILE}
    if isinstance(data.get("shopify_scopes"), dict): data["shopify_scopes"] = {k: v for k, v in data["shopify_scopes"].items() if k != "checked_at"}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()

def _int_env(name, default):
    try: return max(int(os.getenv(name, "").strip() or default), 0)
    except ValueError: return default

def _night(now):
    """True inside the quiet hours ECOM_SYNC_NIGHT ("23-7"); a bad value means no night."""
    try: start, end = (int(x) for x in (os.getenv("ECOM_SYNC_NIGHT", "").strip() or "23-7").split("-"))
    except ValueError: return False
    h = dt.datetime.fromtimestamp(now, dt.timezone.utc).astimezone(_tz()).hour
    return (start <= h or h < end) if start > end else (start <= h < end)

def _skip(fp, now):
    if os.getenv("ECOM_SYNC_SKIP_UNCHANGED", "").strip().lower() == "no": return False
    if fp != _sent["fp"]: return False
    keep = _int_env("ECOM_SYNC_NIGHT_KEEPALIVE", 7200) if _night(now) else _int_env("ECOM_SYNC_KEEPALIVE", 1800)
    return now - _sent["at"] < keep

_commands = {"at": 0.0}
def _commands_due(now):
    """The site's command list is asked at most every ECOM_COMMANDS_SECONDS (default 300), at night every 1800."""
    gap = 1800 if _night(now) else _int_env("ECOM_COMMANDS_SECONDS", 300)
    if now - _commands["at"] < gap: return False
    _commands["at"] = now
    return True

def loop(seconds=""):
    """Runs until stopped. A failed round is printed once per distinct reason and tried again at the next round."""
    wait, last = max(int(seconds or os.getenv("ECOM_SYNC_SECONDS", "60")), 30), None
    while True:
        try:
            out = push("yes"); note = "; ".join(out["errors"]) or "ok"
            if out.get("fulfilled_now"): print(f"ecom sync: fulfilled in Shopify (GLS picked up, no customer e-mail): {', '.join(out['fulfilled_now'])}", flush=True)
            a = out.get("order_auto") or {}
            if a.get("labels"): print(f"ecom sync: MyGLS label uploaded: {', '.join(a['labels'])}", flush=True)
            if a.get("drafts"): print(f"ecom sync: Billingo invoice draft made: {', '.join(a['drafts'])}", flush=True)
            c = out.get("cod_paid") or {}
            if c.get("queued"): print(f"ecom sync: COD set-to-paid queued for approval ({c['queued']}): {', '.join(c['ready'])}", flush=True)
            if c.get("marked"): print(f"ecom sync: COD set to paid in Shopify: {', '.join(c['marked'])}", flush=True)
            ev = (out.get("order_events") or {}).get("cod_invoice") or {}
            if ev.get("queued"): print(f"ecom sync: COD delivered, invoice question queued: {', '.join(ev['queued'])}", flush=True)
            if ev.get("issued"): print(f"ecom sync: COD delivered, invoice issued and sent: {', '.join(ev['issued'])}", flush=True)
            if bill_watch.due(dt.datetime.now(_tz())):  # unpaid bills and failed charges, twice a day (BILL_WATCH_HOURS)
                bw = bill_watch.run("yes")
                print(f"ecom sync: invoice watch: {len(bw['new'])} new" + (f"; {'; '.join(bw['errors'])}" if bw["errors"] else ""), flush=True)
            if site_commands._on() and _commands_due(time.time()):  # the owner's exchange-label commands from the site (connectors/site_commands.py)
                for r in site_commands.run("yes").get("done") or []:
                    print(f"ecom sync: site command {'done' if r['ok'] else 'refused'}: {r['result']}", flush=True)
        except ConnectorError as e: note = str(e)
        if note != last: print(f"ecom sync: {note}", flush=True); last = note
        time.sleep(wait)

def status():
    """Which settings this machine has for the site: names only, the secret itself is never shown."""
    site = os.getenv("ECOM_SITE_URL", "").strip()
    return {"ECOM_SITE_URL": site or "missing", "ECOM_INGEST_SECRET": "set" if os.getenv("ECOM_INGEST_SECRET", "").strip() else "missing",
            "ECOM_SYNC_SECONDS": os.getenv("ECOM_SYNC_SECONDS", "").strip() or "not set (60)"}

OPS = {"push": push, "loop": loop, "status": status}
if __name__ == "__main__": sys.exit(run_cli(OPS))
