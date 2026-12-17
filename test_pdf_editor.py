"""Self-check: .venv/bin/python test_pdf_editor.py [extra.pdf ...]"""
import sys
import tempfile
from pathlib import Path

import pymupdf

import pdf_editor as E

ARIAL = "/System/Library/Fonts/Supplemental/Arial.ttf"
XMP = '<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/"><dc>test-xmp</dc></x:xmpmeta><?xpacket end="w"?>'


def make_pdf() -> bytes:
    doc = pymupdf.open()
    p = doc.new_page()
    p.insert_text((72, 100), "Hello brave world", fontname="arial", fontfile=ARIAL, fontsize=14, color=(0.8, 0, 0))
    p.insert_text((72, 117), "Second line stays", fontname="arial", fontfile=ARIAL, fontsize=14)
    p.insert_text((72, 160), "Helvetica base text", fontname="helv", fontsize=12)
    p.draw_rect((60, 80, 300, 125), color=(0, 0, 1))
    p2 = doc.new_page()
    p2.set_rotation(90)
    p2.insert_text((72, 100), "Rotated page text", fontname="arial", fontfile=ARIAL, fontsize=12)
    doc.set_metadata({"title": "Orig Title", "author": "Someone", "producer": "OrigProducer",
                      "creator": "OrigCreator", "creationDate": "D:20200101000000Z",
                      "modDate": "D:20200102000000Z", "subject": "S", "keywords": "k1, k2"})
    doc.set_xml_metadata(XMP)
    doc.subset_fonts()
    return doc.tobytes()


def span(page, text):
    return next((i, s) for i, s in enumerate(E.page_spans(page)) if s["text"].replace("\xa0", " ") == text)


def check_metadata(orig: bytes, out: bytes):
    a, b = pymupdf.open(stream=orig), pymupdf.open(stream=out)
    assert out.startswith(orig), "output is not an incremental update of the original"
    assert a.metadata == b.metadata, (a.metadata, b.metadata)
    assert a.get_xml_metadata() == b.get_xml_metadata()
    ia, ib = a.xref_get_key(-1, "Info"), b.xref_get_key(-1, "Info")
    if ia[0] == "xref":
        assert a.xref_object(int(ia[1].split()[0])) == b.xref_object(int(ib[1].split()[0]))


def test_synthetic():
    orig = make_pdf()
    E.open_pdf(orig, "t.pdf")
    doc = E.STATE["doc"]
    p = doc[0]
    drawings = len(p.get_drawings())

    i, before = span(p, "Hello brave world")
    E.apply_edit(0, i, before["text"], "Hello world brave")
    _, after = span(p, "Hello world brave")
    assert after["font"] == before["font"] and after["color"] == before["color"]
    assert abs(after["size"] - before["size"]) < 0.01
    assert all(abs(x - y) < 0.5 for x, y in zip(after["origin"], before["origin"]))
    span(p, "Second line stays")  # neighbour untouched
    assert len(p.get_drawings()) == drawings, "vector graphics changed"
    fonts = {f[0] for f in p.get_fonts()}

    i, s = span(p, "Hello world brave")  # re-edit the same span
    E.apply_edit(0, i, s["text"], "Hello brave")
    span(p, "Hello brave")
    assert {f[0] for f in p.get_fonts()} <= fonts, "a new font object was added"

    i, s = span(p, "Hello brave")
    try:
        E.apply_edit(0, i, s["text"], "Hello Zebra")
        raise AssertionError("missing glyph not rejected")
    except E.EditError as e:
        assert "'Z'" in str(e), e
    span(p, "Hello brave")  # rejected edit left the page alone

    i, s = span(p, "Helvetica base text")  # simple (non-Type0) font path
    E.apply_edit(0, i, s["text"], "Helvetica edited text!")
    assert span(p, "Helvetica edited text!")[1]["font"] == s["font"]

    i, s = span(doc[1], "Rotated page text")
    E.apply_edit(1, i, s["text"], "Rotated text page")
    r = span(doc[1], "Rotated text page")[1]
    assert all(abs(x - y) < 0.5 for x, y in zip(r["origin"], s["origin"])) and r["dir"] == s["dir"]

    check_metadata(orig, E.export())
    print("synthetic: ok")


def test_real(path: str):
    orig = Path(path).read_bytes()
    E.open_pdf(orig, Path(path).name)
    doc = E.STATE["doc"]
    edited = 0
    for i, s in enumerate(E.page_spans(doc[0])):
        new = s["text"][::-1]  # same characters, so every glyph is in the subset
        if len(s["text"].strip()) < 4 or new == s["text"]:
            continue
        try:
            E.apply_edit(0, i, s["text"], new)
        except E.EditError as e:
            print(f"  {path}: span {i} refused: {e}")
            continue
        norm = lambda t: t.replace("\xa0", " ")
        got = [x for x in E.page_spans(doc[0]) if norm(x["text"]) == norm(new)]
        assert got and got[0]["font"] == s["font"], (s["text"], [x["text"] for x in E.page_spans(doc[0])][:20])
        edited += 1
        break
    out = E.export()
    check_metadata(orig, out)
    png = Path(tempfile.gettempdir()) / (Path(path).stem + "-edited-p1.png")
    pymupdf.open(stream=out)[0].get_pixmap(dpi=110).save(png)
    print(f"real {Path(path).name}: ok ({edited} edit) preview {png}")


if __name__ == "__main__":
    test_synthetic()
    for f in sys.argv[1:]:
        test_real(f)
