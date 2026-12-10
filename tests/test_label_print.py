import os, sys, json, pathlib, tempfile, unittest
from unittest import mock
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "connectors"))
import label_print
from cbase import ConnectorError

class FakeGls:
    def __init__(self, fail=None): self.calls, self.fail = [], fail
    def label_pdf(self, pid):
        self.calls.append(pid)
        if self.fail: raise ConnectorError(self.fail)
        return b"%PDF-label"

class FakeBig:
    def __init__(self, ok=True): self.ok = ok
    def compose(self, raw):
        if not self.ok: raise ConnectorError("[big label] the order number is not on the label note")
        return b"%PDF-big", {"order": "#1001"}

T0 = 1_800_000_000.0
def up(at): return {"#1001": {"parcel_id": 111, "cod_amount": 0, "at": at}}
LATER, EARLIER = "2027-01-15T10:00:00+00:00", "2020-01-01T10:00:00+00:00"

class Run(unittest.TestCase):
    def setUp(self):
        d = pathlib.Path(tempfile.mkdtemp())
        self.p = [mock.patch.object(label_print, "STATE", d / "s.json"), mock.patch.object(label_print, "START", d / "start.json"),
                  mock.patch.object(label_print, "DIR", d / "labels"), mock.patch.dict(os.environ, {"GLS_BIG_LABEL": "yes"})]
        for x in self.p: x.start()
        label_print.START.write_text(json.dumps({"at": T0}))
        self.sent = []
    def tearDown(self):
        for x in self.p: x.stop()
    def send(self, order, pdf): self.sent.append((order, pdf))

    def test_off_by_default(self):
        with mock.patch.dict(os.environ, {"GLS_BIG_LABEL": ""}):
            g = FakeGls(); r = label_print.run(up(LATER), T0 + 10, gls=g, big=FakeBig(), send=self.send)
        self.assertFalse(r["enabled"]); self.assertEqual(g.calls, []); self.assertEqual(self.sent, [])

    def test_new_parcel_made_and_sent_once(self):
        g = FakeGls()
        r = label_print.run(up(LATER), T0 + 10, gls=g, big=FakeBig(), send=self.send)
        self.assertEqual(r["sent"], ["#1001"]); self.assertEqual(self.sent, [("#1001", b"%PDF-big")])
        label_print.run(up(LATER), T0 + 20, gls=g, big=FakeBig(), send=self.send)
        self.assertEqual(g.calls, [111]); self.assertEqual(len(self.sent), 1)

    def test_parcel_before_switch_on_left_alone(self):
        g = FakeGls(); label_print.run(up(EARLIER), T0 + 10, gls=g, big=FakeBig(), send=self.send)
        self.assertEqual(g.calls, [])

    def test_failed_upload_retried_from_disk_not_from_carrier(self):
        g = FakeGls()
        def bad(o, p): raise ConnectorError("[label to site] the site answered 500")
        r = label_print.run(up(LATER), T0 + 10, gls=g, big=FakeBig(), send=bad)
        self.assertEqual(len(r["errors"]), 1)
        label_print.run(up(LATER), T0 + 20, gls=g, big=FakeBig(), send=self.send)
        self.assertEqual(g.calls, [111]); self.assertEqual(self.sent, [("#1001", b"%PDF-big")])

    def test_no_note_no_sticker(self):
        r = label_print.run(up(LATER), T0 + 10, gls=FakeGls(), big=FakeBig(ok=False), send=self.send)
        self.assertEqual(r["skipped"], ["#1001"]); self.assertEqual(self.sent, [])

    def test_carrier_refuses_three_times_then_left(self):
        g = FakeGls(fail="[GLS label pdf] MyGLS: 18: Parcel label is already generated")
        for i in range(4): label_print.run(up(LATER), T0 + 10 + i, gls=g, big=FakeBig(), send=self.send)
        self.assertEqual(len(g.calls), 3); self.assertEqual(self.sent, [])

if __name__ == "__main__": unittest.main()
