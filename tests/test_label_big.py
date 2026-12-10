import sys, pathlib, unittest
from unittest import mock
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "connectors"))
import label_big
from gls import ops as gls

class ParseNote(unittest.TestCase):
    def test_paid(self):
        r = label_big.parse_note("Example Shop #1001, 1× Wooden puzzle, PAID")
        self.assertEqual(r, {"order": "#1001", "goods": "1× WOODEN PUZZLE", "payment": "FIZETVE"})

    def test_cod_with_spaces_and_line_breaks(self):
        with mock.patch.object(label_big, "DROP", ("Deluxe", "Toy")):
            r = label_big.parse_note("Example Shop #5042,\n2× Deluxe Toy Train,\nCOD 1 234 Ft")
        self.assertEqual(r["order"], "#5042"); self.assertEqual(r["goods"], "2× TRAIN"); self.assertEqual(r["payment"], "UTÁNVÉT 1 234 Ft")

    def test_no_note_no_guess(self):
        self.assertIsNone(label_big.parse_note("Recipient only, no order note"))

    def test_html_escapes(self):
        self.assertIn("&lt;b&gt;", label_big.band_html("#1001", "<b>", "FIZETVE"))

class LabelPdf(unittest.TestCase):
    def test_bytes_list(self):
        with mock.patch.object(gls, "_post", return_value={"Labels": [37, 80, 68, 70], "GetPrintedLabelsErrorList": []}) as p:
            self.assertEqual(gls.label_pdf("123"), b"%PDF")
            self.assertEqual(p.call_args[0][1]["TypeOfPrinter"], "Thermo")

    def test_already_printed_refused(self):
        err = {"GetPrintedLabelsErrorList": [{"ErrorCode": 18, "ErrorDescription": "Parcel label is already generated"}]}
        with mock.patch.object(gls, "_post", return_value=err):
            with self.assertRaises(gls.ConnectorError): gls.label_pdf("123")

if __name__ == "__main__": unittest.main()
