"""NAV Online Számla connector (read only), with fake HTTP only: no test reaches NAV. Run: python3 -m unittest discover tests"""
import datetime as dt, hashlib, importlib.util, os, pathlib, sys, unittest
import xml.etree.ElementTree as ET
from unittest import mock
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "connectors"))

def load():
    s = importlib.util.spec_from_file_location("t_nav_ops", ROOT / "connectors" / "nav" / "ops.py")
    m = importlib.util.module_from_spec(s); s.loader.exec_module(m); return m

ENV = {"NAV_LOGIN": "techuser01", "NAV_PASSWORD": "pw-example", "NAV_SIGN_KEY": "sign-key-example", "NAV_TAX_NUMBER": "12345678-1-42"}
API, COMMON = "http://schemas.nav.gov.hu/OSA/3.0/api", "http://schemas.nav.gov.hu/NTCA/1.0/common"

def digest(number, date, net, vat, supplier="Example Kft.", customer="Private Person"):
    return (f"<invoiceDigest><invoiceNumber>{number}</invoiceNumber><invoiceOperation>CREATE</invoiceOperation>"
            f"<invoiceCategory>NORMAL</invoiceCategory><invoiceIssueDate>{date}</invoiceIssueDate>"
            f"<supplierTaxNumber>87654321</supplierTaxNumber><supplierName>{supplier}</supplierName><customerName>{customer}</customerName>"
            f"<paymentMethod>TRANSFER</paymentMethod><paymentDate>2026-01-15</paymentDate><currency>HUF</currency>"
            f"<invoiceNetAmountHUF>{net}</invoiceNetAmountHUF><invoiceVatAmountHUF>{vat}</invoiceVatAmountHUF></invoiceDigest>")

def ok_body(rows, page=1, pages=1):
    return (f'<QueryInvoiceDigestResponse xmlns="{API}" xmlns:common="{COMMON}"><common:header/><common:result>'
            f"<common:funcCode>OK</common:funcCode></common:result><software/><invoiceDigestResult>"
            f"<currentPage>{page}</currentPage><availablePage>{pages}</availablePage>{''.join(rows)}</invoiceDigestResult>"
            f"</QueryInvoiceDigestResponse>").encode()

def err_body(code, msg):
    return (f'<GeneralErrorResponse xmlns="{API}" xmlns:common="{COMMON}"><common:result><common:funcCode>ERROR</common:funcCode>'
            f"<common:errorCode>{code}</common:errorCode><common:message>{msg}</common:message></common:result></GeneralErrorResponse>").encode()

class Resp:
    def __init__(self, content, code=200): self.content, self.status_code, self.ok = content, code, code < 400

class NavTest(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.env = mock.patch.dict(os.environ, ENV); self.env.start()
        self.sent = []
    def tearDown(self): self.env.stop()

    def fake(self, *answers):
        answers = list(answers)
        def post(url, data=None, **kw):
            self.sent.append((url, data.decode())); return answers.pop(0)
        return mock.patch.object(self.m.requests, "post", side_effect=post)

    def test_signature_is_sha3_of_id_timestamp_key(self):
        ts = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)
        want = hashlib.sha3_512(b"RID1" + b"20260102030405" + b"k").hexdigest().upper()
        self.assertEqual(self.m.signature("RID1", ts, "k"), want)

    def test_inbound_lists_suppliers_and_never_sends_the_plain_password(self):
        with self.fake(Resp(ok_body([digest("A-1", "2026-01-05", 1000, 270)]))):
            rows = self.m.inbound(days="10")
        self.assertEqual(rows[0]["number"], "A-1"); self.assertEqual(rows[0]["supplier"], "Example Kft.")
        self.assertEqual(rows[0]["gross_huf"], 1270.0)
        url, xml = self.sent[0]
        self.assertTrue(url.endswith("/queryInvoiceDigest"))
        self.assertIn("<invoiceDirection>INBOUND</invoiceDirection>", xml)
        self.assertNotIn("pw-example", xml); self.assertNotIn("sign-key-example", xml)
        self.assertIn(hashlib.sha512(b"pw-example").hexdigest().upper(), xml)
        self.assertIn("<common:taxNumber>12345678</common:taxNumber>", xml)
        ET.fromstring(xml.encode())  # well-formed

    def test_outbound_never_shows_the_customer_name(self):
        with self.fake(Resp(ok_body([digest("INV-1", "2026-01-05", 1000, 0)]))):
            rows = self.m.outbound(days="5")
        self.assertNotIn("supplier", rows[0])
        self.assertNotIn("Private Person", repr(rows))

    def test_pages_are_followed(self):
        with self.fake(Resp(ok_body([digest("A-1", "2026-01-05", 1, 0)], 1, 2)), Resp(ok_body([digest("A-2", "2026-01-06", 2, 0)], 2, 2))):
            rows = self.m.inbound(days="10")
        self.assertEqual([r["number"] for r in rows], ["A-1", "A-2"])

    def test_long_ranges_are_split_into_35_day_windows(self):
        windows = list(self.m._windows(80, today=dt.date(2026, 3, 31)))
        self.assertEqual(len(windows), 3)
        self.assertTrue(all((b - a).days < 35 for a, b in windows))
        self.assertEqual(windows[0][0], dt.date(2026, 1, 10)); self.assertEqual(windows[-1][1], dt.date(2026, 3, 31))

    def test_refused_credentials_name_the_step_and_the_settings(self):
        with self.fake(Resp(err_body("INVALID_SECURITY_USER", "bad user"), 500)):
            with self.assertRaises(self.m.ConnectorError) as e: self.m.inbound(days="5")
        self.assertIn("[query inbound", str(e.exception)); self.assertIn("NAV_SIGN_KEY", str(e.exception))

    def test_missing_settings_stop_before_any_call(self):
        with mock.patch.dict(os.environ, {"NAV_SIGN_KEY": ""}), self.fake():
            with self.assertRaises(self.m.ConnectorError) as e: self.m.inbound(days="5")
        self.assertIn("NAV_SIGN_KEY", str(e.exception)); self.assertEqual(self.sent, [])

    def test_check_outbound_agrees(self):
        ours = [{"number": "INV-1", "type": "invoice"}, {"number": "INV-2", "type": "invoice"}, {"number": None, "type": "draft"}]
        nav = [{"number": "INV-1"}, {"number": "INV-2"}]
        self.assertTrue(self.m.check_outbound(days="30", billingo=ours, nav_rows=nav)["ok"])

    def test_check_outbound_the_answer_is_no_when_one_is_missing(self):
        ours = [{"number": "INV-1", "type": "invoice"}, {"number": "INV-2", "type": "invoice"}]
        nav = [{"number": "INV-1"}, {"number": "INV-9"}]
        r = self.m.check_outbound(days="30", billingo=ours, nav_rows=nav)
        self.assertFalse(r["ok"]); self.assertEqual(r["missing_at_nav"], ["INV-2"]); self.assertEqual(r["only_at_nav"], ["INV-9"])

    def test_test_system_switch(self):
        with mock.patch.dict(os.environ, {"NAV_TEST": "yes"}), self.fake(Resp(ok_body([]))):
            self.m.inbound(days="1")
        self.assertTrue(self.sent[0][0].startswith(self.m.TEST))

if __name__ == "__main__": unittest.main()
