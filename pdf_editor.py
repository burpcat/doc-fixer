"""Edit text in a PDF from the browser, keeping the PDF's own fonts and metadata.

    .venv/bin/python pdf_editor.py [file.pdf]

How fidelity is kept:
  * Edited text is re-drawn with the *original embedded font object* (same xref),
    encoded through that font's own ToUnicode map. No font is re-embedded or swapped.
  * Only the edited span's text is removed (images and vector graphics are left alone).
  * The output is an incremental update appended to the original bytes, so the Info
    dictionary, XMP metadata, and every untouched object stay byte-identical.
"""
import json
import re
import shutil
import sys
import tempfile
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pymupdf

TMP = Path(tempfile.mkdtemp(prefix="pdf-editor-"))
STATE = {"doc": None, "name": None, "scratch": None, "ink": {}}


class EditError(Exception):
    pass


# ---------- font encoding ----------

def _utf16(hexstr: bytes) -> str:
    return bytes.fromhex(hexstr.decode()).decode("utf-16-be", "ignore")


def parse_tounicode(data: bytes) -> dict[str, list[bytes]]:
    """Reverse a ToUnicode CMap: unicode text -> candidate character codes."""
    out: dict[str, list[bytes]] = {}
    add = lambda uni, code: uni and out.setdefault(uni, []).append(code)
    for block in re.findall(rb"beginbfchar(.*?)endbfchar", data, re.S):
        for src, dst in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", block):
            add(_utf16(dst), bytes.fromhex(src.decode()))
    for block in re.findall(rb"beginbfrange(.*?)endbfrange", data, re.S):
        for lo, hi, dst in re.findall(
            rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]*>|\[[^\]]*\])", block
        ):
            n, lo_i, hi_i = len(lo) // 2, int(lo, 16), int(hi, 16)
            if dst.startswith(b"["):
                for k, d in enumerate(re.findall(rb"<([0-9A-Fa-f]*)>", dst)):
                    add(_utf16(d), (lo_i + k).to_bytes(n, "big"))
            else:
                base, dn = int(dst[1:-1], 16), (len(dst) - 2) // 2
                for k in range(min(hi_i - lo_i, 0xFFFF) + 1):
                    uni = (base + k).to_bytes(dn, "big").decode("utf-16-be", "ignore")
                    add(uni, (lo_i + k).to_bytes(n, "big"))
    return out


def _ref(v: str) -> int:
    return int(v.split()[0])


def font_codes(doc, xref: int) -> dict[str, list[bytes]]:
    """unicode -> candidate codes in this font's own encoding (glyphs not yet verified)."""
    subtype = doc.xref_get_key(xref, "Subtype")[1]
    enc_t, enc = doc.xref_get_key(xref, "Encoding")
    tu_t, tu = doc.xref_get_key(xref, "ToUnicode")
    if subtype == "/Type0" and enc != "/Identity-H":
        raise EditError(f"Font encoding {enc} is not supported (only Identity-H).")
    codes = parse_tounicode(doc.xref_stream(_ref(tu))) if tu_t == "xref" else {}
    if not codes:
        if subtype == "/Type0" or enc_t not in ("name", "null"):
            raise EditError("This font has no usable ToUnicode map, so it can't be re-encoded.")
        codec = {"/WinAnsiEncoding": "cp1252", "/MacRomanEncoding": "mac_roman"}.get(enc, "latin-1")
        for b in range(32, 256):
            try:
                codes.setdefault(bytes([b]).decode(codec), []).append(bytes([b]))
            except UnicodeDecodeError:
                pass
    for a, b in ((" ", "\xa0"), ("\xa0", " ")):  # one space glyph often maps to U+00A0
        if a not in codes and b in codes:
            codes[a] = codes[b]
    return codes


def test_ink(xref: int, codes: list[bytes]) -> None:
    """Draw each code with the real font on a scratch page; a glyph exists if it leaves ink
    that differs from .notdef. Catches subset fonts whose glyph slots were emptied."""
    ink, sd = STATE["ink"], STATE["scratch"]  # scratch: 2nd handle on the input, never saved
    codes = [c for c in dict.fromkeys(codes) if (xref, c) not in ink]
    if not codes:
        return
    cell = 60
    cells = [bytes(len(codes[0]))] + codes  # cell 0: .notdef reference
    page = sd.new_page(width=cell * len(cells), height=cell)
    sd.xref_set_key(page.xref, "Resources", f"<</Font<</F {xref} 0 R>>>>")
    ops = "".join(f"BT /F 36 Tf {k * cell + 10} 16 Td <{c.hex()}> Tj ET\n" for k, c in enumerate(cells))
    cx = sd.get_new_xref()
    sd.update_object(cx, "<<>>")
    sd.update_stream(cx, ops.encode())
    sd.xref_set_key(page.xref, "Contents", f"{cx} 0 R")
    pix = page.get_pixmap(colorspace=pymupdf.csGRAY, dpi=72, alpha=False)
    sd.delete_page(-1)
    rows = [pix.samples[y * pix.stride: y * pix.stride + pix.width] for y in range(pix.height)]
    crop = lambda k: b"".join(r[k * cell:(k + 1) * cell] for r in rows)
    notdef = crop(0)
    for k, c in enumerate(codes, 1):
        px = crop(k)
        ink[(xref, c)] = min(px) < 160 and px != notdef


def resolve(xref: int, codes: dict[str, list[bytes]], text: str) -> dict[str, bytes]:
    """For each substring of text the font maps, pick the first code that really has a glyph."""
    keys = {text[i:i + n] for n in (1, 2, 3) for i in range(len(text)) if text[i:i + n] in codes}
    test_ink(xref, [c for k in keys if not k.isspace() for c in codes[k][:4]])
    out = {}
    for k in keys:
        good = [c for c in codes[k][:4] if k.isspace() or STATE["ink"][(xref, c)]]
        if good:
            out[k] = good[0]
    return out


def encode(text: str, codes: dict[str, bytes]) -> tuple[str, list[str]]:
    """Build a TJ array body. Missing space glyphs become a positioning gap."""
    parts, cur, missing, i = [], b"", [], 0
    while i < len(text):
        for size in (3, 2, 1):  # longest match first, so ligature glyphs are reused
            if text[i:i + size] in codes:
                cur += codes[text[i:i + size]]
                i += size
                break
        else:
            if text[i] in " \xa0":
                parts += [f"<{cur.hex()}>", "-250"]
                cur = b""
            elif text[i] not in missing:
                missing.append(text[i])
            i += 1
    parts.append(f"<{cur.hex()}>")
    return " ".join(parts), missing


# ---------- page operations ----------

def page_spans(page) -> list[dict]:
    flags = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP
    out = []
    for block in page.get_text("dict", flags=flags)["blocks"]:
        for line in block.get("lines", []):
            for s in line["spans"]:
                if s["text"].strip():
                    out.append({**s, "dir": line["dir"]})
    return out


def pick_font(doc, page, span) -> tuple[int, dict[str, list[bytes]]]:
    want = span["font"].split("+", 1)[-1]
    cands = [f[0] for f in page.get_fonts(full=True) if f[3].split("+", 1)[-1] == want]
    if not cands:
        raise EditError(f"Couldn't locate the embedded font '{want}' for this text.")
    usable, err = [], None
    for xref in dict.fromkeys(cands):  # same name can be several subsets: take the one that fits
        try:
            codes = font_codes(doc, xref)
        except EditError as e:
            err = e
            continue
        if not encode(span["text"], resolve(xref, codes, span["text"]))[1]:
            return xref, codes
        usable.append((xref, codes))
    if usable:
        return usable[0]
    raise err


def add_font_resource(doc, page, font_xref: int) -> str:
    name = f"FEd{font_xref}"
    t, v = doc.xref_get_key(page.xref, "Resources")
    if t == "xref":
        holder, prefix = _ref(v), ""
    elif t == "dict":
        holder, prefix = page.xref, "Resources/"
    else:
        raise EditError("Page has no resource dictionary.")
    ft, fv = doc.xref_get_key(holder, prefix + "Font")
    if ft == "xref":
        doc.xref_set_key(_ref(fv), name, f"{font_xref} 0 R")
    else:
        doc.xref_set_key(holder, prefix + "Font/" + name, f"{font_xref} 0 R")
    return name


def apply_edit(pno: int, idx: int, old: str, new: str) -> None:
    doc = STATE["doc"]
    page = doc[pno]
    spans = page_spans(page)
    if idx >= len(spans) or spans[idx]["text"] != old:
        raise EditError("The page changed since it was loaded. Reload and try again.")
    span = spans[idx]
    if new == old:
        return
    xref, codes = pick_font(doc, page, span)
    tj, missing = encode(new, resolve(xref, codes, new))
    if missing:
        raise EditError(
            "The PDF's embedded font has no glyphs for: " + " ".join(repr(c) for c in missing)
            + ". (Embedded fonts are usually subsets of the characters already in the document.)"
        )

    # Remove only this span's glyphs: a thin band through the line catches its chars,
    # not the neighbouring lines'.
    x0, y0, x1, y1 = span["bbox"]
    ox, oy = span["origin"]
    sz, d = span["size"], pymupdf.Point(span["dir"])
    if abs(d.y) < 1e-3:  # horizontal in view space
        pad = min(1, (x1 - x0) / 4)
        band = pymupdf.Rect(x0 + pad, oy - 0.55 * sz * d.x, x1 - pad, oy - 0.1 * sz * d.x).normalize()
    else:  # rotated page / vertical text: shrink the bbox
        band = pymupdf.Rect(span["bbox"]) + (sz * 0.1, sz * 0.1, -sz * 0.1, -sz * 0.1)
    page.add_redact_annot(band, fill=False, cross_out=False)
    page.apply_redactions(
        images=pymupdf.PDF_REDACT_IMAGE_NONE,
        graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
        text=pymupdf.PDF_REDACT_TEXT_REMOVE,
    )

    # Re-draw with the original font object, at the original origin/size/colour/direction.
    inv = ~page.transformation_matrix
    p = pymupdf.Point(ox, oy) * inv
    lin = pymupdf.Matrix(inv.a, inv.b, inv.c, inv.d, 0, 0)
    v = d * lin
    a, b = v.x / abs(v), v.y / abs(v)
    c = span["color"]
    r, g, bl = (c >> 16 & 255) / 255, (c >> 8 & 255) / 255, (c & 255) / 255
    fname = add_font_resource(doc, page, xref)
    if not page.is_wrapped:
        page.wrap_contents()
    stream = (
        f"q BT /{fname} {sz:g} Tf {r:.4g} {g:.4g} {bl:.4g} rg "
        f"{a:.6g} {b:.6g} {-b:.6g} {a:.6g} {p.x:.3f} {p.y:.3f} Tm [{tj}] TJ ET Q\n"
    )
    new_xref = doc.get_new_xref()
    doc.update_object(new_xref, "<<>>")
    doc.update_stream(new_xref, stream.encode())
    conts = page.get_contents() + [new_xref]
    doc.xref_set_key(page.xref, "Contents", "[" + " ".join(f"{x} 0 R" for x in conts) + "]")


def open_pdf(data: bytes, name: str) -> None:
    probe = pymupdf.open(stream=data, filetype="pdf")
    if probe.needs_pass:
        raise EditError("Password-protected PDFs aren't supported.")
    probe.close()
    for d in (STATE["doc"], STATE["scratch"]):
        if d:
            d.close()
    path = TMP / "working.pdf"  # the original file is never written to
    path.write_bytes(data)
    STATE.update(doc=pymupdf.open(path), scratch=pymupdf.open(stream=data, filetype="pdf"),
                 name=Path(name).name or "document.pdf", ink={})


def export() -> bytes:
    doc = STATE["doc"]
    try:  # can_save_incrementally() reports False after redactions even though it works
        doc.saveIncr()  # appends changes; original bytes (incl. metadata) untouched
        return Path(doc.name).read_bytes()
    except Exception:
        return doc.tobytes()  # damaged/repaired input: full rewrite, Info dict copied as-is


# ---------- web ----------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code=200, body=b"", ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path, doc = urlparse(self.path).path, STATE["doc"]
        if path == "/":
            return self.send(body=PAGE, ctype="text/html; charset=utf-8")
        if not doc:
            return self.send(404, "No PDF open", "text/plain")
        try:
            if path == "/doc":
                pages = [{"w": p.rect.width, "h": p.rect.height} for p in doc]
                return self.send(body={"name": STATE["name"], "pages": pages})
            if m := re.fullmatch(r"/page/(\d+)\.png", path):
                pix = doc[int(m[1])].get_pixmap(dpi=144)
                return self.send(body=pix.tobytes("png"), ctype="image/png")
            if m := re.fullmatch(r"/spans/(\d+)", path):
                spans = page_spans(doc[int(m[1])])
                return self.send(body=[
                    {"i": i, "text": s["text"], "bbox": s["bbox"], "size": s["size"]}
                    for i, s in enumerate(spans)
                ])
            if path == "/download":
                stem = Path(STATE["name"]).stem
                return self.send(body=export(), ctype="application/pdf", headers={
                    "Content-Disposition": f'attachment; filename="{stem}-edited.pdf"'})
        except (IndexError, ValueError):
            return self.send(404, "Not found", "text/plain")
        self.send(404, "Not found", "text/plain")

    def do_POST(self):
        url = urlparse(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            if url.path == "/open":
                open_pdf(body, parse_qs(url.query).get("name", ["document.pdf"])[0])
                return self.send(body={"ok": True})
            if url.path == "/edit" and STATE["doc"]:
                e = json.loads(body)
                apply_edit(int(e["page"]), int(e["i"]), str(e["old"]), str(e["text"]))
                return self.send(body={"ok": True})
        except EditError as e:
            return self.send(422, str(e), "text/plain")
        except Exception as e:  # bad upload etc.: report, keep serving
            return self.send(400, f"{type(e).__name__}: {e}", "text/plain")
        self.send(404, "Not found", "text/plain")


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>PDF text editor</title>
<style>
  body{margin:0;font:14px system-ui,sans-serif;background:#525659}
  header{position:sticky;top:0;z-index:9;display:flex;gap:12px;align-items:center;
    padding:8px 16px;background:#323639;color:#eee}
  header b{font-weight:600}
  #msg{flex:1;color:#bbb} #msg.err{color:#ff8a80}
  button,label.btn{font:inherit;padding:5px 12px;border:0;border-radius:4px;cursor:pointer;
    background:#1a73e8;color:#fff} button:disabled{opacity:.4;cursor:default}
  label.btn input{display:none}
  .page{position:relative;margin:16px auto;background:#fff;box-shadow:0 2px 10px #0009;max-width:96vw}
  .page img{display:block;width:100%;user-select:none}
  .span{position:absolute;cursor:text;border-radius:2px}
  .span:hover{outline:1px solid #1a73e8;background:#1a73e81f}
  .page input{position:absolute;z-index:2;margin:0;padding:0 2px;border:1px solid #1a73e8;
    background:#fff;outline:none;box-shadow:0 1px 6px #0004}
  #empty{color:#ccc;text-align:center;margin-top:30vh;font-size:16px}
</style></head><body>
<header>
  <b>PDF text editor</b>
  <label class="btn">Open PDF…<input type="file" id="file" accept=".pdf,application/pdf"></label>
  <span id="msg"></span>
  <button id="dl" disabled>Download edited PDF</button>
</header>
<main id="pages"><p id="empty">Open a PDF, then click any text to edit it. Enter saves, Esc cancels.</p></main>
<script>
const $ = s => document.querySelector(s), pagesEl = $('#pages');
let info = null;
const msg = (t, err) => { $('#msg').textContent = t; $('#msg').className = err ? 'err' : ''; };

async function api(url, opts) {
  const r = await fetch(url, opts);
  if (!r.ok) throw new Error(await r.text());
  return r;
}

async function load() {
  try { info = await (await api('/doc')).json(); } catch { return; }
  document.title = info.name + ' – PDF text editor';
  pagesEl.innerHTML = '';
  info.pages.forEach((p, n) => {
    const div = document.createElement('div');
    div.className = 'page';
    div.style.width = (p.w * 1.5) + 'px';
    div.style.aspectRatio = p.w + ' / ' + p.h;
    div.innerHTML = '<img alt="Page ' + (n + 1) + '">';
    pagesEl.append(div);
    renderPage(n);
  });
  $('#dl').disabled = false;
  msg(info.name + ' · ' + info.pages.length + ' page(s)');
}

async function renderPage(n) {
  const div = pagesEl.children[n], p = info.pages[n];
  div.querySelector('img').src = '/page/' + n + '.png?t=' + Date.now();
  const spans = await (await api('/spans/' + n)).json();
  div.querySelectorAll('.span,input').forEach(e => e.remove());
  for (const s of spans) {
    const [x0, y0, x1, y1] = s.bbox, el = document.createElement('div');
    el.className = 'span';
    el.title = s.text;
    Object.assign(el.style, {left: x0 / p.w * 100 + '%', top: y0 / p.h * 100 + '%',
      width: (x1 - x0) / p.w * 100 + '%', height: (y1 - y0) / p.h * 100 + '%'});
    el.onclick = () => edit(div, el, n, s);
    div.append(el);
  }
}

function edit(div, el, n, s) {
  div.querySelector('input')?.remove();
  const scale = div.clientWidth / info.pages[n].w, inp = document.createElement('input');
  inp.value = s.text;
  Object.assign(inp.style, {left: el.style.left, top: el.style.top, height: el.style.height,
    minWidth: el.style.width, fontSize: s.size * scale + 'px',
    width: (s.text.length + 3) * s.size * scale * 0.55 + 'px'});
  let done = false;
  const finish = async save => {
    if (done) return; done = true;
    const text = inp.value; inp.remove();
    if (!save || text === s.text) return;
    msg('Saving…');
    try {
      await api('/edit', {method: 'POST', body: JSON.stringify({page: n, i: s.i, old: s.text, text})});
      msg('Edited page ' + (n + 1));
    } catch (e) { msg(e.message, true); }
    renderPage(n);
  };
  inp.onkeydown = e => { if (e.key === 'Enter') finish(true); if (e.key === 'Escape') finish(false); };
  inp.onblur = () => finish(true);
  div.append(inp); inp.focus(); inp.select();
}

$('#file').onchange = async e => {
  const f = e.target.files[0]; if (!f) return;
  msg('Opening…');
  try { await api('/open?name=' + encodeURIComponent(f.name), {method: 'POST', body: f}); load(); }
  catch (err) { msg(err.message, true); }
  e.target.value = '';
};
$('#dl').onclick = () => { location.href = '/download'; };
load();
</script></body></html>"""


def main():
    if len(sys.argv) > 1:
        src = Path(sys.argv[1])
        open_pdf(src.read_bytes(), src.name)
    try:
        server = HTTPServer(("127.0.0.1", 8765), Handler)
    except OSError:
        server = HTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"PDF editor running at {url}  (Ctrl+C to stop)")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
