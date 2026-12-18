"""Invoice watch: unpaid bills and failed card charges on the Overview ("Figyelj rá"), for the owner and the partner.

Four sources, read only:
  mail     the IMAP mailboxes (connectors/mailbox_imap.py): a subject saying a charge failed or an invoice is overdue
           (BILL_WATCH_SUBJECTS, ASCII words, comma separated; a subject with a BILL_WATCH_SKIP word is ignored, e.g. a
           failed parcel delivery). Sender name and subject only, never the body.
  carrier  open carrier invoices past their due date, or with a reminder, while the COD on the way does not cover them
           (connectors/gls_ledger.py balance).
  billingo customer invoices past their due date and not paid (invoice and order numbers, amount, due date; no partner).
  platform important account mails from the ad platform: senders in PLATFORM_WATCH_SENDERS (comma separated address
           parts, default the platform's mail domains) whose subject has a PLATFORM_WATCH_SUBJECTS word (account
           restricted, verification needed, payment or billing problem; English and Hungarian). A subject with a
           PLATFORM_WATCH_SKIP word (login codes, passkeys, account protection) is security noise and ignored. Matching is
           case- and accent-insensitive. Sender name and subject only, never the body. Off switch: PLATFORM_WATCH=off.
Each finding becomes one item in brain/highlights.json (id 'bill:<source>:<ref>'), the file the site sender already sends
(connectors/ecom_sync.py). An item the owner closed on the site stays closed; the site never reopens it.

Private: a mail whose sender matches BILL_WATCH_PRIVATE_SENDERS (comma separated words, .env) is the owner's own
subscription: it is marked owner_only and is written only when BILL_WATCH_PRIVATE=yes, which is switched on once the site
hides owner_only items from the partner. Until then private findings are only counted.

Runs from the site sender's loop at the hours in BILL_WATCH_HOURS (local time, default "8,16"), once per slot.
Off switch: BILL_WATCH=off (all four); PLATFORM_WATCH=off stops only the platform source. A new item is also told once on Telegram (core/notices.py).
CLI: python3 connectors/bill_watch.py run [--write yes]"""
import os, re, sys, json, hashlib, pathlib, unicodedata, datetime as dt
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent / "core"))
from cbase import ConnectorError, run_cli

BRAIN = HERE.parent / "brain"
HIGHLIGHTS = BRAIN / "highlights.json"
STATE = BRAIN / "bill_watch.json"
SUBJECTS = ("sikertelen", "elutasit", "payment failed", "failed payment", "payment declined", "card declined",
            "unsuccessful payment", "past due", "overdue", "could not be charged", "payment issue", "update your payment")
SKIP = ("kezbesit", "kézbesít", "delivery")
DAYS = 14
PLATFORM_SENDERS = ("facebookmail.com", "meta.com", "support.facebook.com")
PLATFORM_SUBJECTS = ("restricted", "restriction", "disabled", "suspended", "verify", "verification", "rejected", "policy",
                     "payment", "billing", "invoice", "charge", "failed", "unpaid", "ad account",
                     "korlátoz", "letilt", "felfüggeszt", "ellenőr", "hitelesít", "elutasít", "irányelv", "fizetés",
                     "számláz", "terhel", "sikertelen", "hirdetési fiók")
PLATFORM_SKIP = ("speciális védelem", "advanced protection", "azonosítókulcs", "passkey", "login code", "bejelentkez")


def _words(name, default):
    raw = os.getenv(name, "")
    return tuple(w.strip().lower() for w in raw.split(",") if w.strip()) if raw.strip() else default


def _fold(v):
    """Lowercase without accents: 'Ellenőrzés' -> 'ellenorzes'."""
    return "".join(c for c in unicodedata.normalize("NFKD", (v or "").lower()) if not unicodedata.combining(c))


def _on(): return os.getenv("BILL_WATCH", "").strip().lower() != "off"
def _platform_on(): return os.getenv("PLATFORM_WATCH", "").strip().lower() != "off"
def _private_on(): return os.getenv("BILL_WATCH_PRIVATE", "").strip().lower() == "yes"


def _sender_name(v):
    """'Example Ltd <billing@example.com>' -> 'Example Ltd'; a bare address -> its domain (no personal mailbox name)."""
    v = (v or "").strip()
    m = re.match(r'\s*"?([^"<]+?)"?\s*<([^>]+)>', v)
    if m and m.group(1).strip(): return m.group(1).strip()[:60]
    addr = m.group(2) if m else v
    return addr.split("@")[-1][:60] if "@" in addr else addr[:60]


def _key(*parts): return hashlib.sha1("|".join(parts).encode()).hexdigest()[:12]


def from_mail(messages, today):
    """messages: [{account, uid, date, from, subject}] → findings. Skip words win; one finding per sender and subject."""
    skip, private = _words("BILL_WATCH_SKIP", SKIP), _words("BILL_WATCH_PRIVATE_SENDERS", ())
    words, out, seen = _words("BILL_WATCH_SUBJECTS", SUBJECTS), [], set()
    for m in messages:
        subj = (m.get("subject") or "").strip(); low = subj.lower()
        if not any(w in low for w in words) or any(w in low for w in skip): continue
        who = _sender_name(m.get("from")); k = _key(who.lower(), re.sub(r"\d+", "", low))
        if k in seen: continue
        seen.add(k)
        out.append({"id": f"bill:mail:{k}", "title": f"{who}: {subj[:100]}", "note": "Levél szerint sikertelen terhelés vagy lejárt számla. Nézd meg, és rendezd.",
                    "trigger": "bill_mail", "owner_only": any(p in (m.get("from") or "").lower() for p in private)})
    return out


def from_platform(messages, today):
    """messages: [{account, uid, date, from, subject}] → findings for important ad platform account mails.
    The sender must match PLATFORM_WATCH_SENDERS; skip words win; one finding per sender and subject."""
    senders = [_fold(w) for w in _words("PLATFORM_WATCH_SENDERS", PLATFORM_SENDERS)]
    words = [_fold(w) for w in _words("PLATFORM_WATCH_SUBJECTS", PLATFORM_SUBJECTS)]
    skip = [_fold(w) for w in _words("PLATFORM_WATCH_SKIP", PLATFORM_SKIP)]
    out, seen = [], set()
    for m in messages:
        frm, subj = _fold(m.get("from")), (m.get("subject") or "").strip(); low = _fold(subj)
        if not any(s in frm for s in senders): continue
        if not any(w in low for w in words) or any(w in low for w in skip): continue
        who = _sender_name(m.get("from")); k = _key(who.lower(), re.sub(r"\d+", "", low))
        if k in seen: continue
        seen.add(k)
        out.append({"id": f"bill:platform:{k}", "title": f"{who}: {subj[:100]}",
                    "note": "Fontos levél a hirdetési platformtól (fiók, ellenőrzés vagy számlázás). Nézd meg a Business Suite-ben.",
                    "trigger": "platform_mail", "owner_only": False})
    return out


def from_carrier(balance, today):
    """Open carrier invoices that are past due (or reminded) while the COD on the way does not cover what is owed."""
    if not balance or not balance.get("must_pay"): return []
    out = []
    for i in balance.get("open_invoices") or []:
        due = (i.get("due") or "")[:10]
        if i.get("reminded") or (due and due < today):
            out.append({"id": f"bill:carrier:{i['invoice']}", "title": f"Futárszámla {i['invoice']}: {i['open']:.0f} Ft nyitott" + (f", esedékes {due}" if due else ""),
                        "note": "Az úton lévő utánvét nem fedezi: utalni kell." + (" Fizetési emlékeztető jött." if i.get("reminded") else ""),
                        "trigger": "bill_carrier", "owner_only": False})
    return out


def from_billingo(docs, today):
    """Customer invoices past due and not paid. A draft, a cancelled or a paid one never shows."""
    out = []
    for d in docs or []:
        due = (d.get("due") or "")[:10]
        if d.get("type") != "invoice" or d.get("paid") in ("paid", "cancelled") or not due or due >= today: continue
        order = (re.search(r"#\d+", d.get("comment") or "") or [None])[0]
        out.append({"id": f"bill:billingo:{d.get('number') or d.get('id')}", "order_name": order,
                    "title": f"Vevői számla {d.get('number')}: {float(d.get('total') or 0):.0f} {d.get('currency') or 'HUF'} lejárt ({due})",
                    "note": "Kifizetetlen, a határidő lejárt.", "trigger": "bill_customer", "owner_only": False})
    return out


def merge(highlights, findings, today, private_on):
    """Adds new findings; never reopens or rewrites an item that is already there. → (highlights, new ids, private held back)."""
    new, held = [], 0
    for f in findings:
        if f["owner_only"] and not private_on: held += 1; continue
        if f["id"] in highlights: continue
        highlights[f["id"]] = {"order_name": f.get("order_name"), "title": f["title"], "note": f["note"], "trigger": f["trigger"],
                               "complaint_id": None, "created": today, "done": False, "owner_only": f["owner_only"]}
        new.append(f["id"])
    return highlights, new, held


def _mail(today):
    import mailbox_imap
    since = (dt.date.fromisoformat(today) - dt.timedelta(days=DAYS)).isoformat()
    msgs, errors = [], []
    for name in _words("BILL_WATCH_ACCOUNTS", tuple(mailbox_imap._names())):
        for w in _words("BILL_WATCH_SUBJECTS", SUBJECTS):
            try: msgs += mailbox_imap.search(name, subject=w, since=since, max="20")["messages"]
            except ConnectorError as e: errors.append(f"[mail {name}] {e}"); break
    return msgs, errors


def _platform(today):
    """Mails from the platform senders in the last DAYS days; the subject is filtered here, not on the server."""
    import mailbox_imap
    since = (dt.date.fromisoformat(today) - dt.timedelta(days=DAYS)).isoformat()
    msgs, errors = [], []
    for name in _words("BILL_WATCH_ACCOUNTS", tuple(mailbox_imap._names())):
        for s in _words("PLATFORM_WATCH_SENDERS", PLATFORM_SENDERS):
            try: msgs += mailbox_imap.search(name, sender=s, since=since, max="50")["messages"]
            except ConnectorError as e: errors.append(f"[platform {name}] {e}"); break
    return msgs, errors


def _carrier():
    import gls_ledger
    return gls_ledger.balance()


def _billingo():
    sys.path.insert(0, str(HERE / "billingo"))
    import importlib.util
    spec = importlib.util.spec_from_file_location("bw_billingo", HERE / "billingo" / "ops.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m.list_invoices(days="90")


def run(write="no", today=None, sources=None):
    """One round. write=yes stores the items and the Telegram notices; otherwise only shows what it would add."""
    today = today or dt.date.today().isoformat()
    src = sources or {"mail": _mail, "carrier": _carrier, "billingo": _billingo, "platform": _platform}
    findings, errors = [], []
    try:
        msgs, errs = src["mail"](today); errors += errs; findings += from_mail(msgs, today)
    except Exception as e: errors.append(f"[mail] {type(e).__name__}: {e}")
    if _platform_on() and "platform" in src:
        try:
            msgs, errs = src["platform"](today); errors += errs; findings += from_platform(msgs, today)
        except Exception as e: errors.append(f"[platform] {type(e).__name__}: {e}")
    for name, fn in (("carrier", from_carrier), ("billingo", from_billingo)):
        try: findings += fn(src[name](), today)
        except Exception as e: errors.append(f"[{name}] {type(e).__name__}: {e}")
    try: hl = json.loads(HIGHLIGHTS.read_text(encoding="utf-8"))
    except FileNotFoundError: hl = {}
    if not isinstance(hl, dict): raise ConnectorError("[highlights] brain/highlights.json is not an object")
    hl, new, held = merge(hl, findings, today, _private_on())
    if write == "yes" and new:
        HIGHLIGHTS.write_text(json.dumps(hl, ensure_ascii=False, indent=1), encoding="utf-8")
        import notices
        for i in new: notices.add(BRAIN, i, f"Figyelj rá: {hl[i]['title']}", kind="warning")
    return {"found": len(findings), "new": new, "private_held": held, "errors": errors, "written": write == "yes"}


def due(now_local):
    """True once per slot: the first round at or after each hour in BILL_WATCH_HOURS today."""
    if not _on(): return False
    hours = sorted(int(h) for h in re.findall(r"\d+", os.getenv("BILL_WATCH_HOURS", "8,16")) if int(h) < 24)
    slot = max((h for h in hours if h <= now_local.hour), default=None)
    if slot is None: return False
    tag = f"{now_local.date().isoformat()}T{slot:02d}"
    try: last = json.loads(STATE.read_text(encoding="utf-8")).get("slot")
    except (OSError, ValueError): last = None
    if last == tag: return False
    STATE.write_text(json.dumps({"slot": tag}), encoding="utf-8")
    return True


OPS = {"run": run}

if __name__ == "__main__":
    run_cli(OPS)
