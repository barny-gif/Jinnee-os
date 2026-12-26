"""NAV Online Számla (API v3) connector, read only. It never reports, changes or cancels anything at NAV.
inbound  - invoices other Hungarian companies issued to us (supplier name, number, date, amounts, payment method/date)
outbound - our own invoices as NAV sees them (number, date, amounts; never the customer's name)
check_outbound - cross-check: every issued invoice of the invoicing connector is also at NAV, and NAV has none we do not know
Auth (technical user, query rights only): NAV_LOGIN, NAV_PASSWORD, NAV_SIGN_KEY, NAV_TAX_NUMBER (first 8 digits).
NAV_TEST=yes uses NAV's test system. CLI: python3 connectors/nav/ops.py inbound --days 30"""
import os, re, sys, uuid, hashlib, pathlib, datetime as dt
import xml.etree.ElementTree as ET
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import requests
from cbase import ConnectorError, need, run_cli

LIVE = "https://api.onlineszamla.nav.gov.hu/invoiceService/v3"
TEST = "https://api-test.onlineszamla.nav.gov.hu/invoiceService/v3"
NS = {"api": "http://schemas.nav.gov.hu/OSA/3.0/api", "common": "http://schemas.nav.gov.hu/NTCA/1.0/common"}
MAX_DAYS = 35  # NAV accepts at most a 35-day issue-date window per query; longer ranges are split
SOFTWARE = {"softwareId": "HU00000000JINNEEOS", "softwareName": "Jinnee OS", "softwareOperation": "LOCAL_SOFTWARE",
            "softwareMainVersion": "1.0", "softwareDevName": "Jinnee OS", "softwareDevContact": "support@example.com"}

def _base():
    return TEST if os.environ.get("NAV_TEST", "no").strip().lower() in ("yes", "1", "true") else LIVE

def _sha512(text): return hashlib.sha512(text.encode()).hexdigest().upper()
def _sha3(text): return hashlib.sha3_512(text.encode()).hexdigest().upper()

def signature(request_id, ts, sign_key):
    """Query operations: SHA3-512 of requestId + UTC timestamp (yyyyMMddHHmmss) + signing key, upper-case hex."""
    return _sha3(request_id + ts.strftime("%Y%m%d%H%M%S") + sign_key)

def _envelope(root, body_xml, now=None):
    login, password, sign_key, tax = need("NAV_LOGIN", "NAV_PASSWORD", "NAV_SIGN_KEY", "NAV_TAX_NUMBER")
    tax = re.sub(r"\D", "", tax)[:8]
    if len(tax) != 8: raise ConnectorError("[settings] NAV_TAX_NUMBER must start with the 8-digit tax number")
    now = now or dt.datetime.now(dt.timezone.utc)
    rid = "J" + uuid.uuid4().hex[:29].upper()
    sw = "".join(f"<{k}>{v}</{k}>" for k, v in SOFTWARE.items())
    return (f'<?xml version="1.0" encoding="UTF-8"?><{root} xmlns="{NS["api"]}" xmlns:common="{NS["common"]}">'
            f"<common:header><common:requestId>{rid}</common:requestId>"
            f"<common:timestamp>{now.strftime('%Y-%m-%dT%H:%M:%S.')}{now.microsecond // 1000:03d}Z</common:timestamp>"
            f"<common:requestVersion>3.0</common:requestVersion><common:headerVersion>1.0</common:headerVersion></common:header>"
            f"<common:user><common:login>{login}</common:login>"
            f'<common:passwordHash cryptoType="SHA-512">{_sha512(password)}</common:passwordHash>'
            f"<common:taxNumber>{tax}</common:taxNumber>"
            f'<common:requestSignature cryptoType="SHA3-512">{signature(rid, now, sign_key)}</common:requestSignature></common:user>'
            f"<software>{sw}</software>{body_xml}</{root}>")

def _post(op, root, body_xml, step):
    try:
        r = requests.post(f"{_base()}/{op}", data=_envelope(root, body_xml).encode(), timeout=30,
                          headers={"Content-Type": "application/xml", "Accept": "application/xml"})
    except requests.RequestException as e:
        raise ConnectorError(f"[{step}] NAV did not answer: {type(e).__name__}")
    try: doc = ET.fromstring(r.content)
    except ET.ParseError: raise ConnectorError(f"[{step}] NAV answered {r.status_code} with no readable XML")
    code = doc.findtext(".//common:result/common:funcCode", namespaces=NS)
    if code != "OK" or not r.ok:
        err = doc.findtext(".//common:result/common:errorCode", default="", namespaces=NS)
        msg = doc.findtext(".//common:result/common:message", default="", namespaces=NS)
        hint = " - check NAV_LOGIN / NAV_PASSWORD / NAV_SIGN_KEY / NAV_TAX_NUMBER" if err in ("INVALID_SECURITY_USER", "NOT_REGISTERED_CUSTOMER", "INVALID_USER_RELATION", "FORBIDDEN") else ""
        raise ConnectorError(f"[{step}] NAV answered {r.status_code} {code or ''} {err}: {msg[:200]}{hint}".replace("  ", " "))
    return doc

def _t(el, name): return (el.findtext(f"api:{name}", default="", namespaces=NS) or "").strip()
def _num(el, name):
    v = _t(el, name)
    try: return float(v) if v else None
    except ValueError: return None

def _digest(el, direction):
    row = {"number": _t(el, "invoiceNumber"), "operation": _t(el, "invoiceOperation"), "date": _t(el, "invoiceIssueDate"),
           "net_huf": _num(el, "invoiceNetAmountHUF"), "vat_huf": _num(el, "invoiceVatAmountHUF"),
           "currency": _t(el, "currency"), "payment": _t(el, "paymentMethod"), "due": _t(el, "paymentDate")}
    if direction == "INBOUND":  # the supplier is a company; on our own invoices the customer is a private person: never shown
        row.update(supplier=_t(el, "supplierName"), supplier_tax=_t(el, "supplierTaxNumber"))
    if row["net_huf"] is not None: row["gross_huf"] = round(row["net_huf"] + (row["vat_huf"] or 0), 2)
    return row

def _windows(days, today=None):
    end = today or dt.date.today()
    start = end - dt.timedelta(days=int(days))
    while start <= end:
        stop = min(start + dt.timedelta(days=MAX_DAYS - 1), end)
        yield start, stop
        start = stop + dt.timedelta(days=1)

def _query(direction, days, today=None, max_pages=20):
    rows = []
    for d_from, d_to in _windows(days, today):
        page, pages = 1, 1
        while page <= pages and page <= max_pages:
            body = (f"<page>{page}</page><invoiceDirection>{direction}</invoiceDirection><invoiceQueryParams><mandatoryQueryParams>"
                    f"<invoiceIssueDate><dateFrom>{d_from}</dateFrom><dateTo>{d_to}</dateTo></invoiceIssueDate>"
                    f"</mandatoryQueryParams></invoiceQueryParams>")
            doc = _post("queryInvoiceDigest", "QueryInvoiceDigestRequest", body, f"query {direction.lower()} {d_from}..{d_to} p{page}")
            res = doc.find(".//api:invoiceDigestResult", NS)
            if res is None: break
            pages = int(_t(res, "availablePage") or 1)
            rows += [_digest(e, direction) for e in res.findall("api:invoiceDigest", NS)]
            page += 1
    return sorted(rows, key=lambda r: (r["date"], r["number"]))

def inbound(days="30"):
    return _query("INBOUND", days)

def outbound(days="30"):
    return _query("OUTBOUND", days)

def check_outbound(days="30", billingo=None, nav_rows=None):
    """Two sources: every non-draft invoice the invoicing connector issued must be at NAV, and NAV must have none we lack."""
    if billingo is None:
        from billingo import ops as billingo_ops
        billingo = billingo_ops.list_invoices(days=days)
    ours = {b["number"] for b in billingo if b.get("number") and (b.get("type") or "invoice") not in ("draft", "proforma")}
    nav = {r["number"] for r in (nav_rows if nav_rows is not None else outbound(days))}
    return {"days": int(days), "ours": len(ours), "at_nav": len(nav), "missing_at_nav": sorted(ours - nav),
            "only_at_nav": sorted(nav - ours), "ok": ours == nav}

OPS = {"inbound": inbound, "outbound": outbound, "check_outbound": check_outbound}
if __name__ == "__main__": sys.exit(run_cli(OPS))
