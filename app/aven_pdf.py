# -*- coding: utf-8 -*-
"""
Aven PDF v7 — editor de PDF local, construido con código propio siguiendo el
mapa de funciones obtenido con REA de Nitro PDF Pro 26 (módulos np_*).
Corre en la laptop del usuario, sin administrador, sin internet:
    python aven_pdf.py   ->  http://127.0.0.1:8899
Dependencias: pypdf, pymupdf (pip install --user pypdf pymupdf)
"""
import base64, io, json, zipfile, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pymupdf
from pypdf import PdfReader, PdfWriter

PORT = 8899

def b64d(s): return base64.b64decode(s)
def b64e(b): return base64.b64encode(b).decode()

def P(d):
    """Bytes del PDF del pedido. Si vino por doc_id, el despachador ya dejo
    los bytes crudos en d['_raw']: antes CADA llamada (cada pagina dibujada)
    volvia a codificar el archivo entero a base64 solo para decodificarlo."""
    raw = d.get("_raw")
    if raw is not None: return raw
    return b64d(d["pdf"])

def parse_pages(spec, total):
    """'1-3,5' -> [0,1,2,4] (índices 0-based, sin duplicados, en orden)."""
    out = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part: continue
        if "-" in part:
            a, b = part.split("-", 1)
            try: rng = range(int(a), int(b) + 1)
            except ValueError: raise ValueError("Páginas no válidas: usa números y rangos como 1-3,5")
            if int(b) < int(a):
                raise ValueError("Rango invertido: " + part + " (la página final no puede ser menor que la inicial)")
        else:
            try: rng = [int(part)]
            except ValueError: raise ValueError("Páginas no válidas: usa números y rangos como 1-3,5")
        for n in rng:
            if 1 <= n <= total and (n - 1) not in out:
                out.append(n - 1)
    return out

def api_info(d):
    data = P(d)
    try: doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception: raise ValueError("El archivo no es un PDF válido o está dañado")
    if doc.is_encrypted and not doc.authenticate(d.get("password") or ""):
        raise ValueError("El PDF está protegido con contraseña: se te pedirá en una ventana al abrirlo")
    md = doc.metadata or {}
    out = {"pages": doc.page_count, "encrypted": doc.is_encrypted,
            "title": md.get("title") or "", "author": md.get("author") or "",
            "creator": md.get("creator") or "", "producer": md.get("producer") or "",
            "size_kb": round(len(data) / 1024, 1),
            "page_sizes": [[round(p.rect.width), round(p.rect.height)] for p in doc],
            "bookmarks": len(doc.get_toc()),
            "toc": [[lv, t, pg] for (lv, t, pg) in doc.get_toc()]}
    if d.get("thumb") and doc.page_count:
        try:
            _z = 0.3
            try: _z = min(1.6, max(0.1, float(d.get("thumbz") or 0.3)))
            except Exception: pass
            _pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(_z, _z))
            out["thumb"] = b64e(_pix.tobytes("png"))
        except Exception:
            pass
    return out


# ===== Almacén de documentos (1.7): el cliente sube el PDF una sola vez y
# después todo viaja con un doc_id corto. Sin esto, CADA página dibujada
# volvía a subir el archivo entero (un PDF de 31 MB = minutos por cambio).
import threading, uuid, time
from collections import OrderedDict
DOCS = OrderedDict()
DOCS_LOCK = threading.Lock()
DOCS_MAX_BYTES = 600 * 1024 * 1024

def store_doc(data):
    did = uuid.uuid4().hex[:12]
    with DOCS_LOCK:
        DOCS[did] = data
        total = sum(len(v) for v in DOCS.values())
        while (total > DOCS_MAX_BYTES or len(DOCS) > 40) and len(DOCS) > 1:
            _, old = DOCS.popitem(last=False)
            total -= len(old)
    return did

RENDER_CACHE = OrderedDict()
RENDER_CACHE_BYTES = [0]
RENDER_CACHE_MAX_BYTES = 150 * 1024 * 1024
RENDER_LOCK = threading.Lock()

def api_open(d):
    """Registra el PDF en el almacén y devuelve su info + doc_id."""
    data = P(d)
    info = api_info(d)
    info["doc_id"] = store_doc(data)
    return info

def api_fetch_doc(d):
    """Devuelve el PDF guardado bajo un doc_id (lo usa Deshacer/Rehacer,
    que ya no guarda copias enteras del archivo en la ventana)."""
    with DOCS_LOCK:
        data = DOCS.get(d.get("doc_id") or "")
    if data is None:
        raise ValueError("El documento ya no está en la memoria del programa (se abrieron otros después).")
    return {"pdf": b64e(data)}

def api_render(d):
    _ckey = None
    if d.get("doc_id"):
        _ckey = (d["doc_id"], int(d.get("page", 0)),
                 round(float(d.get("zoom", 1.4)), 3), d.get("password") or "")
        with RENDER_LOCK:
            _hit = RENDER_CACHE.get(_ckey)
            if _hit is not None:
                RENDER_CACHE.move_to_end(_ckey)
                return dict(_hit)
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if doc.is_encrypted and not doc.authenticate(d.get("password") or ""):
        raise ValueError("El PDF está protegido: escribe su contraseña en Acceso (pestaña Archivo)")
    _pno = int(d.get("page", 0))
    if not 0 <= _pno < doc.page_count:
        raise ValueError("La página %d no existe: el documento tiene %d páginas" % (_pno + 1, doc.page_count))
    page = doc[_pno]
    zoom = float(d.get("zoom", 1.4))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
    out = {"png": b64e(pix.tobytes("png")), "pages": doc.page_count,
           "w": pix.width, "h": pix.height}
    if _ckey:
        with RENDER_LOCK:
            _old = RENDER_CACHE.get(_ckey)
            if _old is not None: RENDER_CACHE_BYTES[0] -= len(_old["png"])
            RENDER_CACHE[_ckey] = out
            RENDER_CACHE_BYTES[0] += len(out["png"])
            while RENDER_CACHE_BYTES[0] > RENDER_CACHE_MAX_BYTES and len(RENDER_CACHE) > 1:
                _k, _v = RENDER_CACHE.popitem(last=False)
                RENDER_CACHE_BYTES[0] -= len(_v["png"])
    return out

def _reader(d, data=None):
    """PdfReader que SÍ descifra (1.35): si el PDF está protegido, lo
    abre con la contraseña del pedido y, si no abre, el error sale en
    español. Antes extraer/dividir/reordenar fallaban con cualquier
    PDF protegido, incluso con la clave correcta."""
    r = PdfReader(io.BytesIO(P(d) if data is None else data))
    if r.is_encrypted:
        try: ok = r.decrypt(d.get("password") or "")
        except Exception: ok = 0
        if not ok:
            raise ValueError("El PDF está protegido con contraseña: ábrelo primero con su contraseña.")
    return r


def _meta_de(r):
    try:
        return {k: v for k, v in (r.metadata or {}).items()
                if v and k != "/Producer"}
    except Exception:
        return {}


def _writer_out(w, r, d, encrypt=True, prot_r=None):
    """Escribe el PdfWriter conservando los metadatos de r y, si el
    documento de protección (prot_r, por defecto r) estaba cifrado, su
    protección: misma clave de apertura conocida y permisos originales.
    Estricto (1.36): si los permisos no se pueden leer o el cifrado
    falla, el error se muestra — nunca sale una copia degradada en
    silencio. La clave de propietario original no se puede leer del
    archivo (va con hash): se conserva si la conocida lo es; si es
    solo la de apertura, la copia recibe una de propietario nueva y
    desconocida, para que los permisos sigan mandando (dentro de la
    app, «Quitar contraseña» con la de apertura la retira)."""
    md = _meta_de(r)
    if md:
        try: w.add_metadata(md)
        except Exception: pass
    pr = prot_r if prot_r is not None else r
    if encrypt and getattr(pr, "is_encrypted", False):
        pw = d.get("password") or ""
        permissions = pr.user_access_permissions
        if permissions is None:
            raise ValueError("No se pudieron conservar los permisos del PDF protegido.")
        owner_pw = pw if pw and pr.decrypt(pw) == 2 else uuid.uuid4().hex
        w.encrypt(pw, owner_pw, permissions_flag=permissions,
                  algorithm="AES-256")
    buf = io.BytesIO(); w.write(buf)
    return buf.getvalue()


def api_merge(d):
    w = PdfWriter()
    _items = []
    if d.get("doc_ids"):
        for _did in d["doc_ids"]:
            with DOCS_LOCK:
                _data = DOCS.get(_did)
            if _data is None:
                raise ValueError("Uno de los PDF ya no está en la memoria del programa: vuelve a elegirlo.")
            _items.append(_data)
    else:
        if not d.get("pdfs"):
            raise ValueError("No llegaron los archivos a unir: elige los PDF de nuevo.")
        _items = [b64d(x) for x in d["pdfs"]]
    _first = None; _prot = None
    for _k, item in enumerate(_items, 1):
        r = _reader(d, item if isinstance(item, (bytes, bytearray)) else b64d(item))
        if _first is None: _first = r
        if _prot is None and r.is_encrypted: _prot = r
        w.append(r)
        if d.get("_prog"): d["_prog"](_k * 100 // max(1, len(_items)))
    # Unir conserva metadatos y marcadores del primer documento; si
    # alguno venía protegido y su contraseña es la conocida, el
    # combinado sale protegido con esa clave y sus permisos: la
    # protección no se pierde en silencio al combinar (1.36).
    return {"_raw_out": _writer_out(w, _first, d, prot_r=_prot or _first),
            "pages": len(w.pages)}

def api_extract(d):
    r = _reader(d)
    idx = parse_pages(d.get("pages", ""), len(r.pages))
    if not idx: raise ValueError("Indica páginas, p. ej. 1-3,5")
    w = PdfWriter()
    w.append(r, pages=idx)
    return {"_raw_out": _writer_out(w, r, d), "pages": len(w.pages)}

def api_split_each(d):
    r = _reader(d)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        for i, p in enumerate(r.pages, 1):
            w = PdfWriter(); w.append(r, pages=[i - 1])
            z.writestr(f"pagina_{i:03d}.pdf", _writer_out(w, r, d))
    return {"zip": b64e(zbuf.getvalue()), "pages": len(r.pages)}

def api_split(d):
    r = _reader(d)
    total = len(r.pages)
    parts = []
    if d.get("mode") == "ranges":
        spec = (d.get("spec") or "").strip()
        if not spec: raise ValueError("Escribe los rangos, p. ej. 1-3, 5-6")
        toks = [t.strip() for t in spec.split(",") if t.strip()]
        for k, t in enumerate(toks, 1):
            idx = parse_pages(t, total)
            if not idx: raise ValueError("Rango no válido: " + t)
            parts.append((f"parte_{k:02d}_pag_{t.replace('-', '_a_')}.pdf", idx))
    else:
        try: n = int(d.get("n", 1))
        except Exception: raise ValueError("El tamaño de parte debe ser un número")
        if n < 1: raise ValueError("El tamaño de parte debe ser 1 o más")
        for k, i in enumerate(range(0, total, n), 1):
            g = list(range(i, min(i + n, total)))
            a, b = g[0] + 1, g[-1] + 1
            nm = f"parte_{k:02d}_pag_{a}.pdf" if a == b else f"parte_{k:02d}_pag_{a}_a_{b}.pdf"
            parts.append((nm, g))
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        for _k, (nm, idx) in enumerate(parts, 1):
            w = PdfWriter()
            w.append(r, pages=idx)
            z.writestr(nm, _writer_out(w, r, d))
            if d.get("_prog"): d["_prog"](_k * 100 // max(1, len(parts)))
    return {"zip": b64e(zbuf.getvalue()), "parts": len(parts)}

def _open_tol(d):
    """Abre el PDF y lo autentica con la contraseña del pedido. Si sigue
    protegido, el error sale en español claro (antes pymupdf soltaba
    «File has not been decrypted» en inglés)."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if doc.needs_pass and doc.authenticate(d.get("password", "")) <= 0:
        raise ValueError("El PDF está protegido con contraseña: escríbela en el campo de Acceso (pestaña Archivo) y vuelve a intentarlo.")
    return doc

def _save_keep(doc, d, garbage=3, new_document=False):
    """Guarda conservando la protección: en el mismo documento,
    PDF_ENCRYPT_KEEP conserva el cifrado original EXACTO (clave de
    propietario y permisos incluidos). Editar jamás quita la
    contraseña en silencio; solo api_decrypt («Quitar contraseña»)
    la elimina, y api_encrypt pone la nueva."""
    kw = dict(garbage=garbage, deflate=True,
              encryption=pymupdf.PDF_ENCRYPT_KEEP)
    if new_document:
        # El documento es una reconstrucción (OCR, aspecto escaneado,
        # enderezar): no hay cifrado que «mantener», se reaplica.
        r = _reader(d)
        if r.is_encrypted:
            pw = d.get("password") or ""
            permissions = r.user_access_permissions
            if permissions is None:
                raise ValueError("No se pudieron conservar los permisos del PDF protegido.")
            owner_pw = pw if pw and r.decrypt(pw) == 2 else uuid.uuid4().hex
            # MuPDF usa un entero firmado de 32 bits para los permisos.
            mask = int(permissions) & 0xFFFFFFFF
            if mask >= 0x80000000:
                mask -= 0x100000000
            kw.update(encryption=pymupdf.PDF_ENCRYPT_AES_256,
                      user_pw=pw, owner_pw=owner_pw, permissions=mask)
    return doc.tobytes(**kw)

def api_rotate(d):
    # Con pymupdf (motor nativo): en archivos pesados tarda una fracción
    # de lo que tardaba pypdf reescribiendo el documento en Python puro.
    doc = _open_tol(d)
    idx = parse_pages(d.get("pages", ""), doc.page_count) or list(range(doc.page_count))
    deg = int(d.get("degrees", 90))
    for i in idx:
        doc[i].set_rotation((doc[i].rotation + deg) % 360)
    return {"_raw_out": _save_keep(doc, d, garbage=4), "pages": doc.page_count}

def api_delete_pages(d):
    doc = _open_tol(d)
    drop = set(parse_pages(d.get("pages", ""), doc.page_count))
    if not drop: raise ValueError("Indica qué páginas borrar")
    if len(drop) >= doc.page_count: raise ValueError("No puedes borrar todas las páginas")
    doc.select([i for i in range(doc.page_count) if i not in drop])
    return {"_raw_out": _save_keep(doc, d, garbage=4), "pages": doc.page_count}

def api_watermark(d):
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    text = d.get("text") or "Aven PDF"
    for _pi, page in enumerate(doc):
        r = page.rect
        fs = max(28, r.width / max(6, len(text)) * 1.1)
        op = float(d.get("opacity", 0.25))
        pt = pymupdf.Point(r.width * 0.08, r.height * 0.55)
        page.insert_text(pt, text,
                         fontsize=fs, fontname="helv", color=(0.55, 0.6, 0.7),
                         fill_opacity=op, stroke_opacity=op,
                         morph=(pt, pymupdf.Matrix(35)))
        if d.get("_prog"): d["_prog"]((_pi + 1) * 100 // max(1, doc.page_count))
    return {"pdf": b64e(_save_keep(doc, d)), "pages": doc.page_count}

def api_add_text(d):
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    text = d.get("text") or ""
    size = float(d.get("size", 14))
    _col = d.get("color")
    if isinstance(_col, (list, tuple)) and len(_col) == 3:
        _col = tuple(max(0, min(255, int(v))) / 255.0 for v in _col)
    else:
        _col = (0.05, 0.1, 0.25)
    _fn = ("hebi" if d.get("bold") and d.get("italic") else
           "hebo" if d.get("bold") else "heit" if d.get("italic") else "helv")
    targets = list(range(doc.page_count)) if d.get("all") else [int(d.get("page", 0))]
    for pno in targets:
        page = doc[pno]
        r = page.rect
        x = r.width * float(d.get("x_pct", 10)) / 100.0
        y = r.height * float(d.get("y_pct", 12)) / 100.0
        align = d.get("align", "l")
        if align in ("c", "r") and text:
            tw = pymupdf.get_text_length(text, fontname="helv", fontsize=size)
            x = x - tw / 2.0 if align == "c" else x - tw
            if tw < r.width - 8:
                x = max(4, min(x, r.width - tw - 4))
            else:
                x = 4
        page.insert_text((x, y), text, fontsize=size,
                         fontname=_fn, color=_col)
    return {"pdf": b64e(_save_keep(doc, d)), "pages": doc.page_count}

def api_watermark_image(d):
    """Marca de agua con imagen (logo/sello), centrada, en todas las páginas."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    img = b64d(d["image"])
    pix = pymupdf.Pixmap(img)
    iw, ih = pix.width, pix.height
    op = float(d.get("opacity", 0.25))
    if op < 1.0:
        # la transparencia va horneada en la imagen (set_alpha), porque
        # insert_image no acepta opacidad en todas las versiones
        if not pix.alpha:
            pix = pymupdf.Pixmap(pix, 1)
        src = pix.samples
        plane = src[pix.n - 1::pix.n]
        pix.set_alpha(bytes(int(b * op) for b in plane))
        img = pix.tobytes("png")
    wpct = float(d.get("width_pct", 55))
    for _pi, page in enumerate(doc):
        r = page.rect
        w = r.width * wpct / 100.0
        h = w * ih / float(iw)
        if h > r.height * 0.8:
            h = r.height * 0.8
            w = h * iw / float(ih)
        rect = pymupdf.Rect((r.width - w) / 2.0, (r.height - h) / 2.0,
                            (r.width + w) / 2.0, (r.height + h) / 2.0)
        page.insert_image(rect, stream=img, keep_proportion=False,
                          overlay=True)
        if d.get("_prog"): d["_prog"]((_pi + 1) * 100 // max(1, doc.page_count))
    return {"pdf": b64e(_save_keep(doc, d)), "pages": doc.page_count}

def api_stamp(d):
    """Sello de firma tipo np_signature_stamp: nombre + fecha, marco fino."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    page = doc[int(d.get("page", 0))]
    r = page.rect
    name = d.get("name") or "Firmado"
    fecha = datetime.date.today().isoformat()
    w, h = 260, 64
    x = r.width * float(d.get("x_pct", 55)) / 100.0
    y = r.height * float(d.get("y_pct", 82)) / 100.0
    rect = pymupdf.Rect(x, y, min(x + w, r.width - 10), y + h)
    page.draw_rect(rect, color=(0.1, 0.25, 0.6), width=1.2)
    page.insert_text((rect.x0 + 10, rect.y0 + 26), name, fontsize=15,
                     fontname="tiit", color=(0.1, 0.2, 0.45))
    page.insert_text((rect.x0 + 10, rect.y0 + 48), f"Firmado digitalmente · {fecha}",
                     fontsize=9, fontname="helv", color=(0.3, 0.3, 0.3))
    return {"pdf": b64e(_save_keep(doc, d)), "pages": doc.page_count}

def api_encrypt(d):
    if not (d.get("password") or ""):
        raise ValueError("Escribe la contraseña nueva para proteger el PDF")
    r = PdfReader(io.BytesIO(P(d)))
    if r.is_encrypted:
        ok = 0
        for cand in (d.get("cur_password"), d.get("password")):
            if cand:
                try: ok = r.decrypt(cand)
                except Exception: ok = 0
                if ok: break
        if not ok:
            raise ValueError("El PDF ya tiene otra contraseña: quítasela primero con «Quitar contraseña» y luego pon la nueva.")
    w = PdfWriter()
    w.append(r)
    md = _meta_de(r)
    if md:
        try: w.add_metadata(md)
        except Exception: pass
    w.encrypt(d["password"], algorithm="AES-256")
    buf = io.BytesIO(); w.write(buf)
    return {"pdf": b64e(buf.getvalue()), "pages": len(w.pages)}

def api_decrypt(d):
    doc = _open_tol(d)
    return {"pdf": b64e(doc.tobytes(garbage=3, deflate=True)), "pages": doc.page_count}

def api_compress(d):
    data = P(d)
    doc = pymupdf.open(stream=data, filetype="pdf")
    if doc.needs_pass and doc.authenticate(d.get("password") or "") <= 0:
        raise ValueError("El PDF tiene contraseña: ábrelo primero con su contraseña.")
    dpi, calidad = {"pantalla": (150, 58), "media": (200, 74),
                    "alta": (300, 88)}.get(d.get("level"), (200, 74))
    # Ancho en pixeles que necesita cada imagen según el tamaño al que se
    # muestra en su página (una foto gigante mostrada chica sobra en pixeles).
    need = {}
    pages_of = {}
    for _pno, page in enumerate(doc):
        for img in page.get_images(full=True):
            xref = img[0]
            for r in page.get_image_rects(xref):
                px = r.width / 72.0 * dpi
                if px > need.get(xref, 0): need[xref] = px
                pages_of.setdefault(xref, set()).add(_pno)
    from PIL import Image
    hechas = 0
    _tot = max(1, len(need)); _van = 0
    for xref, needpx in need.items():
        try:
            try:
                if doc.extract_image(xref).get("bpc") == 1:
                    continue  # 1 bit (B/N puro): ya es óptima; pasarla a
                    # JPEG de 8 bits la ENGORDA (verificado: 6 KB -> 80 KB)
            except Exception:
                pass
            pix = pymupdf.Pixmap(doc, xref)
            if pix.width <= needpx * 1.05: continue      # ya es chica: no tocar
            if pix.alpha: pix = pymupdf.Pixmap(pix, 0)
            if pix.n >= 4: pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            if pix.n not in (1, 3): continue
            im = Image.frombytes("RGB" if pix.n == 3 else "L",
                                 (pix.width, pix.height), pix.samples)
            nw = max(1, round(needpx)); nh = max(1, round(pix.height * needpx / pix.width))
            im = im.resize((nw, nh), Image.LANCZOS)
            buf = io.BytesIO(); im.save(buf, "JPEG", quality=calidad)
            nuevo = buf.getvalue()
            for _pno in pages_of.get(xref, ()):
                doc[_pno].replace_image(xref, stream=nuevo)
            hechas += 1
            del pix, im, nuevo
            if hechas % 20 == 0:
                import gc; gc.collect()
        except Exception:
            continue
        _van += 1
        if d.get("_prog"): d["_prog"](_van * 100 // _tot)
    out = _save_keep(doc, d, garbage=4)
    if len(out) >= len(data):
        # Regla dura (1.31): jamás entregar un archivo igual o más pesado
        # que el original diciendo que se «comprimió».
        return {"pdf": b64e(data), "pages": doc.page_count,
                "images_done": hechas, "reduced": False,
                "before_kb": round(len(data) / 1024, 1),
                "after_kb": round(len(data) / 1024, 1)}
    return {"pdf": b64e(out), "pages": doc.page_count, "images_done": hechas,
            "reduced": True,
            "before_kb": round(len(data) / 1024, 1), "after_kb": round(len(out) / 1024, 1)}

def api_to_images(d):
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    zoom = float(d.get("zoom", 2.0))
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        for i, page in enumerate(doc, 1):
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
            z.writestr(f"pagina_{i:03d}.png", pix.tobytes("png"))
            if d.get("_prog"): d["_prog"](i * 100 // doc.page_count)
    return {"zip": b64e(zbuf.getvalue()), "pages": doc.page_count}

def api_to_text(d):
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    parts = []
    for i, page in enumerate(doc, 1):
        parts.append(f"===== Página {i} =====\n" + page.get_text())
        if d.get("_prog"): d["_prog"](i * 100 // max(1, doc.page_count))
    return {"text": "\n\n".join(parts), "pages": doc.page_count}

def api_images_to_pdf(d):
    doc = pymupdf.open()
    for _k, item in enumerate(d["images"], 1):
        img = b64d(item)
        pix = pymupdf.Pixmap(img)
        page = doc.new_page(width=pix.width, height=pix.height)
        page.insert_image(pymupdf.Rect(0, 0, pix.width, pix.height), stream=img)
        if d.get("_prog"): d["_prog"](_k * 100 // max(1, len(d["images"])))
    return {"pdf": b64e(doc.tobytes(garbage=3, deflate=True)), "pages": doc.page_count}

def api_text_to_pdf(d):
    text = d.get("text") or ""
    title = d.get("title") or "Documento Aven PDF"
    doc = pymupdf.open()
    W, H, M, LH, FS = 595, 842, 56, 15.5, 11.5
    lines = []
    for raw in text.split("\n"):
        s = raw
        while len(s) > 92:
            cut = s.rfind(" ", 0, 92)
            if cut < 20: cut = 92
            lines.append(s[:cut]); s = s[cut:].lstrip()
        lines.append(s)
    per = int((H - 2 * M) / LH)
    for start in range(0, max(len(lines), 1), per):
        page = doc.new_page(width=W, height=H)
        if start == 0:
            page.insert_text((M, M), title, fontsize=16, fontname="hebo", color=(0.05, 0.15, 0.4))
        y = M + (34 if start == 0 else 0)
        for ln in lines[start:start + per]:
            page.insert_text((M, y), ln, fontsize=FS, fontname="helv", color=(0.1, 0.1, 0.1))
            y += LH
    return {"pdf": b64e(doc.tobytes(garbage=3, deflate=True)), "pages": doc.page_count}

def api_form_fields(d):
    r = PdfReader(io.BytesIO(P(d)))
    f = r.get_fields() or {}
    return {"fields": [{"name": k, "type": str(v.get("/FT", "")), "value": str(v.get("/V", "") or "")}
                        for k, v in f.items()]}

def api_fill_form(d):
    r = PdfReader(io.BytesIO(P(d)))
    w = PdfWriter()
    w.append(r)
    vals = d.get("values") or {}
    for pno in range(len(w.pages)):
        try: w.update_page_form_field_values(w.pages[pno], vals, auto_regenerate=False)
        except Exception: pass
    buf = io.BytesIO(); w.write(buf)
    return {"pdf": b64e(buf.getvalue()), "pages": len(w.pages)}

# ======================= v2: conversión, OCR, firma, edición =======================

def api_to_word(d):
    """PDF -> Word (.docx) intentando conservar el formato (motor pdf2docx)."""
    import tempfile, os
    from pdf2docx import Converter
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "in.pdf"); dst = os.path.join(td, "out.docx")
        open(src, "wb").write(P(d))
        cv = Converter(src)
        try: cv.convert(dst, start=0, end=None, multi_processing=False)
        finally: cv.close()
        data = open(dst, "rb").read()
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    return {"file": b64e(data), "name": "convertido.docx", "pages": doc.page_count}

def api_to_excel(d):
    """PDF -> Excel (.xlsx): una hoja por página con las tablas detectadas."""
    import pdfplumber
    from openpyxl import Workbook
    wb = Workbook(); wb.remove(wb.active)
    total_tables = 0
    with pdfplumber.open(io.BytesIO(P(d))) as pdf:
        for i, page in enumerate(pdf.pages, 1):
            ws = wb.create_sheet(f"Pag{i}")
            tables = page.extract_tables() or []
            row = 1
            if not tables:
                txt = page.extract_text() or ""
                for ln in txt.split("\n"):
                    ws.cell(row=row, column=1, value=ln); row += 1
            for t in tables:
                total_tables += 1
                for r in t:
                    for c, val in enumerate(r, 1):
                        ws.cell(row=row, column=c, value=(val or "").replace("\n", " "))
                    row += 1
                row += 1
            if d.get("_prog"): d["_prog"](i * 100 // max(1, len(pdf.pages)))
    if not wb.sheetnames: wb.create_sheet("Vacio")
    buf = io.BytesIO(); wb.save(buf)
    return {"file": b64e(buf.getvalue()), "name": "convertido.xlsx", "tables": total_tables}

_OCR_ENGINE = None
def _ocr():
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        try:
            import os, sys
            base = os.path.dirname(sys.executable)
            for cand in (base, os.path.join(base, "Lib", "site-packages", "onnxruntime", "capi")):
                try: os.add_dll_directory(cand)
                except Exception: pass
            from rapidocr_onnxruntime import RapidOCR
            _OCR_ENGINE = RapidOCR()
        except Exception:
            raise RuntimeError("El OCR no pudo arrancar en esta computadora: falta un componente de Windows (librerías de Visual C++). Todo lo demás de Aven PDF funciona normal; este aviso es solo para el OCR.")
    return _OCR_ENGINE

def _ocr_page(pix):
    import numpy as np
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    if pix.n == 4: img = img[:, :, :3]
    res, _ = _ocr()(img)
    return res or []

def api_ocr_text(d):
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    idx = parse_pages(d.get("pages", ""), doc.page_count) or list(range(doc.page_count))
    parts = []
    _van = 0
    for i in idx:
        pix = doc[i].get_pixmap(matrix=pymupdf.Matrix(3, 3))
        lines = [t for (_b, t, _c) in _ocr_page(pix)]
        parts.append(f"===== Página {i+1} (OCR) =====\n" + "\n".join(lines))
        _van += 1
        if d.get("_prog"): d["_prog"](_van * 100 // max(1, len(idx)))
    return {"text": "\n\n".join(parts), "pages": len(idx)}

def api_ocr_pdf(d):
    """Crea un PDF buscable: imagen de la página + capa de texto invisible OCR."""
    doc = _open_tol(d)
    out = pymupdf.open()
    zoom = 3
    for _pi, page in enumerate(doc):
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
        res = _ocr_page(pix)
        np_ = out.new_page(width=page.rect.width, height=page.rect.height)
        np_.insert_image(np_.rect, stream=pix.tobytes("png"))
        for box, text, _conf in res:
            xs = [p[0] for p in box]; ys = [p[1] for p in box]
            x0, y0 = min(xs) / zoom, min(ys) / zoom
            h = (max(ys) - min(ys)) / zoom
            np_.insert_text((x0, y0 + h * 0.85), text, fontsize=max(5, h * 0.8),
                           fontname="helv", render_mode=3)
        if d.get("_prog"): d["_prog"]((_pi + 1) * 100 // doc.page_count)
    return {"pdf": b64e(_save_keep(out, d, new_document=True)), "pages": out.page_count}

def api_replace_text(d):
    old = d.get("old") or ""; new = d.get("new")
    if not old or new is None: raise ValueError("Escribe el texto a buscar y el reemplazo")
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    idx = parse_pages(d.get("pages", ""), doc.page_count) or list(range(doc.page_count))
    count = 0; marks = []
    _van = 0
    for i in idx:
        page = doc[i]
        for r in page.search_for(old):
            page.add_redact_annot(r); marks.append((i, r)); count += 1
        _van += 1
        if d.get("_prog"): d["_prog"](_van * 90 // max(1, len(idx)))
    for i in idx: doc[i].apply_redactions()
    for i, r in marks:
        fs = max(6, (r.y1 - r.y0) * 0.82)
        doc[i].insert_text((r.x0, r.y0 + fs), new, fontsize=fs, fontname="helv", color=(0, 0, 0))
    return {"pdf": b64e(_save_keep(doc, d)), "pages": doc.page_count, "replaced": count}


def _fontname(span_font):
    """Mapea la fuente original a la familia base-14 mas parecida."""
    low = (span_font or "").lower()
    bold = any(k in low for k in ("bold", "black", "heavy", "semibold"))
    ital = ("italic" in low) or ("oblique" in low)
    if "courier" in low or "mono" in low:
        base, suf = "co", {"": "ur", "b": "bo", "i": "it", "bi": "bi"}
    elif "times" in low or "roman" in low or "georgia" in low or "serif" in low:
        base, suf = "ti", {"": "ro", "b": "bo", "i": "it", "bi": "bi"}
    else:
        base, suf = "he", {"": "lv", "b": "bo", "i": "it", "bi": "bi"}
    key = ("b" if bold else "") + ("i" if ital else "")
    return base + suf.get(key, suf[""])

def api_text_at(d):
    """Devuelve la linea de texto bajo el punto (fx, fy relativos 0..1)."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if d.get("password") and doc.authenticate(d["password"]) <= 0:
        raise ValueError("La contraseña no abre este PDF: revísala en el campo de Acceso (pestaña Archivo)")
    page = doc[int(d.get("page", 0))]
    W, H = page.rect.width, page.rect.height
    pt = pymupdf.Point(float(d["fx"]) * W, float(d["fy"]) * H)
    _tol = float(d.get("tol") or 4)
    best = None; best_area = None; near = None; near_dist = 1e18
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0: continue
        for line in block["lines"]:
            spans = line["spans"]
            if not spans: continue
            text = "".join(s["text"] for s in spans)
            if not text.strip(): continue
            r = pymupdf.Rect(line["bbox"])
            if r.contains(pt):
                if best is None or r.width * r.height < best_area:
                    best = (line, r, text); best_area = r.width * r.height
            elif pymupdf.Rect(r.x0 - 2 - _tol / 2, r.y0 - _tol, r.x1 + 2 + _tol / 2, r.y1 + _tol).contains(pt):
                dist = ((r.x0 + r.x1) / 2 - pt.x) ** 2 + ((r.y0 + r.y1) / 2 - pt.y) ** 2
                if dist < near_dist: near = (line, r, text); near_dist = dist
    pick = best or near
    if not pick: return {"found": False, "page_w": W, "page_h": H}
    line, r, text = pick
    caret = None
    try:
        for rb in page.get_text("rawdict")["blocks"]:
            if rb.get("type") != 0: continue
            for rl in rb["lines"]:
                rr = pymupdf.Rect(rl["bbox"])
                if abs(rr.x0 - r.x0) < 1.5 and abs(rr.y0 - r.y0) < 1.5 and abs(rr.x1 - r.x1) < 1.5:
                    chars = []
                    for sp in rl["spans"]: chars.extend(sp["chars"])
                    if chars:
                        if abs((rl.get("dir") or (1, 0))[0]) > 0.5:
                            caret = sum(1 for c in chars if (c["bbox"][0] + c["bbox"][2]) / 2 < pt.x)
                        else:
                            caret = sum(1 for c in chars if (c["bbox"][1] + c["bbox"][3]) / 2 < pt.y)
                    break
            if caret is not None: break
    except Exception:
        caret = None
    if caret is not None: caret = max(0, min(caret, len(text)))
    spans = line["spans"]
    dom = max(spans, key=lambda s: len(s["text"]))
    o = spans[0]["origin"]; col = dom["color"]
    dv = line.get("dir") or (1, 0)
    _fl = dom.get("flags", 0); _fn = (dom["font"] or "").lower()
    return {"found": True, "text": text, "bbox": [r.x0, r.y0, r.x1, r.y1],
            "origin": [o[0], o[1]], "size": dom["size"], "font": dom["font"],
            "color": [(col >> 16 & 255) / 255, (col >> 8 & 255) / 255, (col & 255) / 255],
            "dir": [dv[0], dv[1]],
            "caret": caret,
            "bold": bool(_fl & 16) or any(k in _fn for k in ("bold", "black", "heavy")),
            "italic": bool(_fl & 2) or ("italic" in _fn) or ("oblique" in _fn),
            "page_w": W, "page_h": H}

def _fontpick(orig, family, bold, italic):
    """Fuente base-14 segun la familia pedida (o la de la fuente original) y B/I."""
    low = (orig or "").lower()
    if family in ("helv", "tiro", "cour"):
        base = {"helv": "he", "tiro": "ti", "cour": "co"}[family]
    elif "courier" in low or "mono" in low:
        base = "co"
    elif "times" in low or "roman" in low or "georgia" in low or "serif" in low:
        base = "ti"
    else:
        base = "he"
    suf = {"he": {"": "lv", "b": "bo", "i": "it", "bi": "bi"},
           "ti": {"": "ro", "b": "bo", "i": "it", "bi": "bi"},
           "co": {"": "ur", "b": "bo", "i": "it", "bi": "bi"}}[base]
    return base + suf[("b" if bold else "") + ("i" if italic else "")]


def api_edit_line(d):
    """Reemplaza UNA linea conservando sitio y orientacion (tambien las verticales),
    con el formato pedido: negrita, cursiva, subrayado, tachado, letra, tamano,
    color y fondo. Solo se borra esa linea (sin tocar bordes ni imagenes)."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if d.get("password") and doc.authenticate(d["password"]) <= 0:
        raise ValueError("La contraseña no abre este PDF: revísala en el campo de Acceso (pestaña Archivo)")
    page = doc[int(d.get("page", 0))]
    b = [float(v) for v in d["bbox"]]
    page.add_redact_annot(pymupdf.Rect(b[0] - 1, b[1] - 0.5, b[2] + 1, b[3] + 0.5))
    try:
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                              graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
    except Exception:
        page.apply_redactions()
    new = d.get("text") or ""
    if new.strip():
        col = d.get("color") or [0, 0, 0]
        col = (float(col[0]), float(col[1]), float(col[2]))
        size = float(d.get("size") or 11)
        fname0 = d.get("font") or ""
        low = fname0.lower()
        bold = d.get("bold")
        if bold is None: bold = any(k in low for k in ("bold", "black", "heavy", "semibold"))
        italic = d.get("italic")
        if italic is None: italic = ("italic" in low) or ("oblique" in low)
        fn = _fontpick(fname0, d.get("family"), bool(bold), bool(italic))
        dv = d.get("dir") or [1, 0]
        dx, dy = float(dv[0]), float(dv[1])
        n = (dx * dx + dy * dy) ** 0.5 or 1.0
        dx, dy = dx / n, dy / n
        if abs(dx) >= abs(dy):
            rot, dvx, dvy = (0, 1.0, 0.0) if dx >= 0 else (180, -1.0, 0.0)
        else:
            rot, dvx, dvy = (90, 0.0, -1.0) if dy < 0 else (270, 0.0, 1.0)
        ox, oy = float(d["origin"][0]), float(d["origin"][1])
        tl = pymupdf.get_text_length(new, fontname=fn, fontsize=size)
        px, py = -dvy, dvx
        bg = d.get("bg")
        if bg:
            bgc = (float(bg[0]), float(bg[1]), float(bg[2]))
            c1 = (ox - px * size * 0.88 - dvx * 2, oy - py * size * 0.88 - dvy * 2)
            c2 = (ox + dvx * tl - px * size * 0.88 + dvx * 2, oy + dvy * tl - py * size * 0.88 + dvy * 2)
            c3 = (ox + dvx * tl + px * size * 0.30 + dvx * 2, oy + dvy * tl + py * size * 0.30 + dvy * 2)
            c4 = (ox + px * size * 0.30 - dvx * 2, oy + py * size * 0.30 - dvy * 2)
            sh = page.new_shape()
            sh.draw_polyline([pymupdf.Point(*c1), pymupdf.Point(*c2),
                              pymupdf.Point(*c3), pymupdf.Point(*c4)])
            sh.finish(color=None, fill=bgc, closePath=True)
            sh.commit()
        page.insert_text((ox, oy), new, fontsize=size, fontname=fn, color=col, rotate=rot)
        if d.get("underline") or d.get("strike"):
            sh = page.new_shape()
            wln = max(0.5, size * 0.06)
            if d.get("underline"):
                o = size * 0.16
                sh.draw_line(pymupdf.Point(ox + px * o, oy + py * o),
                             pymupdf.Point(ox + dvx * tl + px * o, oy + dvy * tl + py * o))
                sh.finish(color=col, width=wln, closePath=False)
            if d.get("strike"):
                o = -size * 0.30
                sh.draw_line(pymupdf.Point(ox + px * o, oy + py * o),
                             pymupdf.Point(ox + dvx * tl + px * o, oy + dvy * tl + py * o))
                sh.finish(color=col, width=wln, closePath=False)
            sh.commit()
    return {"_raw_out": _save_keep(doc, d), "pages": doc.page_count}


def api_place_image(d):
    """Inserta una imagen sobre una pagina: centro, ancho, giro y ajustes de
    brillo/contraste que el usuario dejo en la vista previa."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if d.get("password") and doc.authenticate(d["password"]) <= 0:
        raise ValueError("La contraseña no abre este PDF: revísala en el campo de Acceso (pestaña Archivo)")
    page = doc[int(d.get("page", 0))]
    from PIL import Image, ImageEnhance
    import math
    im = Image.open(io.BytesIO(b64d(d["img"])))
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA")
    br = float(d.get("bright") or 1.0); ct = float(d.get("contrast") or 1.0)
    if br != 1.0: im = ImageEnhance.Brightness(im).enhance(br)
    if ct != 1.0: im = ImageEnhance.Contrast(im).enhance(ct)
    ang = float(d.get("angle") or 0) % 360
    w_pt = float(d["w_pt"])
    h_pt = w_pt * im.height / max(1, im.width)
    if ang:
        im = im.rotate(-ang, expand=True, resample=Image.BICUBIC)
    rad = math.radians(ang)
    ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
    bw = w_pt * ca + h_pt * sa
    bh = w_pt * sa + h_pt * ca
    cx, cy = float(d["cx"]), float(d["cy"])
    rect = pymupdf.Rect(cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2)
    buf = io.BytesIO(); im.save(buf, format="PNG")
    page.insert_image(rect, stream=buf.getvalue())
    return {"_raw_out": _save_keep(doc, d, garbage=4), "pages": doc.page_count}


def api_draw_strokes(d):
    """Aplica los trazos de lapiz/resaltador dibujados sobre una pagina."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if d.get("password") and doc.authenticate(d["password"]) <= 0:
        raise ValueError("La contraseña no abre este PDF: revísala en el campo de Acceso (pestaña Archivo)")
    page = doc[int(d.get("page", 0))]
    sh = page.new_shape()
    for st in d.get("strokes") or []:
        pts = [pymupdf.Point(float(x), float(y)) for x, y in st.get("pts") or []]
        if not pts: continue
        hx = (st.get("color") or "#d32f2f").lstrip("#")
        col = tuple(int(hx[i:i + 2], 16) / 255 for i in (0, 2, 4))
        w = float(st.get("width") or 2)
        op = st.get("opacity")
        op = 1.0 if op is None else float(op)
        if len(pts) == 1:
            sh.draw_circle(pts[0], max(0.6, w / 2))
            sh.finish(color=col, fill=col, width=0.5,
                      stroke_opacity=op, fill_opacity=op, closePath=True)
        else:
            sh.draw_polyline(pts)
            sh.finish(color=col, width=w, stroke_opacity=op,
                      lineCap=1, lineJoin=1, closePath=False)
    sh.commit()
    return {"_raw_out": _save_keep(doc, d, garbage=4), "pages": doc.page_count}

def api_make_cert(d):
    """Genera un certificado personal autofirmado (.pfx) para firmar PDFs."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    name = d.get("name") or "Usuario Aven PDF"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Aven PDF")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1825))
            .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), True)
            .sign(key, hashes.SHA256()))
    pfx = pkcs12.serialize_key_and_certificates(
        b"AvenPDF", key, cert, None,
        serialization.BestAvailableEncryption(d["password"].encode()))
    return {"file": b64e(pfx), "name": "mi_certificado_avenpdf.pfx"}

def api_sign(d):
    """Firma digital real (PAdES básica) con un certificado .pfx del usuario."""
    from cryptography.hazmat.primitives.serialization import pkcs12
    from endesive.pdf import cms
    try:
        key, cert, others = pkcs12.load_key_and_certificates(b64d(d["pfx"]), d["password"].encode())
    except Exception: raise ValueError("No se pudo abrir el certificado: contraseña incorrecta o archivo .pfx no válido")
    datau = P(d)
    dct = {"sigflags": 3, "contact": "", "location": "", "reason": d.get("reason") or "Firmado con Aven PDF",
           "signingdate": datetime.datetime.now(datetime.timezone.utc).strftime("D:%Y%m%d%H%M%S+00'00'")}
    signed = cms.sign(datau, dct, key, cert, others or [], "sha256")
    out = datau + signed
    r = PdfReader(io.BytesIO(out))
    return {"pdf": b64e(out), "pages": len(r.pages), "fields": list((r.get_fields() or {}).keys())}

def api_insert_pdf(d):
    """Inserta todas las páginas de otro PDF justo después de la página 'at' (0-based)."""
    main = _reader(d)
    other = _reader(d, b64d(d["other"]))
    at = int(d.get("at", 0))
    if not -1 <= at < len(main.pages):
        raise ValueError("Indica una página válida para insertar el PDF.")
    w = PdfWriter()
    w.append(main)
    w.merge(at + 1, other)
    # Las páginas insertadas quedan bajo la protección del documento
    # destino; si el destino no tenía y el origen sí (y su contraseña
    # es la conocida), el resultado sale protegido con ella (1.36).
    _prot = main if main.is_encrypted else (other if other.is_encrypted else main)
    return {"pdf": b64e(_writer_out(w, main, d, prot_r=_prot)), "pages": len(w.pages), "inserted": len(other.pages)}

def api_reorder(d):
    """Reordena las páginas según la lista de índices recibida (arrastrar miniaturas)."""
    r = _reader(d)
    order = [int(x) for x in d["order"]]
    if sorted(order) != list(range(len(r.pages))):
        raise ValueError("Orden inválido")
    w = PdfWriter()
    w.append(r, pages=order)
    return {"_raw_out": _writer_out(w, r, d), "pages": len(w.pages)}


def api_extract_images(d):
    """Extrae las imagenes INCRUSTADAS del PDF (no renderiza paginas)."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if doc.needs_pass and doc.authenticate(d.get("password", "")) <= 0:
        raise ValueError("El PDF tiene contraseña: escríbela en el campo de Acceso (pestaña Archivo) y vuelve a intentarlo.")
    idx = parse_pages(d.get("pages", ""), doc.page_count) or list(range(doc.page_count))
    buf = io.BytesIO(); z = zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED)
    seen = set(); n = 0; _van = 0
    for i in idx:
        for img in doc[i].get_images(full=True):
            xref = img[0]
            if xref in seen: continue
            seen.add(xref)
            try:
                pix = pymupdf.Pixmap(doc, xref)
                if pix.n > 3: pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                if pix.alpha: pix = pymupdf.Pixmap(pix, 0)
                data = pix.tobytes("png")
            except Exception:
                continue
            n += 1
            z.writestr(f"pagina{i+1}_imagen{n}.png", data)
        _van += 1
        if d.get("_prog"): d["_prog"](_van * 100 // max(1, len(idx)))
    z.close()
    return {"zip": b64e(buf.getvalue()), "count": n, "pages": len(idx)}


_PPTX_THEME = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Aven">
<a:themeElements><a:clrScheme name="Aven">
<a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1>
<a:lt1><a:sysClr val="window" lastClr="FFFFFF"/></a:lt1>
<a:dk2><a:srgbClr val="44546A"/></a:dk2><a:lt2><a:srgbClr val="E7E6E6"/></a:lt2>
<a:accent1><a:srgbClr val="4472C4"/></a:accent1><a:accent2><a:srgbClr val="ED7D31"/></a:accent2>
<a:accent3><a:srgbClr val="A5A5A5"/></a:accent3><a:accent4><a:srgbClr val="FFC000"/></a:accent4>
<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5><a:accent6><a:srgbClr val="70AD47"/></a:accent6>
<a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink><a:srgbClr val="954F72"/></a:folHlink>
</a:clrScheme>
<a:fontScheme name="Aven"><a:majorFont><a:latin typeface="Calibri Light"/></a:majorFont>
<a:minorFont><a:latin typeface="Calibri"/></a:minorFont></a:fontScheme>
<a:fmtScheme name="Aven"><a:fillStyleLst>
<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
<a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>
<a:lnStyleLst><a:ln w="6350"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>
<a:ln w="12700"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>
<a:ln w="19050"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>
<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle>
<a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>
<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
<a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst>
</a:fmtScheme></a:themeElements></a:theme>"""

_PPTX_MASTER = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
<p:cSld><p:bg><p:bgPr><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>
<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>
</p:spTree></p:cSld>
<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>
<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>
<p:txStyles><p:titleStyle/><p:bodyStyle/><p:otherStyle/></p:txStyles></p:sldMaster>"""

_PPTX_LAYOUT = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" type="blank" preserve="1">
<p:cSld name="En blanco"><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>
</p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>"""


def api_to_pptx(d):
    """PDF -> PowerPoint (.pptx): una diapositiva por página, con la
    página como imagen a buena resolución (se ve idéntica al PDF).
    El .pptx se arma con la biblioteca estándar (zip + XML), sin
    dependencias nuevas en el paquete de Windows."""
    import zipfile
    doc = _open_tol(d)
    if doc.page_count == 0:
        raise ValueError("El documento no tiene páginas")
    r0 = doc[0].rect
    cx, cy = int(r0.width * 12700), int(r0.height * 12700)
    slides_xml, media = [], []
    for i, page in enumerate(doc):
        pix = page.get_pixmap(matrix=pymupdf.Matrix(2.0, 2.0))
        media.append(pix.tobytes("jpeg", jpg_quality=82))
        slides_xml.append(
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>
<p:pic><p:nvPicPr><p:cNvPr id="2" name="Pagina %d"/><p:cNvPicPr><a:picLocks noChangeAspect="1"/></p:cNvPicPr><p:nvPr/></p:nvPicPr>
<p:blipFill><a:blip r:embed="rId2"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>
<p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="%d" cy="%d"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>
</p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>""" % (i + 1, cx, cy))
        if d.get("_prog"): d["_prog"]((i + 1) * 100 // max(1, doc.page_count))
    n = len(slides_xml)
    ct = ["""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Default Extension="jpeg" ContentType="image/jpeg"/>
<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>
<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>
<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>
<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>
<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>"""]
    for i in range(n):
        ct.append('<Override PartName="/ppt/slides/slide%d.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>' % (i + 1))
    ct.append("</Types>")
    pres_rels = ["""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>"""]
    for i in range(n):
        pres_rels.append('<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide%d.xml"/>' % (i + 2, i + 1))
    pres_rels.append("</Relationships>")
    sld_ids = "".join('<p:sldId id="%d" r:id="rId%d"/>' % (256 + i, i + 2) for i in range(n))
    pres = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>
<p:sldIdLst>%s</p:sldIdLst><p:sldSz cx="%d" cy="%d"/><p:notesSz cx="6858000" cy="9144000"/>
</p:presentation>""" % (sld_ids, cx, cy)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "".join(ct))
        z.writestr("_rels/.rels", """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>""")
        z.writestr("docProps/core.xml", """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Convertido con Aven PDF</dc:title><dc:creator>Aven PDF</dc:creator></cp:coreProperties>""")
        z.writestr("docProps/app.xml", """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"><Application>Aven PDF</Application><Slides>%d</Slides></Properties>""" % n)
        z.writestr("ppt/presentation.xml", pres)
        z.writestr("ppt/_rels/presentation.xml.rels", "".join(pres_rels))
        z.writestr("ppt/slideMasters/slideMaster1.xml", _PPTX_MASTER)
        z.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>
</Relationships>""")
        z.writestr("ppt/slideLayouts/slideLayout1.xml", _PPTX_LAYOUT)
        z.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels", """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>
</Relationships>""")
        z.writestr("ppt/theme/theme1.xml", _PPTX_THEME)
        for i in range(n):
            z.writestr("ppt/slides/slide%d.xml" % (i + 1), slides_xml[i])
            z.writestr("ppt/slides/_rels/slide%d.xml.rels" % (i + 1), """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/image%d.jpeg"/>
</Relationships>""" % (i + 1))
            z.writestr("ppt/media/image%d.jpeg" % (i + 1), media[i])
    return {"file": b64e(zbuf.getvalue()), "name": "convertido.pptx", "slides": n}


def api_office_to_pdf(d):
    """Archivo de Office (Word/Excel/PowerPoint) -> PDF, usando el
    LibreOffice u Office instalado en la PC. Sin ninguno, el error lo
    dice claro: Aven PDF no trae un motor de Office propio."""
    import os as _os, shutil, subprocess, tempfile
    name = (d.get("name") or "archivo.docx").replace("/", "_").replace("\\", "_")
    ext = _os.path.splitext(name)[1].lower()
    if ext not in (".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt",
                   ".odt", ".ods", ".odp", ".rtf"):
        raise ValueError("Ese archivo no es de Word, Excel ni PowerPoint: " + (ext or "sin extensión"))
    data = b64d(d.get("file") or "")
    if not data:
        raise ValueError("No llegó el archivo a convertir")
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        for cand in (r"C:\Program Files\LibreOffice\program\soffice.exe",
                     r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"):
            if _os.path.exists(cand):
                exe = cand
                break
    if not exe:
        raise ValueError("Esta PC no tiene LibreOffice ni Microsoft Office disponible para convertir el archivo. Instala LibreOffice (es gratis) y vuelve a intentarlo.")
    with tempfile.TemporaryDirectory(prefix="aven_office_") as td:
        src = _os.path.join(td, "entrada" + ext)
        with open(src, "wb") as f:
            f.write(data)
        perfil = "file:///" + _os.path.join(td, "perfil").replace("\\", "/")
        try:
            r = subprocess.run([exe, "-env:UserInstallation=" + perfil,
                                "--headless", "--norestore", "--convert-to", "pdf",
                                "--outdir", td, src],
                               capture_output=True, timeout=240)
        except subprocess.TimeoutExpired:
            raise ValueError("La conversión tardó demasiado y se detuvo. Prueba con un archivo más liviano.")
        dst = _os.path.join(td, "entrada.pdf")
        if not _os.path.exists(dst):
            raise ValueError("El convertidor no pudo con este archivo. Ábrelo en su programa de Office y guárdalo como PDF desde ahí.")
        with open(dst, "rb") as f:
            pdf = f.read()
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    return {"_raw_out": pdf, "pages": doc.page_count}


_SCAN_DEFAULTS = {"color": "color", "border": True, "rotate": 0.0,
                  "variance": 0.6, "brightness": 100, "contrast": 100,
                  "blur": 30, "noise": 41, "yellow": 50, "ppi": 170}


def _scan_params(d):
    prm = dict(_SCAN_DEFAULTS)
    sc = d.get("scan") or {}
    for k in prm:
        if k in sc and sc[k] is not None:
            prm[k] = sc[k]
    if d.get("mode") in ("color", "bw"):
        prm["color"] = d["mode"]
    prm["border"] = bool(prm["border"])
    for k in ("brightness", "contrast", "blur", "noise", "yellow"):
        prm[k] = max(0, min(100, float(prm[k])))
    prm["ppi"] = max(72, min(300, float(prm["ppi"])))
    prm["rotate"] = max(-3.0, min(3.0, float(prm["rotate"])))
    prm["variance"] = max(0.0, min(2.0, float(prm["variance"])))
    return prm


def _scan_page(doc, pno, prm, rnd):
    """Una página con el aspecto de escáner real, según los parámetros.
    Los valores por defecto reproducen la receta original aprobada por
    Luis (luz desigual, viñeta, tinte cálido, motas, polvo, grano,
    cama con sombra y borde)."""
    import random
    import numpy as np
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter
    page = doc[pno]
    zoom = prm["ppi"] / 72.0
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    w, h = img.size
    rng = np.random.default_rng(rnd.randrange(1 << 30))
    a = np.asarray(img).astype(np.float32)
    gx = np.linspace(rnd.uniform(0.96, 0.99), 1.0, w, dtype=np.float32)[None, :, None]
    gy = np.linspace(1.0, rnd.uniform(0.97, 0.995), h, dtype=np.float32)[:, None, None]
    yy, xx = np.mgrid[0:h, 0:w]
    vig = 1 - 0.028 * (((xx - w / 2) / (w / 2)) ** 2 + ((yy - h / 2) / (h / 2)) ** 2)
    a = a * gx * gy * vig[..., None].astype(np.float32)
    k = prm["yellow"] / 50.0
    tint = np.array([1 + 0.0125 * k, 1.0, 1 - 0.019 * k], dtype=np.float32)
    a = np.clip(a * tint, 0, 255)
    mot = rng.normal(0, 1, (h // 46 + 2, w // 46 + 2)).astype(np.float32)
    mot = (mot - mot.min()) / (np.ptp(mot) + 1e-6)
    mot = np.asarray(Image.fromarray((mot * 255).astype(np.uint8)).resize((w, h), Image.BICUBIC), dtype=np.float32) / 255.0
    a = np.clip(a * (0.965 + 0.07 * mot[..., None]), 0, 255)
    sigma = prm["noise"] * 7.6 / 100.0
    if sigma > 0:
        a = np.clip(a + rng.normal(0, sigma, a.shape[:2])[..., None].astype(np.float32), 0, 255)
    img = Image.fromarray(a.astype(np.uint8))
    dr = ImageDraw.Draw(img, "RGBA")
    for _ in range(rnd.randrange(6, 26)):
        x0, y0 = rnd.uniform(0, w), rnd.uniform(0, h)
        r0 = rnd.uniform(0.6, 2.2)
        dr.ellipse((x0 - r0, y0 - r0, x0 + r0, y0 + r0), fill=(60, 55, 45, rnd.randrange(28, 70)))
    blur_r = prm["blur"] * 1.17 / 100.0
    if blur_r > 0.02:
        img = img.filter(ImageFilter.GaussianBlur(blur_r))
    img = img.filter(ImageFilter.UnsharpMask(radius=2, percent=68, threshold=2))
    bw = prm["color"] == "bw"
    if bw:
        img = img.convert("L")
        img = ImageEnhance.Contrast(img).enhance(1.22 * prm["contrast"] / 100.0)
        img = ImageEnhance.Brightness(img).enhance(1.03 * prm["brightness"] / 100.0)
        img = img.convert("RGB")
    else:
        img = ImageEnhance.Color(img).enhance(0.86)
        img = ImageEnhance.Contrast(img).enhance(1.06 * prm["contrast"] / 100.0)
        img = ImageEnhance.Brightness(img).enhance(prm["brightness"] / 100.0)
    ang = prm["rotate"] + (rnd.uniform(-prm["variance"], prm["variance"]) if prm["variance"] > 0 else 0.0)
    if not prm["border"]:
        if abs(ang) > 0.01:
            img = img.rotate(ang, resample=Image.BICUBIC, expand=False, fillcolor=(250, 250, 247))
        return img
    mx, my = int(w * 0.035), int(h * 0.03)
    bed = Image.new("RGB", (w + 2 * mx, h + 2 * my), (214, 214, 210))
    ba = np.asarray(bed).astype(np.float32)
    ba = np.clip(ba + rng.normal(0, 2.0, ba.shape[:2])[..., None].astype(np.float32), 0, 255)
    bed = Image.fromarray(ba.astype(np.uint8))
    sh = Image.new("RGB", bed.size, (214, 214, 210))
    shd = ImageDraw.Draw(sh)
    ox, oy = rnd.choice((-1, 1)) * int(w * 0.008), int(h * 0.01)
    shd.rectangle((mx + ox, my + oy, mx + w + ox, my + h + oy), fill=(118, 118, 114))
    sh = sh.filter(ImageFilter.GaussianBlur(12))
    bed = Image.blend(bed, sh, 0.35)
    sheet = img.rotate(ang, resample=Image.BICUBIC, expand=False, fillcolor=(250, 250, 247))
    bed.paste(sheet, (mx, my))
    bd = ImageDraw.Draw(bed)
    bd.rectangle((mx, my, mx + w - 1, my + h - 1), outline=(168, 166, 160), width=2)
    return bed


def api_to_scanned(d):
    """Convierte el PDF en otro que PARECE salido de un escáner real.
    Parámetros editables en d['scan'] (ver _SCAN_DEFAULTS); sin ellos,
    el resultado es el aspecto de siempre. El texto NO se desenfoca
    más allá del desenfoque elegido: se sigue leyendo."""
    import random
    doc = _open_tol(d)
    prm = _scan_params(d)
    out = pymupdf.open()
    rnd = random.Random(20261017)
    for _pi, page in enumerate(doc):
        bed = _scan_page(doc, _pi, prm, rnd)
        buf = io.BytesIO(); bed.save(buf, "JPEG", quality=80)
        fx = (bed.width / (prm["ppi"] / 72.0)) / page.rect.width
        fy = (bed.height / (prm["ppi"] / 72.0)) / page.rect.height
        npg = out.new_page(width=page.rect.width * fx, height=page.rect.height * fy)
        npg.insert_image(npg.rect, stream=buf.getvalue())
        if d.get("_prog"): d["_prog"]((_pi + 1) * 100 // max(1, doc.page_count))
    return {"pdf": b64e(_save_keep(out, d, new_document=True)), "pages": out.page_count}


def api_scan_preview(d):
    """Vista previa del efecto de escaneo sobre UNA página, con los
    parámetros dados; imagen acotada para que responda al instante."""
    import random
    doc = _open_tol(d)
    prm = _scan_params(d)
    pno = max(0, min(int(d.get("page", 0)), doc.page_count - 1))
    pw = doc[pno].rect.width
    if pw > 0:
        prm["ppi"] = min(prm["ppi"], 1150 * 72.0 / pw)
    img = _scan_page(doc, pno, prm, random.Random(20261017))
    buf = io.BytesIO(); img.save(buf, "PNG")
    return {"png": b64e(buf.getvalue()), "page": pno, "pages": doc.page_count}

def _skew_angle(imgL):
    """Ángulo de inclinación (grados) de una página en gris: proyección de
    filas con criterio de energía (suma de cuadrados), que da un pico
    mucho más nítido que la varianza; dos pasadas (gruesa y fina)."""
    import numpy as np
    from PIL import Image
    a = np.asarray(imgL, dtype=np.uint8)
    h, w = a.shape
    a = a[int(h * 0.04):int(h * 0.96), int(w * 0.03):int(w * 0.97)]
    if (a < 160).sum() < 80: return 0.0
    base = Image.fromarray(a)
    def score(ang):
        r = base.rotate(ang, resample=Image.BILINEAR, fillcolor=255)
        rows = (np.asarray(r, dtype=np.float32) < 160).sum(axis=1)
        return float((rows * rows).sum())
    best, bestv = 0.0, -1.0
    k = -6.0
    while k <= 6.01:
        v = score(k)
        if v > bestv: bestv, best = v, k
        k += 0.5
    k = best - 0.6
    while k <= best + 0.601:
        kk = round(k, 2)
        v = score(kk)
        if v > bestv: bestv, best = v, kk
        k += 0.1
    return best

def api_deskew(d):
    """Endereza paginas chuecas: detecta el angulo y lo corrige (salida en imagen)."""
    from PIL import Image
    doc = _open_tol(d)
    idx = set(parse_pages(d.get("pages", ""), doc.page_count) or list(range(doc.page_count)))
    out = pymupdf.open(); fixed = 0
    for i, page in enumerate(doc):
        ang = 0.0
        if i in idx:
            pix0 = page.get_pixmap(matrix=pymupdf.Matrix(2.2, 2.2))
            img0 = Image.frombytes("RGB", (pix0.width, pix0.height), pix0.samples)
            small = img0.convert("L"); small.thumbnail((850, 1200))
            ang = _skew_angle(small)
        if d.get("_prog"): d["_prog"]((i + 1) * 100 // doc.page_count)
        if i not in idx or abs(ang) < 0.12:
            # Página no tocada o ya derecha: se copia TAL CUAL (conserva su
            # texto buscable); antes TODO el documento salía convertido en
            # imagen aunque solo se corrigieran unas páginas.
            out.insert_pdf(doc, from_page=i, to_page=i)
            continue
        img = img0.rotate(ang, resample=Image.BICUBIC, expand=False, fillcolor=(255, 255, 255))
        fixed += 1
        buf = io.BytesIO(); img.save(buf, "JPEG", quality=80)
        npg = out.new_page(width=page.rect.width, height=page.rect.height)
        npg.insert_image(npg.rect, stream=buf.getvalue())
    return {"pdf": b64e(_save_keep(out, d, new_document=True)), "fixed": fixed, "pages": out.page_count}

# ===== Trabajos largos con progreso (1.8) =====
# Las operaciones que pueden tardar (comprimir, OCR, enderezar...) corren en
# un hilo y van reportando su avance; la interfaz pregunta cada medio segundo
# y muestra el porcentaje y el tiempo estimado que falta. Las operaciones
# reportan llamando a d["_prog"](porcentaje) en su bucle de paginas.
JOBS = {}
JOBS_LOCK = threading.Lock()

def _job_cb(jid):
    def cb(pct):
        with JOBS_LOCK:
            j = JOBS.get(jid)
            if j is None: return
            if j.get("cancel"):
                raise RuntimeError("Cancelado por el usuario")
            j["pct"] = max(0, min(99, int(pct))); j["known"] = True
    return cb

DL_STAGE = {}
DL_LOCK = threading.Lock()

def api_stage_download(d):
    data = b64d(d.get("data") or "")
    if not data: raise ValueError("Nada para descargar")
    tok = uuid.uuid4().hex[:16]
    with DL_LOCK:
        DL_STAGE[tok] = (data, d.get("name") or "archivo.pdf",
                         d.get("mime") or "application/pdf", time.time())
        for _k in [k for k, v in DL_STAGE.items() if time.time() - v[3] > 900]:
            DL_STAGE.pop(_k, None)
    return {"url": "/dl/" + tok}

_T0 = time.time()

def api_winmode(d):
    import sys as _s
    if "--ventana" not in _s.argv:
        return {"mode": "navegador"}
    try:
        import os as _o
        _dir = _o.path.dirname(_o.path.abspath(__file__))
        okf = _o.path.join(_dir, "aven_ventana.ok")
        if _o.path.exists(okf) and _o.path.getmtime(okf) > _T0 - 120:
            return {"mode": "nativa"}
        _det = ""
        try:
            with open(_o.path.join(_dir, "aven_ventana.log"), encoding="utf-8", errors="replace") as _f:
                _lines = [ln.rstrip()[:220] for ln in _f if ln.strip()]
            _det = "\n".join(_lines[-14:])
        except Exception:
            pass
        return {"mode": "respaldo Edge", "detail": _det}
    except Exception:
        pass
    return {"mode": "respaldo Edge"}


# ---------- certificados en bloque (1.19) ----------
import io as _io, os as _os, re as _re, tempfile as _tf, zipfile as _zf

DL_FILES = {}
_CERT_RX = _re.compile(r"\{\{[^{}]+\}\}")

def _cert_fmt_val(v):
    import datetime as _dt
    if v is None: return ""
    if isinstance(v, (_dt.datetime, _dt.date)): return v.strftime("%d/%m/%Y")
    if isinstance(v, float) and v.is_integer(): return str(int(v))
    return str(v).strip()

def _cert_read_excel(xl_bytes):
    from openpyxl import load_workbook
    wb = load_workbook(_io.BytesIO(xl_bytes), read_only=True, data_only=True)
    ws = wb.active
    cols, rows = [], []
    for row in ws.iter_rows(values_only=True):
        vals = [_cert_fmt_val(v) for v in row]
        if not cols:
            if any(vals):
                cols = [c or ("columna_%d" % (i + 1)) for i, c in enumerate(vals)]
            continue
        if not any(vals): continue
        rows.append({cols[i]: (vals[i] if i < len(vals) else "") for i in range(len(cols))})
    wb.close()
    if not cols: raise ValueError("El Excel no tiene encabezados en la primera fila")
    if not rows: raise ValueError("El Excel no tiene filas de datos (solo está el encabezado)")
    if len(rows) > 20000:
        raise ValueError("La base tiene más de 20 000 filas: divídela en partes para generar los certificados")
    return cols, rows

def _cert_slots(doc):
    """Localiza UNA vez cada marcador {{campo}}: por ocurrencia guarda página,
    rectángulo y estilo (tamaño, color, fuente, línea base) del propio marcador."""
    slots = {}
    for pno, page in enumerate(doc):
        txt = page.get_text()
        lits = {}
        for m in _CERT_RX.finditer(txt):
            nm = m.group(0)[2:-2].strip()
            if nm: lits.setdefault(nm, m.group(0))
        if not lits: continue
        spans = [s for b in page.get_text("dict")["blocks"] if b["type"] == 0
                 for l in b["lines"] for s in l["spans"]]
        for nm, lit in lits.items():
            rects = list(page.search_for(lit))
            if not rects:
                rects = [pymupdf.Rect(s["bbox"]) for s in spans if lit in s["text"]]
            for r in rects:
                st = {"size": 14.0, "color": (0, 0, 0), "font": "", "oy": None}
                for s in spans:
                    if pymupdf.Rect(s["bbox"]).intersects(r):
                        c = int(s["color"])
                        st = {"size": float(s["size"]),
                              "color": ((c >> 16 & 255) / 255.0, (c >> 8 & 255) / 255.0, (c & 255) / 255.0),
                              "font": s["font"], "oy": float(s["origin"][1])}
                        break
                slots.setdefault(nm, []).append(
                    {"p": pno, "r": [r.x0, r.y0, r.x1, r.y1], "size": st["size"],
                     "color": st["color"], "font": st["font"], "oy": st["oy"]})
    fields = []
    try:
        for page in doc:
            for w in page.widgets() or []:
                if w.field_name and w.field_name not in fields: fields.append(w.field_name)
    except Exception:
        pass
    return slots, fields

def _cert_colof(cols, low, nm):
    return nm if nm in cols else low.get(nm.lower())

def _cert_tpl(d):
    tpl = b64d(d.get("template") or "")
    if not tpl: raise ValueError("Falta el modelo PDF")
    return tpl

def api_cert_info(d):
    tpl = _cert_tpl(d)
    xl = b64d(d.get("excel") or "")
    if not xl: raise ValueError("Falta la base de datos Excel")
    doc = pymupdf.open(stream=tpl, filetype="pdf")
    slots, fields = _cert_slots(doc); doc.close()
    cols, rows = _cert_read_excel(xl)
    low = {c.lower(): c for c in cols}
    targets = list(slots.keys()) + [f for f in fields if f not in slots]
    for nm in (d.get("names") or []):
        if nm and nm not in targets: targets.append(nm)
    if not targets:
        raise ValueError("El modelo no tiene marcadores: escribe los datos en el PDF como {{nombre}}, {{curso}}, {{fecha}} (con doble llave), o usa un PDF con campos de formulario")
    matched = [t for t in targets if _cert_colof(cols, low, t)]
    missing = [t for t in targets if not _cert_colof(cols, low, t)]
    return {"rows": len(rows), "columns": cols, "targets": targets,
            "matched": matched, "missing": missing,
            "sample": {t: (rows[0].get(_cert_colof(cols, low, t)) if _cert_colof(cols, low, t) else "") for t in targets}}

def _cert_fname(base, used):
    s = _re.sub(r'[\\/:*?"<>|]+', "_", base or "").strip()
    s = _re.sub(r"\s+", " ", s)[:70].strip() or "certificado"
    name, i = s, 2
    while name.lower() in used:
        name = "%s (%d)" % (s, i); i += 1
    used.add(name.lower())
    return name + ".pdf"

def _cert_validate(cols, low, rows, slots, placed, wnames):
    """Regla 1.34: ningún certificado sale incompleto. Si falta una
    columna del Excel o hay filas sin dato en un campo obligatorio, se
    bloquea la generación diciendo exactamente qué falta."""
    needed = list(slots.keys()) + [f.get("name") or "" for f in placed] \
        + sorted(wnames)
    seen = set(); faltan = []; vacios = []
    for nm in needed:
        nm = (nm or "").strip()
        if not nm or nm.lower() in seen: continue
        seen.add(nm.lower())
        c = _cert_colof(cols, low, nm)
        if not c:
            faltan.append(nm); continue
        n = sum(1 for r in rows if not str(r.get(c) or "").strip())
        if n: vacios.append("«%s» (%d de %d filas sin dato)" % (nm, n, len(rows)))
    if faltan or vacios:
        msg = "No se generaron los certificados: faltan datos obligatorios."
        if faltan:
            msg += " Columnas que no están en el Excel: " + \
                ", ".join("«%s»" % f for f in faltan) + "."
        if vacios:
            msg += " Datos vacíos: " + ", ".join(vacios) + "."
        msg += " Completa la base y vuelve a intentarlo."
        raise ValueError(msg)


def _cert_fill_doc(tpl, row, cols, low, slots, placed, fields):
    """Rellena UN certificado (una fila) sobre el modelo: el
    mismo camino que usa el lote y la vista previa."""
    doc = pymupdf.open(stream=tpl, filetype="pdf")
    for nm, occs in slots.items():
        c = _cert_colof(cols, low, nm)
        val = row.get(c) if c else ""
        by_page = {}
        for o in occs: by_page.setdefault(o["p"], []).append(o)
        for pno, olist in by_page.items():
            page = doc[pno]
            for o in olist:
                r = o["r"]
                page.add_redact_annot(pymupdf.Rect(r[0] - 0.6, r[1] - 0.6, r[2] + 0.6, r[3] + 0.6))
            try:
                page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                                      graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
            except Exception:
                page.apply_redactions()
            if val:
                for o in olist:
                    r = o["r"]
                    low_f = (o["font"] or "").lower()
                    bold = any(k in low_f for k in ("bold", "black", "heavy", "semibold"))
                    ital = ("italic" in low_f) or ("oblique" in low_f)
                    fn = _fontpick(o["font"], None, bold, ital)
                    size = float(o["size"])
                    max_w = min(page.rect.width - 64, max((r[2] - r[0]) * 2.4, 150))
                    while size > 6.5 and pymupdf.get_text_length(val, fontname=fn, fontsize=size) > max_w:
                        size -= 0.5
                    tw = pymupdf.get_text_length(val, fontname=fn, fontsize=size)
                    cx = (r[0] + r[2]) / 2.0
                    oy = o["oy"] if o["oy"] else r[3] - size * 0.25
                    page.insert_text((max(24.0, cx - tw / 2.0), oy), val,
                                     fontsize=size, fontname=fn, color=o["color"])
    _rect_pages = {}
    for f in placed:
        if f.get("rect"):
            _rp = int(f.get("page") or 0)
            if _rp < doc.page_count:
                _rect_pages.setdefault(_rp, []).append(f["rect"])
    for _rp, _rects in _rect_pages.items():
        _pg = doc[_rp]
        for _r in _rects:
            _pg.add_redact_annot(pymupdf.Rect(_r[0] - 0.8, _r[1] - 0.8, _r[2] + 0.8, _r[3] + 0.8))
        try:
            _pg.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                                 graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
        except Exception:
            _pg.apply_redactions()
    for f in placed:
        _c = _cert_colof(cols, low, f.get("name") or "")
        _val = row.get(_c) if _c else ""
        if not _val: continue
        _pno = int(f.get("page") or 0)
        if _pno >= doc.page_count: continue
        _page = doc[_pno]
        _size = float(f.get("size") or 16)
        _fn = "hebo" if f.get("bold") else "helv"
        _hx = (f.get("color") or "#000000").lstrip("#")
        try: _col = tuple(int(_hx[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
        except Exception: _col = (0, 0, 0)
        _x = float(f.get("x") or 0); _y = float(f.get("y") or 0)
        _al = f.get("align") or "centro"
        _rect = f.get("rect")
        if _rect:
            _mw = min(_page.rect.width - 64, max((_rect[2] - _rect[0]) * 2.4, 150))
        else:
            _mw = max(60.0, _page.rect.width - 48)
        while _size > 6.5 and pymupdf.get_text_length(_val, fontname=_fn, fontsize=_size) > _mw:
            _size -= 0.5
        _tw = pymupdf.get_text_length(_val, fontname=_fn, fontsize=_size)
        if _rect:
            _cx = (_rect[0] + _rect[2]) / 2.0
            _ox = _cx - _tw / 2.0 if _al == "centro" else (_cx - _tw if _al == "derecha" else _rect[0])
            _oy = _rect[3] - _size * 0.22
        else:
            _ox = _x - _tw / 2.0 if _al == "centro" else (_x - _tw if _al == "derecha" else _x)
            _oy = _y + _size * 0.35
        _page.insert_text((max(12.0, _ox), _oy), _val,
                          fontsize=_size, fontname=_fn, color=_col)
    if fields:
        for page in doc:
            for w in page.widgets() or []:
                c = _cert_colof(cols, low, w.field_name)
                if c:
                    try:
                        w.field_value = row.get(c) or ""; w.update()
                    except Exception:
                        pass
    return doc


def api_cert_preview(d):
    """Vista previa (1.34): rellena la PRIMERA fila de la base sobre el
    modelo — con la misma validación y el mismo relleno del lote — y
    devuelve la imagen de la página del primer dato, para revisar antes
    de procesar todo el lote."""
    tpl = _cert_tpl(d)
    xl = b64d(d.get("excel") or "")
    if not xl: raise ValueError("Falta la base de datos Excel")
    cols, rows = _cert_read_excel(xl)
    if not rows: raise ValueError("La base Excel no tiene filas de datos")
    low = {c.lower(): c for c in cols}
    base_doc = pymupdf.open(stream=tpl, filetype="pdf")
    slots, fields = _cert_slots(base_doc)
    _wnames = set()
    for _pg in base_doc:
        for _w in (_pg.widgets() or []):
            if _w.field_name: _wnames.add(_w.field_name)
    base_doc.close()
    placed = [f for f in (d.get("fields") or []) if (f.get("name") or "").strip()]
    if not slots and not fields and not placed:
        raise ValueError("El modelo no tiene marcadores {{...}} ni campos ubicados con clics: ubica los datos primero")
    _cert_validate(cols, low, rows, slots, placed, _wnames)
    row = rows[0]
    doc = _cert_fill_doc(tpl, row, cols, low, slots, placed, fields)
    pno = int(placed[0].get("page") or 0) if placed else 0
    if pno >= doc.page_count: pno = 0
    pix = doc[pno].get_pixmap(matrix=pymupdf.Matrix(1.6, 1.6))
    img = b64e(pix.tobytes("png"))
    name_col = d.get("name_col") or (cols[0] if cols else None)
    who = (row.get(name_col) or "") if name_col else ""
    doc.close()
    return {"img": img, "who": who, "rows": len(rows)}


def api_cert_bulk(d):
    tpl = _cert_tpl(d)
    xl = b64d(d.get("excel") or "")
    if not xl: raise ValueError("Falta la base de datos Excel")
    cols, rows = _cert_read_excel(xl)
    low = {c.lower(): c for c in cols}
    _lim = int(d.get("limit") or 0)
    if _lim > 0: rows = rows[:_lim]
    name_col = d.get("name_col") or (cols[0] if cols else None)
    base_doc = pymupdf.open(stream=tpl, filetype="pdf")
    slots, fields = _cert_slots(base_doc)
    _wnames = set()
    for _pg in base_doc:
        for _w in (_pg.widgets() or []):
            if _w.field_name: _wnames.add(_w.field_name)
    base_doc.close()
    placed = [f for f in (d.get("fields") or []) if (f.get("name") or "").strip()]
    if not slots and not fields and not placed:
        raise ValueError("El modelo no tiene marcadores {{...}} ni campos ubicados con clics: ubica los datos primero")
    _cert_validate(cols, low, rows, slots, placed, _wnames)
    cb = d.get("_prog")
    tmpdir = _tf.mkdtemp(prefix="aven_cert_")
    zpath = _os.path.join(tmpdir, "certificados.zip")
    used = set(); total = len(rows)
    try:
        with _zf.ZipFile(zpath, "w", _zf.ZIP_DEFLATED, compresslevel=6) as z:
            for i, row in enumerate(rows):
                doc = _cert_fill_doc(tpl, row, cols, low, slots, placed, fields)
                z.writestr(_cert_fname(row.get(name_col) if name_col else "", used),
                           doc.tobytes(garbage=3, deflate=True))
                doc.close()
                if cb and (i % 5 == 0 or i == total - 1): cb((i + 1) * 100.0 / total)
    except Exception:
        try: _os.remove(zpath)
        except Exception: pass
        raise
    tok = uuid.uuid4().hex[:16]
    with DL_LOCK:
        DL_FILES[tok] = (zpath, "certificados.zip", time.time())
        for _k in [k for k, v in DL_FILES.items() if time.time() - v[2] > 900]:
            _p = DL_FILES.pop(_k)[0]
            try: _os.remove(_p)
            except Exception: pass
    return {"dlf": "/dlf/" + tok, "count": total,
            "zip_mb": round(_os.path.getsize(zpath) / 1048576.0, 1)}


def api_object_at(d):
    """Qué hay bajo el clic en modo edición: una línea de texto (con aviso si
    es una línea de relleno ______), una línea DIBUJADA, un dibujo o una
    imagen. Antes las líneas dibujadas no se reconocían y no se podían borrar."""
    doc0 = pymupdf.open(stream=P(d), filetype="pdf")
    if d.get("password") and doc0.authenticate(d["password"]) <= 0:
        raise ValueError("La contraseña no abre este PDF: revísala en el campo de Acceso (pestaña Archivo)")
    page = doc0[int(d.get("page", 0))]
    pw, ph = page.rect.width, page.rect.height
    t = api_text_at(d)
    if not t.get("found"):
        _d2 = dict(d); _d2["tol"] = 14
        t = api_text_at(_d2)
    if not t.get("found"):
        # Tercera pasada generosa (Luis, 2026-11-20): si hay texto cerca,
        # el clic es para EDITAR EL TEXTO, no para el dibujo que lo tapa
        # (borde de tabla o recuadro); el dibujo solo gana sin texto cerca.
        _d3 = dict(d); _d3["tol"] = 40
        t = api_text_at(_d3)
    if t.get("found"):
        txt = (t.get("text") or "").strip()
        blank = bool(txt) and all(ch in "_—–-.· " for ch in txt)
        out = dict(t); out.update({"kind": "text", "blank": blank, "page_w": pw, "page_h": ph})
        return out
    pt = pymupdf.Point(float(d["fx"]) * pw, float(d["fy"]) * ph)
    best = None
    try: drawings = page.get_drawings()
    except Exception: drawings = []
    for dr in drawings:
        r = dr["rect"]
        if pymupdf.Rect(r.x0 - 2, r.y0 - 3, r.x1 + 2, r.y1 + 3).contains(pt):
            area = max(r.width, 0.1) * max(r.height, 0.1)
            if best is None or area < best[0]: best = (area, r, dr)
    if best is not None:
        r, dr = best[1], best[2]
        kind = "linea" if (r.height <= 3.5 or r.width <= 3.5) else "dibujo"
        return {"kind": kind, "rect": [r.x0, r.y0, r.x1, r.y1], "page_w": pw, "page_h": ph,
                "color": list(dr["color"]) if dr.get("color") else [0, 0, 0],
                "width": dr.get("width") or 1,
                "fill": list(dr["fill"]) if dr.get("fill") else None}
    try:
        for img in page.get_images(full=True):
            for r in page.get_image_rects(img[0]):
                if r.contains(pt):
                    return {"kind": "imagen", "rect": [r.x0, r.y0, r.x1, r.y1], "page_w": pw, "page_h": ph}
    except Exception:
        pass
    return {"kind": None, "page_w": pw, "page_h": ph}

def api_delete_object(d):
    """Borra SOLO el objeto elegido (línea/dibujo o imagen) con redacción
    quirúrgica: el texto y el resto de la página quedan intactos."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if d.get("password") and doc.authenticate(d["password"]) <= 0:
        raise ValueError("La contraseña no abre este PDF: revísala en el campo de Acceso (pestaña Archivo)")
    page = doc[int(d.get("page", 0))]
    r = [float(v) for v in d["rect"]]
    # las líneas son trazos de alto cero: la redacción necesita holgura
    # vertical (±3) para alcanzarlas en modo "cubierto"; con ±0,4 no caen
    ey = 3.0 if (d.get("kind") or "") == "linea" else 1.0
    page.add_redact_annot(pymupdf.Rect(r[0] - 0.6, r[1] - ey, r[2] + 0.6, r[3] + ey))
    if (d.get("kind") or "") == "imagen":
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_REMOVE,
                              graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                              text=pymupdf.PDF_REDACT_TEXT_NONE)
    else:
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                              graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
                              text=pymupdf.PDF_REDACT_TEXT_NONE)
    return {"_raw_out": _save_keep(doc, d, garbage=4), "pages": doc.page_count}


def api_restyle_object(d):
    """Cambia el color y el grosor de una línea o dibujo SIN moverlo: se
    localiza el trazo exacto, se retira y se redibuja igual con el estilo
    nuevo. Las formas complejas (curvas) solo admiten borrado, y se avisa."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if d.get("password") and doc.authenticate(d["password"]) <= 0:
        raise ValueError("La contraseña no abre este PDF: revísala en el campo de Acceso (pestaña Archivo)")
    page = doc[int(d.get("page", 0))]
    r = [float(v) for v in d["rect"]]
    target = None
    for dr in page.get_drawings():
        if all(abs(a - b) < 0.6 for a, b in zip(dr["rect"], pymupdf.Rect(*r))):
            target = dr; break
    if target is None:
        raise ValueError("Ya no se encuentra ese objeto en la página (¿se editó el documento después de seleccionarlo?)")
    items = target["items"]
    if not items or any(it[0] not in ("l", "re") for it in items):
        raise ValueError("Este objeto es una forma compleja (curvas): por ahora solo se puede borrar. Las líneas y los recuadros sí aceptan color y grosor.")
    col = tuple(float(v) for v in d["color"])
    wid = max(0.3, min(12.0, float(d.get("width") or 1)))
    ey = 3.0 if (d.get("kind") or "") == "linea" else 1.0
    page.add_redact_annot(pymupdf.Rect(r[0] - 0.6, r[1] - ey, r[2] + 0.6, r[3] + ey))
    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                          graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
                          text=pymupdf.PDF_REDACT_TEXT_NONE)
    sh = page.new_shape()
    for it in items:
        if it[0] == "l": sh.draw_line(it[1], it[2])
        else: sh.draw_rect(it[1])
    if target.get("fill") is not None:
        sh.finish(color=col, fill=col, width=wid)
    else:
        sh.finish(color=col, fill=None, width=wid)
    sh.commit()
    return {"_raw_out": _save_keep(doc, d, garbage=4), "pages": doc.page_count}


def api_cert_scan(d):
    """Al elegir el modelo: cuántas páginas tiene y qué marcadores {{...}}
    trae ya escritos (esos datos se ubican solos, sin clics)."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    slots, fields = _cert_slots(doc)
    npages = doc.page_count; doc.close()
    return {"pages": npages, "markers": sorted(slots.keys()), "form_fields": fields}

def api_cert_probe(d):
    """Sondea la línea de texto bajo el clic (x, y en puntos) en el
    modelo: devuelve su texto, rectángulo, tamaño, negrita y color
    reales, para que el Dato nazca con el estilo del propio modelo y
    al generar se pueda borrar esa línea y escribir en su sitio."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if d.get("password") and doc.authenticate(d["password"]) <= 0:
        raise ValueError("La contraseña no abre este PDF")
    pno = int(d.get("page", 0))
    if pno < 0 or pno >= doc.page_count:
        raise ValueError("Página fuera de rango")
    page = doc[pno]
    x = float(d.get("x") or 0); y = float(d.get("y") or 0)
    lines = []
    for b in page.get_text("dict").get("blocks", []):
        for ln in b.get("lines", []):
            if ln.get("spans"):
                lines.append(ln)
    def _style(ln):
        sp = max(ln["spans"], key=lambda s: s.get("size", 0))
        fn = (sp.get("font") or "").lower()
        col = int(sp.get("color") or 0)
        return {"text": "".join(s.get("text", "") for s in ln["spans"]).strip(),
                "rect": [round(v, 1) for v in ln["bbox"]],
                "size": round(float(sp.get("size") or 16), 1),
                "bold": any(k in fn for k in ("bold", "black", "heavy", "semibold")),
                "color": "#%02x%02x%02x" % ((col >> 16) & 255, (col >> 8) & 255, col & 255),
                "font": sp.get("font") or ""}
    hit = None
    for ln in lines:
        r = ln["bbox"]
        if r[0] - 3 <= x <= r[2] + 3 and r[1] - 3 <= y <= r[3] + 3:
            hit = ln; break
    if hit is None:
        best = None; bestd = 1e9
        for ln in lines:
            r = ln["bbox"]
            if r[0] - 46 <= x <= r[2] + 46:
                dd = abs((r[1] + r[3]) / 2.0 - y)
                if dd < bestd:
                    bestd = dd; best = ln
        if best is not None and bestd <= max(14.0, (best["bbox"][3] - best["bbox"][1]) * 1.1):
            hit = best
    doc.close()
    if hit is None:
        return {"found": False}
    out = _style(hit); out["found"] = True
    return out


def api_cert_template(d):
    """Plantilla Excel lista para llenar: una columna por dato (los ubicados
    con clics y/o los marcadores) y dos filas de ejemplo."""
    names = [str(n).strip() for n in (d.get("names") or []) if str(n).strip()]
    if not names: raise ValueError("Primero ubica al menos un dato en el modelo (con clics o marcadores)")
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active; ws.title = "Datos"
    ws.append(names)
    for i in (1, 2):
        ws.append(["Ejemplo %d (%s)" % (i, n) for n in names])
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = 26
    tmpdir = _tf.mkdtemp(prefix="aven_plantilla_")
    path = _os.path.join(tmpdir, "plantilla_certificados.xlsx")
    wb.save(path)
    tok = uuid.uuid4().hex[:16]
    with DL_LOCK:
        DL_FILES[tok] = (path, "plantilla_certificados.xlsx", time.time())
    return {"dlf": "/dlf/" + tok}


def api_write_on_line(d):
    """Escribe un texto SOBRE una línea ______ (rellenar el formulario):
    centrado en la línea y apoyado en ella, sin moverla ni borrarla."""
    doc = pymupdf.open(stream=P(d), filetype="pdf")
    if d.get("password") and doc.authenticate(d["password"]) <= 0:
        raise ValueError("La contraseña no abre este PDF: revísala en el campo de Acceso (pestaña Archivo)")
    page = doc[int(d.get("page", 0))]
    r = [float(v) for v in d["rect"]]
    text = (d.get("text") or "").strip()
    if not text: raise ValueError("Escribe primero el texto que va sobre la línea")
    size = float(d.get("size") or 11)
    fn = "hebo" if d.get("bold") else "helv"
    col = tuple(float(v) for v in (d.get("color") or [0, 0, 0]))
    line_w = max(10.0, r[2] - r[0])
    max_w = min(page.rect.width - 48, line_w * 1.8)
    while size > 6.5 and pymupdf.get_text_length(text, fontname=fn, fontsize=size) > max_w:
        size -= 0.5
    tw = pymupdf.get_text_length(text, fontname=fn, fontsize=size)
    cx = (r[0] + r[2]) / 2.0
    ox = max(12.0, min(cx - tw / 2.0, page.rect.width - tw - 12))
    page.insert_text((ox, r[3] - 1.2), text, fontsize=size, fontname=fn, color=col)
    return {"_raw_out": _save_keep(doc, d, garbage=4), "pages": doc.page_count}

def api_job_start(d):
    op = d.get("op") or ""
    fn = APIS.get(op)
    if fn is None or op.startswith("/api/job") or op == "/api/fetch_doc":
        raise ValueError("Operación no válida para una tarea larga")
    args = dict(d.get("args") or {})
    if args.get("doc_id"):
        with DOCS_LOCK:
            _data = DOCS.get(args["doc_id"])
            if _data is not None: DOCS.move_to_end(args["doc_id"])
        if _data is None:
            raise ValueError("El documento ya no está en la memoria del programa (se abrieron otros después). Vuelve a abrir el PDF.")
        args["_raw"] = _data
    jid = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        for _k in [k for k, v in JOBS.items() if v.get("done") and time.time() - v["t0"] > 600]:
            JOBS.pop(_k, None)
        JOBS[jid] = {"pct": 0, "done": False, "cancel": False,
                     "t0": time.time(), "result": None, "error": None}
    def _run():
        args["_prog"] = _job_cb(jid)
        try:
            out = fn(args)
            if isinstance(out, dict) and isinstance(out.get("_raw_out"), (bytes, bytearray)):
                _raw = bytes(out.pop("_raw_out"))
                try: out["doc_id"] = store_doc(_raw)
                except Exception: pass
                out["pdf"] = None if args.get("light") else b64e(_raw)
            elif isinstance(out, dict) and isinstance(out.get("pdf"), str):
                try: out["doc_id"] = store_doc(b64d(out["pdf"]))
                except Exception: pass
            with JOBS_LOCK: JOBS[jid].update(done=True, result=out, pct=100)
        except Exception as e:
            with JOBS_LOCK: JOBS[jid].update(done=True, error=str(e))
    threading.Thread(target=_run, daemon=True).start()
    return {"job": jid}

def api_job_status(d):
    with JOBS_LOCK:
        j = JOBS.get(d.get("job") or "")
        if j is None:
            raise ValueError("Esa tarea ya no existe (el programa se reinició o la tarea expiró)")
        el = time.time() - j["t0"]; pct = j["pct"]
        out = {"done": j["done"], "pct": pct, "elapsed": round(el), "known": bool(j.get("known")),
               "eta": (round(el * (100 - pct) / pct) if (not j["done"] and pct > 0) else None)}
        if j["done"]:
            if j.get("error"): out["error"] = _friendly_err(Exception(j["error"]))
            else: out["result"] = j["result"]
            JOBS.pop(d.get("job"), None)
    return out

def api_job_cancel(d):
    with JOBS_LOCK:
        j = JOBS.get(d.get("job") or "")
        if j is not None: j["cancel"] = True
    return {"ok": True}

def _friendly_err(e):
    """Traduce los errores crudos de las librerías a español claro."""
    m = str(e)
    low = m.lower()
    if ("decrypt" in low or "encrypted" in low or "invalid password" in low
            or "password" in low and "contraseña" not in m):
        return ("El PDF está protegido con contraseña: escríbela en el campo "
                "de Acceso (pestaña Archivo) y vuelve a intentarlo.")
    if "document closed" in low:
        return "El documento se cerró inesperadamente; vuelve a abrir el PDF."
    return m

APIS = {"/api/open": api_open, "/api/info": api_info, "/api/render": api_render, "/api/merge": api_merge,
        "/api/insert_pdf": api_insert_pdf, "/api/reorder": api_reorder,
        "/api/to_word": api_to_word, "/api/to_excel": api_to_excel,
        "/api/ocr_text": api_ocr_text, "/api/ocr_pdf": api_ocr_pdf,
        "/api/replace_text": api_replace_text, "/api/make_cert": api_make_cert,
        "/api/text_at": api_text_at, "/api/edit_line": api_edit_line,
        "/api/sign": api_sign,
        "/api/extract": api_extract, "/api/split_each": api_split_each, "/api/split": api_split,
        "/api/rotate": api_rotate, "/api/delete_pages": api_delete_pages,
        "/api/watermark": api_watermark, "/api/watermark_image": api_watermark_image,
        "/api/add_text": api_add_text,
        "/api/stamp": api_stamp, "/api/encrypt": api_encrypt,
        "/api/decrypt": api_decrypt, "/api/compress": api_compress,
        "/api/to_images": api_to_images, "/api/to_text": api_to_text,
        "/api/images_to_pdf": api_images_to_pdf, "/api/text_to_pdf": api_text_to_pdf,
        "/api/form_fields": api_form_fields, "/api/fill_form": api_fill_form, "/api/extract_images": api_extract_images,
        "/api/to_scanned": api_to_scanned, "/api/deskew": api_deskew,
        "/api/scan_preview": api_scan_preview, "/api/to_pptx": api_to_pptx,
        "/api/office_to_pdf": api_office_to_pdf,
        "/api/fetch_doc": api_fetch_doc,
        "/api/stage_download": api_stage_download, "/api/winmode": api_winmode,
    "/api/cert_info": api_cert_info,
    "/api/cert_bulk": api_cert_bulk,
    "/api/cert_preview": api_cert_preview,
    "/api/cert_scan": api_cert_scan, "/api/cert_probe": api_cert_probe,
    "/api/cert_template": api_cert_template,
    "/api/object_at": api_object_at,
    "/api/delete_object": api_delete_object,
    "/api/restyle_object": api_restyle_object,
    "/api/write_on_line": api_write_on_line,
        "/api/place_image": api_place_image, "/api/draw_strokes": api_draw_strokes,
        "/api/job_start": api_job_start, "/api/job_status": api_job_status,
        "/api/job_cancel": api_job_cancel}

from aven_ui import UI

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path.startswith("/dlf/"):
            from urllib.parse import quote as _q2
            tok = self.path[5:].split("?")[0]
            with DL_LOCK: ent = DL_FILES.pop(tok, None)
            if ent is None:
                self.send_response(404); self.end_headers(); return
            pathf, name, _t = ent
            try: size = _os.path.getsize(pathf)
            except Exception:
                self.send_response(404); self.end_headers(); return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + _q2(name))
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(pathf, "rb") as fh:
                while True:
                    chunk = fh.read(262144)
                    if not chunk: break
                    self.wfile.write(chunk)
            try: _os.remove(pathf)
            except Exception: pass
            return
        if self.path.startswith("/dl/"):
            from urllib.parse import quote as _q
            tok = self.path[4:].split("?")[0]
            with DL_LOCK: ent = DL_STAGE.pop(tok, None)
            if ent is None:
                self.send_response(404); self.end_headers(); return
            data, name, mime, _t = ent
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + _q(name))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers(); self.wfile.write(data)
            return
        if self.path in ("/", "/index.html"):
            body = UI.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.end_headers(); self.wfile.write(body)
        else:
            self.send_response(404); self.end_headers()
    def do_POST(self):
        fn = APIS.get(self.path)
        if not fn:
            self.send_response(404); self.end_headers(); return
        try:
            n = int(self.headers.get("Content-Length", 0))
            d = json.loads(self.rfile.read(n) or b"{}")
            if d.get("doc_id"):
                with DOCS_LOCK:
                    _data = DOCS.get(d["doc_id"])
                    if _data is not None: DOCS.move_to_end(d["doc_id"])
                if _data is None:
                    raise ValueError("El documento ya no está en la memoria del programa (se abrieron otros después). Vuelve a abrir el PDF.")
                d["_raw"] = _data
            out = fn(d); code = 200
            if isinstance(out, dict) and isinstance(out.get("_raw_out"), (bytes, bytearray)):
                _raw = bytes(out.pop("_raw_out"))
                try: out["doc_id"] = store_doc(_raw)
                except Exception: pass
                out["pdf"] = None if d.get("light") else b64e(_raw)
            elif self.path != "/api/fetch_doc" and isinstance(out, dict) and isinstance(out.get("pdf"), str):
                try: out["doc_id"] = store_doc(b64d(out["pdf"]))
                except Exception: pass
            if d.get("light") and isinstance(out, dict) and out.get("doc_id") and isinstance(out.get("pdf"), str):
                out = dict(out); out["pdf"] = None  # la interfaz lo adopta por doc_id
        except Exception as e:
            out = {"error": _friendly_err(e)}; code = 400
        body = json.dumps(out).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

if __name__ == "__main__":
    import sys, threading, time
    if "--ventana" in sys.argv:
        PORT = 8890  # la edición instalada usa su propio puerto
    def _serve():
        ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
    print(f"Aven PDF escuchando en http://127.0.0.1:{PORT}  (Ctrl+C para cerrar)")
    if "--ventana" in sys.argv:
        import os as _os, traceback as _tb, subprocess as _sp
        _dir = _os.path.dirname(_os.path.abspath(__file__))
        def _log(msg):
            try:
                with open(_os.path.join(_dir, "aven_ventana.log"), "a", encoding="utf-8") as f:
                    f.write(msg + "\n")
            except Exception:
                pass
        _log("=== inicio en modo ventana ===")
        if sys.platform == "win32":
            try:
                import ctypes as _ct
                _mutex = _ct.windll.kernel32.CreateMutexW(None, False, "AvenPDFVentana")
            except Exception:
                pass
        threading.Thread(target=_serve, daemon=True).start()
        time.sleep(1.2)

        def _respaldo_edge():
            # Respaldo: Edge en modo aplicación (ventana sin barra de direcciones)
            _edge = None
            for _cand in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                          r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
                if _os.path.exists(_cand):
                    _edge = _cand
                    break
            if _edge:
                try:
                    _log("respaldo: Edge en modo app -> " + _edge)
                    _sp.Popen([_edge, f"--app=http://127.0.0.1:{PORT}", "--window-size=1440,950"])
                    while True: time.sleep(3600)
                except Exception:
                    _log("FALLO respaldo Edge app:\n" + _tb.format_exc())
            import webbrowser
            webbrowser.open(f"http://127.0.0.1:{PORT}")
            try:
                while True: time.sleep(3600)
            except KeyboardInterrupt:
                pass

        # La ventana corre en un PROCESO HIJO y debe PROBAR que abrió:
        # escribe una señal cuando la página carga dentro de ella. Si el
        # hijo muere antes de la señal, o pasan 25 s sin señal (estrellón
        # nativo que deja el proceso zombi, como pasaba en algunas PC),
        # el servidor sobrevive y entra el respaldo en vez de no abrir nada.
        _marca = _os.path.join(_dir, "aven_ventana.ok")
        _bien = False
        _hijo = None
        for _intento in (1, 2, 3):
            try: _os.remove(_marca)
            except Exception: pass
            _env = dict(_os.environ)
            if _intento == 2:
                # Modo seguro (1.31): sin GPU. El «access violation» de
                # WebView2 en varias PC viene de la aceleración gráfica;
                # este segundo intento la apaga antes de rendirse al
                # respaldo Edge.
                _env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = "--disable-gpu --disable-accelerated-2d-canvas"
                _log("ventana propia: intento 2 en modo seguro (sin GPU)")
            if _intento == 3:
                # Tercer intento (1.33): sin GPU y con la carpeta de
                # datos de WebView2 en %TEMP%. Si la ruta por defecto
                # del perfil está bloqueada o sin permiso en la PC, el
                # control muere antes de cargar; en TEMP siempre puede
                # escribir.
                import tempfile as _tf2
                _env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = "--disable-gpu --disable-accelerated-2d-canvas"
                _env["WEBVIEW2_USER_DATA_FOLDER"] = _os.path.join(_tf2.gettempdir(), "AvenPDF-WV2")
                _log("ventana propia: intento 3 (sin GPU, datos en TEMP)")
            _hijo = _sp.Popen([sys.executable, _os.path.abspath(__file__), "--solo-ventana"], env=_env)
            _t0 = time.time()
            while time.time() - _t0 < 10:
                if _os.path.exists(_marca):
                    _bien = True
                    break
                if _hijo.poll() is not None:
                    break
                time.sleep(0.3)
            if _bien:
                break
            _log("ventana propia: intento %d sin senal; %s" % (_intento,
                 "reintentando" if _intento < 3 else "va el respaldo"))
            try: _hijo.kill()
            except Exception: pass
            try: _hijo.wait(timeout=3)
            except Exception: pass
            time.sleep(0.6)
        if not _bien:
            _respaldo_edge()
        else:
            _log("ventana propia en marcha")
            try:
                _hijo.wait()
            except KeyboardInterrupt:
                pass
            _log("ventana cerrada; fin del programa")
    elif "--solo-ventana" in sys.argv:
        # Proceso hijo: solo abre la ventana nativa contra el servidor del padre.
        import os as _os, traceback as _tb
        _dir = _os.path.dirname(_os.path.abspath(__file__))
        def _log(msg):
            try:
                with open(_os.path.join(_dir, "aven_ventana.log"), "a", encoding="utf-8") as f:
                    f.write(msg + "\n")
            except Exception:
                pass
        try:
            import faulthandler as _fh
            _fh.enable(file=open(_os.path.join(_dir, "aven_ventana.log"), "a", encoding="utf-8"), all_threads=True)
        except Exception:
            pass
        try:
            if _os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"):
                _log("hijo en modo seguro (sin GPU): " + _os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"])
            if _os.environ.get("WEBVIEW2_USER_DATA_FOLDER"):
                _log("hijo: carpeta de datos WebView2 en " + _os.environ["WEBVIEW2_USER_DATA_FOLDER"])
            _log("importando pywebview...")
            try:
                from pythonnet import load as _pn_load
                _pn_load("netfx")
                _log("pythonnet: runtime .NET Framework forzado")
            except Exception as _pe:
                _log("pythonnet: sin forzar (" + str(_pe)[:90] + ")")
            import webview
            _log("pywebview importado; creando la ventana")
            _win = webview.create_window("Aven PDF", "http://127.0.0.1:8890",
                                  width=1440, height=950, min_size=(1000, 700),
                                  shadow=False)
            def _senal():
                # La página cargó dentro de la ventana: avisar al padre.
                try:
                    with open(_os.path.join(_dir, "aven_ventana.ok"), "w", encoding="utf-8") as f:
                        f.write("ok")
                except Exception:
                    pass
            try: _win.events.loaded += _senal
            except Exception: pass
            _datos = _os.path.join(_dir, "webview-data")
            try: _os.makedirs(_datos, exist_ok=True)
            except Exception: pass
            try:
                webview.start(gui="edgechromium", storage_path=_datos)
            except TypeError:
                try:
                    webview.start(gui="edgechromium")
                except TypeError:
                    webview.start()
            _log("ventana cerrada normalmente")
        except Exception:
            _log("FALLO ventana propia:\n" + _tb.format_exc())
            raise
    else:
        _serve()
