"""Big-print label: the carrier's 85x85 mm thermo label on top of a 100x150 mm sticker, and under it in big letters the order
number, the goods and the payment, so the right label goes on the right parcel at a glance. One sticker, not two.
The text comes from the label's own note ("<shop> #1001, 1x Wooden puzzle, COD 1 234 Ft" / "..., PAID"), read from the PDF.
CLI: python3 connectors/label_big.py make --label in.pdf --out out.pdf"""
import io, re, sys, html, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from cbase import ConnectorError, run_cli

NOTE = re.compile(r"(#\d+)\s*,\s*(.+?)\s*,\s*(PAID|COD\s*[\d\s.]+\s*Ft)", re.S)
import os
# Filler words cut from the goods so the product fits in big letters: LABEL_BIG_DROP_WORDS in .env, comma separated.
DROP = tuple(w.strip() for w in os.getenv("LABEL_BIG_DROP_WORDS", "").split(",") if w.strip())

def parse_note(text):
    """→ {"order", "goods", "payment"} from the label text, or None when the note is not there."""
    m = NOTE.search(" ".join((text or "").split()))
    if not m: return None
    goods = m.group(2)
    for w in DROP: goods = goods.replace(w, "")
    goods = re.sub(r"\s+", " ", goods).strip(" ,")
    pay = m.group(3)
    pay = "FIZETVE" if pay == "PAID" else "UTÁNVÉT " + re.sub(r"\s+", " ", pay[3:]).strip()
    return {"order": m.group(1), "goods": goods.upper(), "payment": pay}

def band_html(order, goods, payment):
    e = html.escape
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
@page {{ size: 100mm 150mm; margin: 0 }} html,body {{ margin:0; width:100mm; height:150mm; font-family: Arial, Helvetica, sans-serif; color:#000 }}
.b {{ position:absolute; top:92mm; left:4mm; right:4mm; border-top:0.8mm solid #000; padding-top:2mm; text-align:center }}
.o {{ font-size:19mm; font-weight:900; line-height:1 }} .g {{ font-size:7.5mm; font-weight:700; margin-top:2mm; text-transform:uppercase }}
.p {{ display:inline-block; font-size:6mm; font-weight:900; border:0.6mm solid #000; padding:0.5mm 3mm; margin-top:2mm }}
</style></head><body><div class="b"><div class="o">{e(order)}</div><div class="g">{e(goods)}</div><div class="p">{e(payment)}</div></div></body></html>"""

def compose(label_bytes):
    """Carrier label PDF bytes → 100x150 mm sticker PDF bytes. Raises when the note cannot be read (never guesses an order)."""
    from pypdf import PdfReader, PdfWriter, Transformation
    gls = PdfReader(io.BytesIO(label_bytes)).pages[0]
    info = parse_note(gls.extract_text())
    if not info: raise ConnectorError("[big label] the order number is not on the label note: print the carrier label as it is")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(); pg.set_content(band_html(**info))
        base = pg.pdf(width="100mm", height="150mm", print_background=True); b.close()
    mm = 72 / 25.4
    w = PdfWriter(clone_from=io.BytesIO(base))
    w.pages[0].merge_transformed_page(gls, Transformation().translate(7.5 * mm, (150 - 85 - 3) * mm))
    out = io.BytesIO(); w.write(out)
    return out.getvalue(), info

def make(label, out):
    pdf, info = compose(pathlib.Path(label).read_bytes())
    pathlib.Path(out).write_bytes(pdf)
    return {"order": info["order"], "out": out}

OPS = {"make": make}
if __name__ == "__main__": sys.exit(run_cli(OPS))
