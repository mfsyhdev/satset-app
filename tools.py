"""
SatSet - alat gambar, dokumen & PDF.
Semua endpoint menerima multipart/form-data dan mengembalikan 1 file.
"""
import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile

from flask import Blueprint, jsonify, request, send_file, after_this_request
from PIL import Image, ImageEnhance, ImageFilter, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()  # foto HEIC dari iPhone
except Exception:  # noqa: BLE001
    pass

import pymupdf
import img2pdf

bp = Blueprint("tools", __name__, url_prefix="/api")

MODEL_DIR = os.getenv("MODEL_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "models"))
MAX_OUT_PIXELS = int(os.getenv("MAX_OUT_PIXELS", str(24_000_000)))  # batas hasil upscale (~24 MP)
Image.MAX_IMAGE_PIXELS = 120_000_000
_lo_lock = threading.Semaphore(2)  # maks 2 LibreOffice sekaligus (hemat RAM)


class ToolError(Exception):
    pass


@bp.errorhandler(ToolError)
def _tool_error(e):
    return jsonify(error=str(e)), 422


# ---------------------------------------------------------------- helpers

def stem_of(name: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", os.path.splitext(name or "file")[0]).strip("_")
    return (s or "file")[:80]


def ext_of(name: str) -> str:
    return os.path.splitext(name or "")[1].lower().lstrip(".")


def need_file(key="file"):
    f = request.files.get(key)
    if not f or not f.filename:
        raise ToolError("Pilih file dulu.")
    return f


def need_files(key="files"):
    fs = [f for f in request.files.getlist(key) if f and f.filename]
    if not fs:
        raise ToolError("Pilih minimal satu file.")
    return fs


def workdir():
    d = tempfile.mkdtemp(prefix="alltool_")

    @after_this_request
    def _cleanup(resp):
        threading.Thread(target=lambda: (time.sleep(5), shutil.rmtree(d, ignore_errors=True)), daemon=True).start()
        return resp
    return d


MIME = {
    "pdf": "application/pdf", "zip": "application/zip", "txt": "text/plain",
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
    "gif": "image/gif", "bmp": "image/bmp", "tiff": "image/tiff", "ico": "image/x-icon",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "csv": "text/csv", "odt": "application/vnd.oasis.opendocument.text", "html": "text/html",
}


def reply(data, name):
    """data: bytes atau path file."""
    ext = ext_of(name)
    src = io.BytesIO(data) if isinstance(data, (bytes, bytearray)) else data
    return send_file(src, as_attachment=True, download_name="SatSet_" + name,
                     mimetype=MIME.get(ext, "application/octet-stream"))


def open_image(f) -> Image.Image:
    try:
        im = Image.open(f.stream)
        im = ImageOps.exif_transpose(im)  # ikuti rotasi foto HP
        im.load()
        return im
    except Exception as e:  # noqa: BLE001
        raise ToolError("File bukan gambar yang bisa dibaca.") from e


def flatten(im: Image.Image, bg=(255, 255, 255)) -> Image.Image:
    """Hilangkan transparansi (untuk JPG)."""
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        base = Image.new("RGB", im.size, bg)
        base.paste(im, mask=im.split()[-1])
        return base
    return im.convert("RGB")


def save_image(im: Image.Image, fmt: str, quality: int = 90) -> bytes:
    buf = io.BytesIO()
    fmt = fmt.lower()
    if fmt in ("jpg", "jpeg"):
        flatten(im).save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
    elif fmt == "png":
        (im if im.mode in ("RGB", "RGBA", "L", "LA", "P") else im.convert("RGBA")).save(buf, "PNG", optimize=True)
    elif fmt == "webp":
        im.convert("RGBA" if "A" in im.getbands() else "RGB").save(buf, "WEBP", quality=quality, method=4)
    elif fmt == "gif":
        im.convert("RGBA").save(buf, "GIF")
    elif fmt == "bmp":
        flatten(im).save(buf, "BMP")
    elif fmt == "tiff":
        im.save(buf, "TIFF", compression="tiff_lzw")
    elif fmt == "ico":
        im.convert("RGBA").save(buf, "ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    elif fmt == "pdf":
        flatten(im).save(buf, "PDF", resolution=150)
    else:
        raise ToolError("Format tujuan tidak didukung.")
    return buf.getvalue()


def parse_pages(spec: str, total: int) -> list[int]:
    """'1-3,5' -> [0,1,2,4] (indeks 0). Kosong = semua."""
    spec = (spec or "").replace(" ", "")
    if not spec:
        return list(range(total))
    out = []
    for part in spec.split(","):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise ToolError(f"Format halaman salah: '{part}'. Contoh: 1-3,5")
        a = int(m.group(1))
        b = int(m.group(2) or a)
        if a > b:
            a, b = b, a
        for p in range(a, b + 1):
            if 1 <= p <= total and p - 1 not in out:
                out.append(p - 1)
    if not out:
        raise ToolError(f"Halaman tidak ada. Dokumen ini punya {total} halaman.")
    return out


def open_pdf(f, password: str | None = None) -> pymupdf.Document:
    try:
        doc = pymupdf.open(stream=f.read(), filetype="pdf")
    except Exception as e:  # noqa: BLE001
        raise ToolError("File bukan PDF yang valid.") from e
    if doc.needs_pass:
        if not password or not doc.authenticate(password):
            raise ToolError("PDF ini dikunci. Masukkan password yang benar." if password
                            else "PDF ini dikunci password. Buka kuncinya dulu di alat 'Buka Kunci PDF'.")
    return doc


def pdf_bytes(doc: pymupdf.Document, **kw) -> bytes:
    return doc.tobytes(garbage=4, deflate=True, clean=True, **kw)


# ---------------------------------------------------------------- GAMBAR

_sr_cache = {}


def _superres(scale: int):
    if scale in _sr_cache:
        return _sr_cache[scale]
    try:
        import cv2
        path = os.path.join(MODEL_DIR, f"FSRCNN_x{scale}.pb")
        if not os.path.exists(path):
            raise FileNotFoundError(path)
        sr = cv2.dnn_superres.DnnSuperResImpl_create()
        sr.readModel(path)
        sr.setModel("fsrcnn", scale)
    except Exception:  # noqa: BLE001
        sr = None
    _sr_cache[scale] = sr
    return sr


@bp.post("/img/upscale")
def img_upscale():
    """Perbesar resolusi 2x/4x dengan AI (FSRCNN) + penajaman."""
    f = need_file()
    scale = 4 if request.form.get("scale") == "4" else 2
    fmt = request.form.get("format", "png").lower()
    if fmt not in ("png", "jpg", "webp"):
        fmt = "png"
    im = open_image(f)
    has_alpha = "A" in im.getbands()
    alpha = im.getchannel("A") if has_alpha else None
    rgb = im.convert("RGB")
    w, h = rgb.size
    if w * h * scale * scale > MAX_OUT_PIXELS:
        # kecilkan input dulu supaya hasil tidak melebihi batas
        k = (MAX_OUT_PIXELS / (w * h * scale * scale)) ** 0.5
        if k < 0.5 and scale == 4:
            scale = 2
            k = min(1.0, (MAX_OUT_PIXELS / (w * h * 4)) ** 0.5)
        if k < 1:
            rgb = rgb.resize((max(1, int(w * k)), max(1, int(h * k))), Image.LANCZOS)
            w, h = rgb.size

    sr = _superres(scale)
    if sr is not None:
        import cv2
        import numpy as np
        arr = cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)
        out = sr.upsample(arr)
        big = Image.fromarray(cv2.cvtColor(out, cv2.COLOR_BGR2RGB))
    else:
        big = rgb.resize((w * scale, h * scale), Image.LANCZOS)
    big = big.filter(ImageFilter.UnsharpMask(radius=1.6, percent=70, threshold=2))
    if alpha is not None:
        big.putalpha(alpha.resize(big.size, Image.LANCZOS))
    data = save_image(big, fmt, 95)
    return reply(data, f"{stem_of(f.filename)}_{scale}x.{fmt}")


@bp.post("/img/convert")
def img_convert():
    """Ubah format gambar: JPG/JPEG/PNG/WEBP/GIF/BMP/TIFF/ICO/PDF (input termasuk HEIC)."""
    f = need_file()
    to = request.form.get("to", "jpg").lower()
    q = max(10, min(100, int(request.form.get("quality", "90") or 90)))
    im = open_image(f)
    return reply(save_image(im, to, q), f"{stem_of(f.filename)}.{to}")


@bp.post("/img/compress")
def img_compress():
    """Kompres foto di server (dipakai bila browser tidak bisa, mis. HEIC di Android)."""
    f = need_file()
    q = max(10, min(95, int(request.form.get("quality", "75") or 75)))
    max_w = int(request.form.get("max", "0") or 0)
    to = request.form.get("to", "jpg").lower()
    if to not in ("jpg", "webp", "png"):
        to = "jpg"
    im = open_image(f)
    if max_w and max(im.size) > max_w:
        im.thumbnail((max_w, max_w), Image.LANCZOS)
    return reply(save_image(im, to, q), f"{stem_of(f.filename)}_kompres.{to}")


@bp.post("/img/wa-hd")
def img_wa_hd():
    """Peng-HD & kompres pintar foto agar tidak pecah saat upload WhatsApp."""
    f = need_file()
    raw = f.read()
    f.stream = io.BytesIO(raw)
    im = open_image(f)
    preset = request.form.get("preset", "status").lower()
    sharp = max(0.0, min(2.0, float(request.form.get("sharp", "0.45") or 0.45)))
    clarity = request.form.get("clarity", "1") == "1"
    auto_comp = request.form.get("comp", "auto") != "max"

    presets = {
        "status": (1920, 1080, 480, 94, 74, False),
        "hd":     (2560, 1280, 1800, 95, 78, False),
        "chat":   (1600, 1080, 350, 93, 72, False),
        "dp":     (1080, 640, 280, 94, 75, True),
    }
    max_s, min_s, lim_kb, q_hi, q_lo, sq = presets.get(preset, presets["status"])
    rgb = flatten(im)
    w, h = rgb.size
    if sq:
        side = min(w, h)
        left, top = (w - side) // 2, (h - side) // 2
        rgb = rgb.crop((left, top, left + side, top + side))
        target = max_s if side > max_s else (min(min_s, side * 2) if side < min_s else side)
        if target != side:
            rgb = rgb.resize((target, target), Image.LANCZOS)
    else:
        long_s = max(w, h)
        if long_s > max_s:
            k = max_s / long_s
            rgb = rgb.resize((max(1, int(round(w * k))), max(1, int(round(h * k)))), Image.LANCZOS)
        elif long_s < min_s:
            k = min(2.0, min_s / long_s)
            rgb = rgb.resize((max(1, int(round(w * k))), max(1, int(round(h * k)))), Image.LANCZOS)

    if clarity:
        rgb = ImageEnhance.Contrast(rgb).enhance(1.06)
        rgb = ImageEnhance.Color(rgb).enhance(1.07)
    if sharp > 0:
        rgb = rgb.filter(ImageFilter.UnsharpMask(radius=1.4, percent=int(sharp * 110), threshold=2))

    if not auto_comp:
        data = save_image(rgb, "jpg", 94)
    else:
        lim = lim_kb * 1000
        data = save_image(rgb, "jpg", q_hi)
        if len(data) > lim:
            lo, hi, best = q_lo, q_hi, None
            for _ in range(7):
                mid = (lo + hi) // 2
                cand = save_image(rgb, "jpg", mid)
                if len(cand) <= lim:
                    best = cand
                    lo = mid + 1
                else:
                    hi = mid - 1
            data = best or save_image(rgb, "jpg", q_lo)

    resp = reply(data, f"{stem_of(f.filename)}_WA_{preset}.jpg")
    resp.headers["X-Size-Before"] = str(len(raw))
    resp.headers["X-Size-After"] = str(len(data))
    resp.headers["Access-Control-Expose-Headers"] = "X-Size-Before, X-Size-After, Content-Disposition"
    return resp


# ---------------------------------------------------------------- DOKUMEN

LO_IN = {"doc", "docx", "odt", "rtf", "txt", "html", "htm", "xls", "xlsx", "ods", "csv",
         "ppt", "pptx", "odp", "md"}
LO_FILTER = {"txt": "txt:Text (encoded):UTF8", "csv": "csv:Text - txt - csv (StarCalc):44,34,76"}


def libreoffice(src: str, to: str, outdir: str) -> str:
    profile = tempfile.mkdtemp(prefix="lo_profile_")
    cmd = ["soffice", f"-env:UserInstallation=file://{profile}", "--headless", "--norestore",
           "--convert-to", LO_FILTER.get(to, to), "--outdir", outdir, src]
    try:
        with _lo_lock:
            subprocess.run(cmd, check=True, timeout=180, capture_output=True)
    except subprocess.TimeoutExpired as e:
        raise ToolError("Konversi terlalu lama. Coba file yang lebih kecil.") from e
    except Exception as e:  # noqa: BLE001
        raise ToolError("Gagal mengonversi dokumen ini.") from e
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    out = os.path.join(outdir, os.path.splitext(os.path.basename(src))[0] + "." + to)
    if not os.path.exists(out):
        raise ToolError("Konversi ini tidak didukung untuk file tersebut.")
    return out


@bp.post("/doc/convert")
def doc_convert():
    """
    PDF  -> docx | txt | jpg | png
    Word/Excel/PPT/TXT/ODT/RTF/CSV/HTML -> pdf | docx | txt | odt | xlsx | csv | pptx
    """
    f = need_file()
    to = request.form.get("to", "pdf").lower()
    src_ext = ext_of(f.filename)
    name = stem_of(f.filename)
    d = workdir()

    if src_ext == "pdf":
        if to == "docx":
            src = os.path.join(d, name + ".pdf")
            f.save(src)
            out = os.path.join(d, name + ".docx")
            try:
                from pdf2docx import Converter
                cv = Converter(src)
                cv.convert(out, multi_processing=False)
                cv.close()
            except Exception as e:  # noqa: BLE001
                raise ToolError("Gagal mengubah PDF ke Word. PDF hasil scan belum didukung.") from e
            return reply(out, name + ".docx")
        doc = open_pdf(f, request.form.get("password"))
        if to == "txt":
            text = "\n\n".join(p.get_text() for p in doc)
            if not text.strip():
                raise ToolError("Tidak ada teks di PDF ini (mungkin hasil scan/foto).")
            return reply(text.encode("utf-8"), name + ".txt")
        if to in ("jpg", "png"):
            return _pdf_to_images(doc, name, to, 150)
        raise ToolError("PDF hanya bisa diubah ke Word, TXT, JPG atau PNG.")

    if src_ext not in LO_IN:
        raise ToolError("Jenis file ini belum didukung.")
    if to not in ("pdf", "docx", "txt", "odt", "xlsx", "csv", "pptx", "html"):
        raise ToolError("Format tujuan tidak didukung.")
    if to == src_ext:
        raise ToolError("Format asal dan tujuan sama.")
    src = os.path.join(d, name + "." + src_ext)
    f.save(src)
    if src_ext == "md":  # LibreOffice membaca markdown sebagai teks biasa
        os.rename(src, src[:-3] + ".txt")
        src = src[:-3] + ".txt"
    outdir = os.path.join(d, "out")
    os.makedirs(outdir)
    out = libreoffice(src, to, outdir)
    return reply(out, name + "." + to)


# ---------------------------------------------------------------- PDF

def _pdf_to_images(doc, name, fmt, dpi):
    n = len(doc)
    if n > 200:
        raise ToolError("Maksimal 200 halaman.")
    imgs = []
    for i, page in enumerate(doc):
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        data = pix.tobytes("png")
        if fmt == "jpg":
            data = save_image(Image.open(io.BytesIO(data)), "jpg", 90)
        imgs.append((f"{name}_hal{i + 1:03d}.{fmt}", data))
    if n == 1:
        return reply(imgs[0][1], imgs[0][0])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for fn, data in imgs:
            z.writestr(fn, data)
    return reply(buf.getvalue(), f"{name}_{fmt}.zip")


@bp.post("/pdf/merge")
def pdf_merge():
    """Gabung beberapa PDF (dan gambar) jadi satu, sesuai urutan upload."""
    files = need_files()
    if len(files) < 2:
        raise ToolError("Pilih minimal 2 file untuk digabung.")
    out = pymupdf.open()
    for f in files:
        if ext_of(f.filename) == "pdf":
            src = open_pdf(f)
            out.insert_pdf(src)
        else:
            im = open_image(f)
            pdf = pymupdf.open("pdf", save_image(im, "pdf"))
            out.insert_pdf(pdf)
    return reply(pdf_bytes(out), f"{stem_of(files[0].filename)}_gabungan.pdf")


@bp.post("/pdf/split")
def pdf_split():
    """mode=range: ambil halaman tertentu jadi 1 PDF. mode=all: tiap halaman jadi PDF (zip)."""
    f = need_file()
    doc = open_pdf(f)
    name = stem_of(f.filename)
    if request.form.get("mode") == "all":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for i in range(len(doc)):
                one = pymupdf.open()
                one.insert_pdf(doc, from_page=i, to_page=i)
                z.writestr(f"{name}_hal{i + 1:03d}.pdf", pdf_bytes(one))
        return reply(buf.getvalue(), f"{name}_per_halaman.zip")
    pages = parse_pages(request.form.get("pages", ""), len(doc))
    doc.select(pages)
    return reply(pdf_bytes(doc), f"{name}_hal_{request.form.get('pages', '').replace(',', '_') or 'semua'}.pdf")


@bp.post("/pdf/delete")
def pdf_delete():
    f = need_file()
    doc = open_pdf(f)
    drop = set(parse_pages(request.form.get("pages", ""), len(doc)))
    if not request.form.get("pages", "").strip():
        raise ToolError("Tulis halaman yang mau dihapus. Contoh: 2,4-5")
    keep = [i for i in range(len(doc)) if i not in drop]
    if not keep:
        raise ToolError("Tidak bisa menghapus semua halaman.")
    doc.select(keep)
    return reply(pdf_bytes(doc), f"{stem_of(f.filename)}_edit.pdf")


@bp.post("/pdf/rotate")
def pdf_rotate():
    f = need_file()
    doc = open_pdf(f)
    angle = int(request.form.get("angle", "90") or 90)
    if angle not in (90, 180, 270):
        angle = 90
    for i in parse_pages(request.form.get("pages", ""), len(doc)):
        p = doc[i]
        p.set_rotation((p.rotation + angle) % 360)
    return reply(pdf_bytes(doc), f"{stem_of(f.filename)}_putar.pdf")


@bp.post("/pdf/compress")
def pdf_compress():
    f = need_file()
    raw = f.read()
    f.stream = io.BytesIO(raw)
    doc = open_pdf(f)
    level = request.form.get("level", "medium")
    dpi, q = {"low": (150, 80), "medium": (110, 65), "high": (72, 45)}.get(level, (110, 65))
    try:
        doc.rewrite_images(dpi_threshold=dpi + 20, dpi_target=dpi, quality=q, lossy=True, lossless=True, bitonal=True, color=True, gray=True)
    except Exception:  # noqa: BLE001
        pass
    try:
        doc.subset_fonts()
    except Exception:  # noqa: BLE001
        pass
    data = doc.tobytes(garbage=4, deflate=True, deflate_images=True, deflate_fonts=True, clean=True, use_objstms=1)
    if len(data) >= len(raw):
        data = raw  # sudah optimal
    resp = reply(data, f"{stem_of(f.filename)}_kompres.pdf")
    resp.headers["X-Size-Before"] = str(len(raw))
    resp.headers["X-Size-After"] = str(len(data))
    resp.headers["Access-Control-Expose-Headers"] = "X-Size-Before, X-Size-After, Content-Disposition"
    return resp


@bp.post("/pdf/pagenum")
def pdf_pagenum():
    f = need_file()
    doc = open_pdf(f)
    pos = request.form.get("position", "bottom-center")
    style = request.form.get("style", "n")  # n | n/total | Halaman n
    start = int(request.form.get("start", "1") or 1)
    total = len(doc)
    for i, page in enumerate(doc):
        n = i + start
        label = {"n/total": f"{n} / {total + start - 1}", "halaman": f"Halaman {n}"}.get(style, str(n))
        r = page.rect
        fs = 10
        tw = pymupdf.get_text_length(label, fontname="helv", fontsize=fs)
        y = r.height - 24 if pos.startswith("bottom") else 30
        x = {"left": 36, "right": r.width - 36 - tw}.get(pos.split("-")[1], (r.width - tw) / 2)
        page.insert_text((x, y), label, fontsize=fs, fontname="helv", color=(0.25, 0.25, 0.25))
    return reply(pdf_bytes(doc), f"{stem_of(f.filename)}_nomor.pdf")


@bp.post("/pdf/watermark")
def pdf_watermark():
    f = need_file()
    doc = open_pdf(f)
    text = (request.form.get("text") or "").strip()[:60]
    if not text:
        raise ToolError("Tulis teks watermark.")
    opacity = max(0.05, min(1.0, float(request.form.get("opacity", "0.15") or 0.15)))
    for page in doc:
        r = page.rect
        fs = max(24, min(110, int(r.width * 1.1 / max(4, len(text)))))
        tw = pymupdf.get_text_length(text, fontname="hebo", fontsize=fs)
        center = pymupdf.Point(r.width / 2, r.height / 2)
        page.insert_text((center.x - tw / 2, center.y + fs / 3), text, fontsize=fs, fontname="hebo",
                         color=(0.5, 0.5, 0.5), fill_opacity=opacity, stroke_opacity=opacity,
                         morph=(center, pymupdf.Matrix(45 if r.width < r.height else 30)))
    return reply(pdf_bytes(doc), f"{stem_of(f.filename)}_watermark.pdf")


@bp.post("/pdf/protect")
def pdf_protect():
    f = need_file()
    pw = request.form.get("password", "")
    if len(pw) < 4:
        raise ToolError("Password minimal 4 karakter.")
    doc = open_pdf(f)
    data = doc.tobytes(garbage=4, deflate=True, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                       user_pw=pw, owner_pw=pw + "_owner",
                       permissions=pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_COPY | pymupdf.PDF_PERM_ACCESSIBILITY)
    return reply(data, f"{stem_of(f.filename)}_terkunci.pdf")


@bp.post("/pdf/unlock")
def pdf_unlock():
    """Hapus password dari PDF milik sendiri (password wajib diketahui)."""
    f = need_file()
    pw = request.form.get("password", "")
    doc = open_pdf(f, pw)
    return reply(doc.tobytes(garbage=4, deflate=True, encryption=pymupdf.PDF_ENCRYPT_NONE), f"{stem_of(f.filename)}_terbuka.pdf")


@bp.post("/pdf/from-images")
def pdf_from_images():
    """Gabung foto (JPG/PNG/HEIC...) jadi 1 PDF. page=a4|fit."""
    files = need_files()
    a4 = request.form.get("page", "a4") == "a4"
    imgs = []
    for f in files:
        im = open_image(f)
        imgs.append(save_image(im, "jpg", 90))
    if a4:
        layout = img2pdf.get_layout_fun((img2pdf.mm_to_pt(210), img2pdf.mm_to_pt(297)),
                                        fit=img2pdf.FitMode.into, auto_orient=True)
        data = img2pdf.convert(imgs, layout_fun=layout)
    else:
        data = img2pdf.convert(imgs)
    return reply(data, f"{stem_of(files[0].filename)}{'_dkk' if len(files) > 1 else ''}.pdf")


@bp.post("/pdf/to-images")
def pdf_to_images():
    f = need_file()
    fmt = "png" if request.form.get("format") == "png" else "jpg"
    dpi = {"low": 96, "medium": 150, "high": 220}.get(request.form.get("quality", "medium"), 150)
    doc = open_pdf(f)
    return _pdf_to_images(doc, stem_of(f.filename), fmt, dpi)


# ---------------------------------------------------------------- HAPUS BACKGROUND

_rmbg = {"session": None}
_rmbg_lock = threading.Semaphore(1)  # satu per satu agar RAM aman di paket gratis
BG_COLORS = {"white": (255, 255, 255), "black": (0, 0, 0),
             "red": (200, 16, 30), "blue": (16, 92, 196)}  # merah & biru pas foto


def _rmbg_session():
    if _rmbg["session"] is None:
        import onnxruntime as ort
        path = os.path.join(MODEL_DIR, "u2netp.onnx")
        if not os.path.exists(path):
            raise ToolError("Model hapus background belum terpasang di server.")
        so = ort.SessionOptions()
        so.intra_op_num_threads = 2
        so.enable_cpu_mem_arena = False
        so.enable_mem_pattern = False
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        _rmbg["session"] = ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])
    return _rmbg["session"]


def _mask(im: Image.Image) -> Image.Image:
    import numpy as np
    s = _rmbg_session()
    x = np.asarray(im.convert("RGB").resize((320, 320), Image.LANCZOS), dtype=np.float32) / 255.0
    x = (x - (0.485, 0.456, 0.406)) / (0.229, 0.224, 0.225)
    x = x.transpose(2, 0, 1)[None].astype(np.float32)
    m = s.run(None, {s.get_inputs()[0].name: x})[0][0, 0]
    m = (m - m.min()) / (m.max() - m.min() + 1e-8)
    m = np.clip((m - 0.08) / 0.84, 0, 1)  # buang sisa latar tipis, tegaskan tepi
    return Image.fromarray((m * 255).astype("uint8")).resize(im.size, Image.LANCZOS)


@bp.post("/img/rmbg")
def img_rmbg():
    """Hapus latar foto -> PNG. bg=transparent|white|red|blue|black|#hex, crop=1 potong ke objek."""
    f = need_file()
    im = open_image(f).convert("RGB")
    im.thumbnail((2048, 2048), Image.LANCZOS)
    with _rmbg_lock:
        mask = _mask(im)
    bg = request.form.get("bg", "transparent")
    out = im.copy()
    out.putalpha(mask)
    if request.form.get("crop") == "1":
        box = mask.point(lambda v: 255 if v > 24 else 0).getbbox()
        if box:
            pad = int(max(im.size) * 0.03)
            box = (max(0, box[0] - pad), max(0, box[1] - pad), min(im.width, box[2] + pad), min(im.height, box[3] + pad))
            out = out.crop(box)
    if bg != "transparent":
        color = BG_COLORS.get(bg)
        if color is None and re.fullmatch(r"#?[0-9a-fA-F]{6}", bg):
            h = bg.lstrip("#")
            color = tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
        base = Image.new("RGBA", out.size, (*(color or (255, 255, 255)), 255))
        base.alpha_composite(out)
        out = base.convert("RGB")
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return reply(buf.getvalue(), f"{stem_of(f.filename)}_tanpa_bg.png")


# ---------------------------------------------------------------- EDIT PDF

def _hex(c, default=(0, 0, 0)):
    c = str(c or "").lstrip("#")
    if re.fullmatch(r"[0-9a-fA-F]{6}", c):
        return tuple(int(c[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return default


@bp.post("/pdf/edit")
def pdf_edit():
    """
    ops (JSON): daftar objek dengan koordinat 0..1 relatif ke halaman seperti yang terlihat.
      {"type":"text","page":0,"x":..,"y":..,"text":"..","size":12,"color":"#000000","bold":false}
      {"type":"erase","page":0,"x":..,"y":..,"w":..,"h":..}          -> hapus isi (redaksi) + tutup putih
      {"type":"highlight","page":0,"x":..,"y":..,"w":..,"h":..,"color":"#ffd60a"}
      {"type":"ink","page":0,"points":[[x,y],...],"width":0.004,"color":"#ff3b30"}
      {"type":"image","page":0,"x":..,"y":..,"w":..,"h":..,"data":"data:image/png;base64,..."}
    replace (JSON): [{"find":"lama","replace":"baru"}]  -> cari & ganti teks di semua halaman
    """
    import base64
    import json
    f = need_file()
    doc = open_pdf(f)
    try:
        ops = json.loads(request.form.get("ops") or "[]")
        reps = json.loads(request.form.get("replace") or "[]")
    except ValueError as e:
        raise ToolError("Data edit rusak. Coba ulangi.") from e
    if not isinstance(ops, list) or not isinstance(reps, list):
        raise ToolError("Data edit rusak. Coba ulangi.")
    reps = [r for r in reps if isinstance(r, dict) and str(r.get("find", "")).strip()][:20]
    if not ops and not reps:
        raise ToolError("Belum ada perubahan. Tambahkan teks, coretan, atau cari & ganti dulu.")
    if len(ops) > 2000:
        raise ToolError("Terlalu banyak objek.")

    replaced = 0
    by_page = {}
    for op in ops:
        if isinstance(op, dict) and isinstance(op.get("page"), int) and 0 <= op["page"] < len(doc):
            by_page.setdefault(op["page"], []).append(op)

    for pno in range(len(doc)):
        page = doc[pno]
        R = page.rect  # ukuran halaman seperti terlihat (rotasi sudah dihitung)
        D = page.derotation_matrix
        num = lambda v: float(v) if isinstance(v, (int, float)) else 0.0  # noqa: E731

        def pt(x, y):
            return pymupdf.Point(num(x) * R.width, num(y) * R.height) * D

        def rect(o):  # koordinat asli halaman (dipakai menggambar & redaksi)
            a = pt(o.get("x"), o.get("y"))
            b = pt(num(o.get("x")) + num(o.get("w")), num(o.get("y")) + num(o.get("h")))
            return pymupdf.Rect(a, b).normalize()

        page_ops = by_page.get(pno, [])
        later_text = []

        # 1) cari & ganti: catat posisi + gaya teks lama, lalu hapus (redaksi)
        for r in reps:
            find, new = str(r["find"])[:200], str(r.get("replace", ""))[:500]
            for hit in page.search_for(find):
                size, color, origin, bold = 11.0, (0, 0, 0), None, False
                for b in page.get_text("dict", clip=hit).get("blocks", []):
                    for line in b.get("lines", []):
                        for sp in line.get("spans", []):
                            if sp.get("text", "").strip():
                                size = sp["size"]
                                c = sp.get("color", 0)
                                color = ((c >> 16 & 255) / 255, (c >> 8 & 255) / 255, (c & 255) / 255)
                                origin = sp.get("origin")
                                bold = bool(sp.get("flags", 0) & 16) or "bold" in sp.get("font", "").lower()
                                break
                        if origin:
                            break
                    if origin:
                        break
                font = "hebo" if bold else "helv"
                base = pymupdf.Point(hit.x0, origin[1] if origin else hit.y1 - size * 0.22)  # koordinat asli
                page.add_redact_annot(hit, fill=(1, 1, 1))
                if new:
                    # kecilkan sedikit bila teks baru lebih panjang, agar tidak menimpa kata berikutnya
                    w = pymupdf.get_text_length(new, fontname=font, fontsize=size)
                    if w > hit.width * 1.05:
                        size = max(size * 0.7, size * hit.width / w)
                    later_text.append((base, new, size, color, font))
                replaced += 1

        # 2) hapus area (redaksi asli: teks & gambar di bawahnya benar-benar hilang)
        for o in page_ops:
            if o.get("type") == "erase":
                page.add_redact_annot(rect(o), fill=(1, 1, 1))
        if page.first_annot or any(o.get("type") == "erase" for o in page_ops) or later_text:
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_PIXELS, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)

        # 3) teks pengganti
        for base, new, size, color, font in later_text:
            page.insert_text(base, new, fontsize=size, fontname=font, color=color)  # arah sama dengan teks asli

        # 4) objek baru
        for o in page_ops:
            t = o.get("type")
            if t == "highlight":
                page.draw_rect(rect(o), color=None, fill=_hex(o.get("color"), (1, 0.84, 0.04)), fill_opacity=0.35, overlay=True)
            elif t == "ink":
                pts = [pt(p[0], p[1]) for p in (o.get("points") or [])[:5000] if isinstance(p, list) and len(p) == 2]
                if len(pts) >= 2:
                    sh = page.new_shape()
                    sh.draw_polyline(pts)
                    sh.finish(color=_hex(o.get("color")), width=max(0.3, num(o.get("width")) * R.width),
                              lineCap=1, lineJoin=1, closePath=False)
                    sh.commit()
            elif t == "image":
                data = str(o.get("data", ""))
                if "," in data:
                    try:
                        raw = base64.b64decode(data.split(",", 1)[1])
                        page.insert_image(rect(o), stream=raw, keep_proportion=False, rotate=page.rotation)
                    except Exception as e:  # noqa: BLE001
                        raise ToolError("Gambar yang ditempel tidak bisa dibaca.") from e
            elif t == "text":
                txt = str(o.get("text", ""))[:5000]
                if not txt.strip():
                    continue
                size = max(4.0, min(144.0, num(o.get("size")) or 12.0))
                font = "hebo" if o.get("bold") else "helv"
                for i, ln in enumerate(txt.split("\n")):
                    # baseline baris ke-i, dihitung di koordinat terlihat lalu diputar balik
                    base = pymupdf.Point(num(o.get("x")) * R.width, num(o.get("y")) * R.height + size * (1.0 + 1.2 * i)) * D
                    page.insert_text(base, ln, fontsize=size, fontname=font, color=_hex(o.get("color")), rotate=page.rotation)

    resp = reply(pdf_bytes(doc), f"{stem_of(f.filename)}_edit.pdf")
    resp.headers["X-Replaced"] = str(replaced)
    resp.headers["Access-Control-Expose-Headers"] = "X-Replaced, Content-Disposition"
    return resp
