import os, sys, json, pathlib, tempfile, unittest, datetime as dt
from unittest import mock
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "connectors")); sys.path.insert(0, str(ROOT / "core"))
import bill_watch as bw

TODAY = "2026-03-10"


class Mail(unittest.TestCase):
    def test_failed_charge_found_delivery_skipped(self):
        msgs = [{"from": "Example Billing <no-reply@billing.example>", "subject": "Sikertelen kártyaterhelés"},
                {"from": "carrier@parcel.example", "subject": "Sikertelen kézbesítés #1001"},
                {"from": "news@shop.example", "subject": "Weekly news"}]
        out = bw.from_mail(msgs, TODAY)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["title"].startswith("Example Billing:"))
        self.assertFalse(out[0]["owner_only"])

    def test_same_sender_same_subject_once_and_bare_address_shows_domain(self):
        msgs = [{"from": "someone@tool.example", "subject": "Payment failed 12"}, {"from": "someone@tool.example", "subject": "Payment failed 13"}]
        out = bw.from_mail(msgs, TODAY)
        self.assertEqual(len(out), 1)
        self.assertNotIn("someone", out[0]["title"])

    def test_private_sender_is_owner_only(self):
        with mock.patch.dict(os.environ, {"BILL_WATCH_PRIVATE_SENDERS": "tool.example"}):
            out = bw.from_mail([{"from": "Tool <x@tool.example>", "subject": "Your payment failed"}], TODAY)
        self.assertTrue(out[0]["owner_only"])


class Carrier(unittest.TestCase):
    def test_past_due_and_not_covered(self):
        bal = {"must_pay": 500, "open_invoices": [{"invoice": "HU00000001", "open": 1234.0, "due": "2026-03-01", "reminded": False},
                                                  {"invoice": "HU00000002", "open": 99.0, "due": "2026-03-20", "reminded": False}]}
        out = bw.from_carrier(bal, TODAY)
        self.assertEqual([o["id"] for o in out], ["bill:carrier:HU00000001"])

    def test_covered_by_cod_on_the_way_says_nothing(self):
        bal = {"must_pay": 0, "open_invoices": [{"invoice": "HU00000001", "open": 1234.0, "due": "2026-03-01", "reminded": True}]}
        self.assertEqual(bw.from_carrier(bal, TODAY), [])


class Billingo(unittest.TestCase):
    def test_only_overdue_unpaid_invoices(self):
        docs = [{"id": 1, "number": "E-2026-1", "type": "invoice", "paid": "outstanding", "due": "2026-03-01", "total": 1234, "comment": "#1001"},
                {"id": 2, "number": "E-2026-2", "type": "invoice", "paid": "paid", "due": "2026-03-01", "total": 1},
                {"id": 3, "number": None, "type": "draft", "paid": "outstanding", "due": "2026-03-01", "total": 1},
                {"id": 4, "number": "E-2026-4", "type": "invoice", "paid": "outstanding", "due": "2026-03-15", "total": 1}]
        out = bw.from_billingo(docs, TODAY)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["order_name"], "#1001")


class Merge(unittest.TestCase):
    def test_never_reopens_and_holds_private_until_switched_on(self):
        hl = {"bill:mail:a": {"title": "x", "done": True}}
        f = [{"id": "bill:mail:a", "title": "x", "note": "", "trigger": "bill_mail", "owner_only": False},
             {"id": "bill:mail:b", "title": "y", "note": "", "trigger": "bill_mail", "owner_only": True},
             {"id": "bill:mail:c", "title": "z", "note": "", "trigger": "bill_mail", "owner_only": False}]
        hl, new, held = bw.merge(hl, f, TODAY, private_on=False)
        self.assertTrue(hl["bill:mail:a"]["done"])
        self.assertEqual(new, ["bill:mail:c"]); self.assertEqual(held, 1)
        hl, new, held = bw.merge(hl, f, TODAY, private_on=True)
        self.assertEqual(new, ["bill:mail:b"]); self.assertTrue(hl["bill:mail:b"]["owner_only"])


class Run(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.p = [mock.patch.object(bw, "HIGHLIGHTS", self.tmp / "highlights.json"), mock.patch.object(bw, "BRAIN", self.tmp),
                  mock.patch.object(bw, "STATE", self.tmp / "bill_watch.json")]
        for p in self.p: p.start()

    def tearDown(self):
        for p in self.p: p.stop()

    def test_dry_run_writes_nothing_and_a_failing_source_is_reported(self):
        def boom(): raise RuntimeError("no answer")
        src = {"mail": lambda t: ([{"from": "A <a@b.example>", "subject": "Payment failed"}], []), "carrier": boom, "billingo": lambda: []}
        out = bw.run("no", TODAY, src)
        self.assertEqual(len(out["new"]), 1); self.assertFalse((self.tmp / "highlights.json").exists())
        self.assertTrue(any("[carrier]" in e for e in out["errors"]))

    def test_write_stores_item_and_one_notice(self):
        src = {"mail": lambda t: ([{"from": "A <a@b.example>", "subject": "Payment failed"}], []), "carrier": lambda: {}, "billingo": lambda: []}
        bw.run("yes", TODAY, src)
        again = bw.run("yes", TODAY, src)
        self.assertEqual(again["new"], [])
        self.assertEqual(len(json.loads((self.tmp / "highlights.json").read_text())), 1)
        notes = json.loads((self.tmp / "notices.json").read_text())["items"]
        self.assertEqual(len(notes), 1)

    def test_due_once_per_slot_and_off_switch(self):
        with mock.patch.dict(os.environ, {"BILL_WATCH_HOURS": "8,16"}):
            self.assertFalse(bw.due(dt.datetime(2026, 3, 10, 7, 0)))
            self.assertTrue(bw.due(dt.datetime(2026, 3, 10, 9, 0)))
            self.assertFalse(bw.due(dt.datetime(2026, 3, 10, 12, 0)))
            self.assertTrue(bw.due(dt.datetime(2026, 3, 10, 16, 5)))
        with mock.patch.dict(os.environ, {"BILL_WATCH": "off"}):
            self.assertFalse(bw.due(dt.datetime(2026, 3, 11, 9, 0)))


if __name__ == "__main__":
    unittest.main()
