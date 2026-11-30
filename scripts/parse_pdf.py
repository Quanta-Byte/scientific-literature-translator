#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
parse_pdf.py — layout-aware scientific PDF parser.

Parses a PDF into structured, evidence-mapped JSON. Dual engine: PyMuPDF
(preferred) with a Poppler (pdftotext) fallback. Fixes the four rubric goals
of the "文献文档解析" task:

  提得全  complete text (body / captions / footnotes / references; header/footer
          kept separate)
  排得对  correct reading order for multi-column layouts
  拆得清  section hierarchy + table cell structure + formula fidelity
  核得回  every extracted line carries a (page, bbox) locator + block_id

Usage:
    python3 parse_pdf.py INPUT.pdf [OUTPUT.json] [--engine {auto,pymupdf,pdftotext}] [--view DOCUMENT_VIEW.md]

When OUTPUT.json is given, a readable document_view.md is generated in the
same directory by default (override with --view PATH).
"""
import argparse
import html
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict

# Constants and regexes
MATH_HINT = re.compile(
    r"[\u2200-\u22FF\u2202\u2207\u2211\u222B\u221A\u221D\u2260\u2264\u2265"
    r"\u03B1-\u03C9\u0391-\u03A9\u00D7\u00B7\u2192\u21D2\u03A3]"
)
# Section headings: Arabic (1. / 1.1), Roman (I. II. ... VIII.), letters (A. B.)
NUM_HEADING_ARABIC = re.compile(r"^\s*(\d+(?:\.\d+)*)[\.\)\u3001]?\s+(.{1,140})$")
NUM_HEADING_ROMAN = re.compile(r"^\s*(I{1,3}V?|IV|V|VI{0,3}|IX|X{0,3})\.\s+(.{1,140})$")
NUM_HEADING_LETTER = re.compile(r"^\s*([A-Z])\.\s+(.{1,140})$")
KNOWN_HEADING = re.compile(
    r"^(abstract|introduction|background|related\s+work|method(s|ology)?|"
    r"materials\s+and\s+methods|experiment(s|al)?\s+(setup|design|results)?|"
    r"result(s)?|discussion|conclusion(s)?|future\s+work|acknowledg(e)?ments?|"
    r"reference(s)?|bibliography|appendix|supplement(ary)?(\s+materials?)?)$",
    re.IGNORECASE,
)
CAPTION_HINT = re.compile(
    r"^(fig(ure)?\.?|table\.?|scheme\.?|eq(uation)?\.?)\s*(\d+|[IVXLC]+)\b",
    re.IGNORECASE,
)
# Body reference (not a caption): "Fig. 7 illustrates ...", "Table I shows ..."
CAPTION_BODY_REF = re.compile(
    r"^(fig(ure)?\.?|table\.?)\s*(\d+|[IVXLC]+)\s*[,.]?\s+(illustrates?|shows?|depicts?|"
    r"presents?|compares?|details?|provides?|demonstrates?|summarizes?|describes?|"
    r"highlights?|lists?|reports?|delineates?|summarizes?|is|are|was|were)\b",
    re.IGNORECASE,
)
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# Block model
# kind: body | heading | caption | table | figure | figure_text | formula
#       header | footer | watermark | reference | other
_KNOWN_KINDS = {"body", "heading", "caption", "table", "figure", "figure_text",
                "formula", "header", "footer", "watermark", "reference", "footnote", "other"}


def _mk_block(bbox, text, font_size, bold, italic, kind, page, source,
              font_name="", rotation=0, page_width=612.0):
    return {
        "block_id": "",            # filled later (p{page}-b{n})
        "page": page,
        "bbox": [round(float(v), 1) for v in bbox],
        "raw_text": text,
        "normalized_text": "",
        "font_size": round(float(font_size), 1),
        "font_name": font_name,
        "bold": bool(bold),
        "italic": bool(italic),
        "kind": kind if kind in _KNOWN_KINDS else "other",
        "column": None,
        "wide": (bbox[2] - bbox[0]) > 0.6 * page_width,
        "zone": -1,
        "reading_order_index": -1,
        "order": -1,
        "section": None,
        "confidence": "high" if source == "pymupdf" else "medium",
        "source": source,
        "rotation": rotation,
    }


def _norm_text(text):
    """Normalize whitespace + HTML entities; keep a raw copy elsewhere."""
    if text is None:
        return ""
    t = html.unescape(text)
    t = t.replace("\u00ad", "")          # soft hyphen
    t = CONTROL_CHARS.sub("", t)
    return " ".join(t.split())


# Engine selection + error handling
def _try_pymupdf():
    try:
        import pymupdf  # noqa: F401
        return pymupdf
    except ImportError:
        pass
    try:
        import fitz  # noqa: F401
        return fitz
    except ImportError:
        return None


def _run(cmd, timeout=120):
    """Capture bytes: Windows tools may mix UTF-8 XML and local timezone text."""
    import locale
    def decode(data):
        for enc in ('utf-8-sig', locale.getpreferredencoding(False), 'mbcs' if os.name == 'nt' else 'latin-1'):
            try: return data.decode(enc)
            except (UnicodeDecodeError, LookupError): pass
        return data.decode('utf-8', errors='replace')
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return p.returncode, decode(p.stdout), decode(p.stderr)
    except FileNotFoundError:
        return -127, '', 'command not found: %s' % cmd[0]
    except subprocess.TimeoutExpired:
        return -999, '', 'timeout after %ss: %s' % (timeout, cmd[0])
    except Exception as exc:
        return -1, '', str(exc)


def _pdfinfo(pdf_path):
    rc, out, err = _run(["pdfinfo", pdf_path], timeout=60)
    info = {"ok": rc == 0, "rc": rc, "stderr": err.strip()}
    if rc == 0:
        m = re.search(r"Pages:\s+(\d+)", out)
        info["pages"] = int(m.group(1)) if m else 0
        m2 = re.search(r"Page size:\s+([\d.]+)\s*x\s*([\d.]+)\s*pts", out)
        info["width"] = float(m2.group(1)) if m2 else 612.0
        info["height"] = float(m2.group(2)) if m2 else 792.0
        info["encrypted"] = bool(re.search(r"Encrypted:\s+yes", out, re.I))
    return info


# Line extraction: PyMuPDF
def _lines_from_pymupdf(page, page_index, page_width):
    lines = []
    raw = page.get_text("dict")
    for b in raw.get("blocks", []):
        if b.get("type") == 1:  # image block handled separately
            continue
        for ln in b.get("lines", []):
            spans = ln.get("spans", [])
            if not spans:
                continue
            text = "".join(s.get("text", "") for s in spans)
            if not text.strip():
                continue
            bbox = [float(v) for v in ln["bbox"]]
            font_size = max((s.get("size", 0.0) for s in spans), default=0.0)
            # dominant font by span text length (a line may start with a math
            # variable but be prose otherwise)
            _fc = Counter()
            for s in spans:
                _fc[s.get("font", "") or ""] += len(s.get("text", "") or "")
            font_name = _fc.most_common(1)[0][0] if _fc else ""
            flags = spans[0].get("flags", 0)
            bold = bool(flags & 16) or "bold" in font_name.lower()
            italic = bool(flags & 2) or "ital" in font_name.lower()
            blk = _mk_block(bbox, text, font_size, bold, italic, "body",
                            page_index + 1, "pymupdf", font_name=font_name,
                            rotation=getattr(page, "rotation", 0),
                            page_width=page_width)
            blk["spans"] = [{"text": sp.get("text", ""), "bbox": list(sp["bbox"]),
                             "font": sp.get("font", ""), "size": sp.get("size"),
                             "flags": sp.get("flags", 0)} for sp in spans]
            blk["words"] = []
            lines.append(blk)
    for word in page.get_text("words"):
        candidates = [b for b in lines if b["bbox"][0]-1 <= (word[0]+word[2])/2 <= b["bbox"][2]+1
                      and b["bbox"][1]-1 <= (word[1]+word[3])/2 <= b["bbox"][3]+1]
        if candidates:
            best = min(candidates, key=lambda b: (b["bbox"][2]-b["bbox"][0])*(b["bbox"][3]-b["bbox"][1]))
            best["words"].append(list(word[:5]))
    return lines


def _image_blocks_from_pymupdf(page, page_index, page_width):
    """Raster image placements, deduplicated by (xref, rect)."""
    out = []
    seen = set()
    try:
        for img in page.get_images(full=True):
            xref = img[0]
            for rect in page.get_image_rects(xref):
                key = (xref, round(rect.x0, 1), round(rect.y0, 1),
                       round(rect.x1, 1), round(rect.y1, 1))
                if key in seen:
                    continue
                seen.add(key)
                out.append(_mk_block(
                    [rect.x0, rect.y0, rect.x1, rect.y1], "", 0.0, False, False,
                    "figure", page_index + 1, "pymupdf", page_width=page_width))
    except Exception:
        pass
    return out


# Line extraction: Poppler
def _parse_bbox_layout_xml(xml_text, page_index, page_width, page_height):
    lines=[]
    pm=re.search(r'<page[^>]*width="([\d.]+)"[^>]*height="([\d.]+)"',xml_text)
    if pm:page_width,page_height=map(float,pm.groups())
    for lm in re.finditer(r'<line[^>]*xMin="([\d.]+)"[^>]*yMin="([\d.]+)"[^>]*xMax="([\d.]+)"[^>]*yMax="([\d.]+)">(.*?)</line>',xml_text,re.S):
        bb=list(map(float,lm.groups()[:4]));ws=[]
        for wm in re.finditer(r'<word[^>]*xMin="([\d.]+)"[^>]*yMin="([\d.]+)"[^>]*xMax="([\d.]+)"[^>]*yMax="([\d.]+)">(.*?)</word>',lm.group(5),re.S):
            ws.append([*map(float,wm.groups()[:4]),html.unescape(wm.group(5))])
        text=' '.join(w[4] for w in ws)
        if not text.strip():continue
        heights=sorted(w[3]-w[1] for w in ws);fs=heights[len(heights)//2]*1.1 if heights else 0
        b=_mk_block(bb,text,fs,False,False,'body',page_index+1,'pdftotext',page_width=page_width)
        b['words']=ws;b['spans']=[];lines.append(b)
    return lines,page_width,page_height


def _parse_bbox_words(xml_text, page_index, page_width):
    """Fallback: parse ``pdftotext -bbox`` word stream into lines."""
    words = []
    for m in re.finditer(
        r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>',
        xml_text, re.S,
    ):
        words.append([float(m.group(1)), float(m.group(2)), float(m.group(3)),
                      float(m.group(4)), html.unescape(m.group(5))])
    if not words:
        return [], page_width
    # group by y-overlap into lines, then split at column gutters
    words.sort(key=lambda w: (w[1], w[0]))
    bands = []
    for w in words:
        placed = False
        for bd in bands:
            y_overlap = min(bd["y1"], w[3]) - max(bd["y0"], w[1])
            if y_overlap > 0.4 * min(w[3] - w[1], bd["y1"] - bd["y0"]):
                bd["ws"].append(w)
                bd["y0"] = min(bd["y0"], w[1]); bd["y1"] = max(bd["y1"], w[3])
                placed = True
                break
        if not placed:
            bands.append({"y0": w[1], "y1": w[3], "ws": [w]})
    # dynamic intra-band gap threshold: median word gap
    all_gaps = []
    for bd in bands:
        ws = sorted(bd["ws"], key=lambda w: w[0])
        for a, b in zip(ws, ws[1:]):
            all_gaps.append(b[0] - a[2])
    med_gap = sorted(all_gaps)[len(all_gaps) // 2] if all_gaps else 4.0
    gutter_thresh = max(0.06 * page_width, med_gap * 3.5)
    lines = []
    for bd in bands:
        ws = sorted(bd["ws"], key=lambda w: w[0])
        cur = [ws[0]]
        for w in ws[1:]:
            gap = w[0] - cur[-1][2]
            if gap > gutter_thresh:
                lines.append(cur); cur = [w]
            else:
                cur.append(w)
        lines.append(cur)
    out = []
    for ln in lines:
        x0 = min(w[0] for w in ln); x1 = max(w[2] for w in ln)
        y0 = min(w[1] for w in ln); y1 = max(w[3] for w in ln)
        text = " ".join(w[4] for w in sorted(ln, key=lambda w: w[0]))
        out.append(_mk_block([x0, y0, x1, y1], text, 0.0, False, False,
                             "body", page_index + 1, "pdftotext",
                             page_width=page_width))
    return out, page_width


def _lines_from_pdftotext(pdf_path, page_index, page_width, page_height):
    rc, out, err = _run([
        "pdftotext", "-bbox-layout", "-f", str(page_index + 1), "-l", str(page_index + 1),
        pdf_path, "-"], timeout=120)
    if rc == 0 and "<line" in out:
        lines, pw, ph = _parse_bbox_layout_xml(out, page_index, page_width, page_height)
        return lines, pw, ph
    rc, out, err = _run([
        "pdftotext", "-bbox", "-f", str(page_index + 1), "-l", str(page_index + 1),
        pdf_path, "-"], timeout=120)
    if rc == 0:
        lines, pw = _parse_bbox_words(out, page_index, page_width)
        return lines, pw, page_height
    return [], page_width, page_height


# Optional OCR fallback for pages without a text layer
def _png_size(path):
    """Read PNG pixel size from the IHDR header (no imaging dependency)."""
    try:
        with open(path, "rb") as f:
            data = f.read(33)
    except OSError:
        return None
    if data[:8] != b"\x89PNG\r\n\x1a\n" or len(data) < 24:
        return None
    return struct.unpack(">II", data[16:24])


def _tesseract_langs():
    """Return 'chi_sim+eng' / 'eng' / None from `tesseract --list-langs`."""
    rc, out, _ = _run(["tesseract", "--list-langs"], timeout=60)
    if rc != 0:
        return None
    langs = {ln.strip() for ln in out.splitlines() if re.match(r"^[A-Za-z_]+$", ln.strip())}
    if "chi_sim" in langs:
        return "chi_sim+eng" if "eng" in langs else "chi_sim"
    if "eng" in langs:
        return "eng"
    return None


def _ocr_page_lines(pdf_path, page_index, pw, ph, doc, mod):
    """Render the page at 300 DPI and run tesseract; return (blocks, lang).

    Only called for pages whose text layer is empty. TSV word lines are
    grouped into text lines and mapped back to PDF points (top-left origin).
    Blocks are marked source='ocr', confidence='low'.
    """
    lang = _tesseract_langs()
    if not lang:
        return [], None
    tmpdir = tempfile.mkdtemp(prefix="pdfparse_ocr_")
    img = os.path.join(tmpdir, "page_%d.png" % (page_index + 1))
    scale = 300.0 / 72.0
    try:
        if doc is not None:
            doc[page_index].get_pixmap(matrix=mod.Matrix(scale, scale)).save(img)
        else:
            # -singlefile keeps the exact output name (page_%d.png) instead of
            # appending a -1 page suffix; same convention as formula previews.
            rc, _, err = _run(["pdftoppm", "-singlefile", "-f", str(page_index + 1),
                               "-l", str(page_index + 1), "-r", "300", "-png",
                               pdf_path, img[:-4]], timeout=180)
            if rc:
                return [], lang
        size = _png_size(img)
        if not size:
            return [], lang
        rc, out, _ = _run(["tesseract", img, "stdout", "-l", lang, "tsv"],
                          timeout=300)
        if rc != 0 or not out.strip():
            return [], lang
    finally:
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
        except OSError:
            pass
    img_w, img_h = size
    sx = pw / img_w if img_w else 1.0
    sy = ph / img_h if img_h else 1.0
    rows = {}
    for ln in out.splitlines():
        parts = ln.split("\t")
        if len(parts) != 12 or not parts[0].isdigit():
            continue
        level = parts[0]
        if level != "5" or not parts[11].strip():
            continue
        try:
            left, top, wpx, hpx = (float(parts[6]), float(parts[7]),
                                   float(parts[8]), float(parts[9]))
        except ValueError:
            continue
        x0, y0, x1, y1 = left, top, left + wpx, top + hpx
        key = (parts[1], parts[2], parts[3], parts[4])
        entry = rows.setdefault(key, {"words": [], "bbox": [x0, y0, x1, y1]})
        entry["words"].append((x0, parts[11]))
        b = entry["bbox"]
        b[0] = min(b[0], x0); b[1] = min(b[1], y0)
        b[2] = max(b[2], x1); b[3] = max(b[3], y1)
    blocks = []
    for entry in sorted(rows.values(), key=lambda e: (e["bbox"][1], e["bbox"][0])):
        entry["words"].sort(key=lambda w: w[0])
        text = " ".join(w[1] for w in entry["words"]).strip()
        if not text:
            continue
        b = entry["bbox"]
        heights = [b[3] - b[1]]
        blk = _mk_block([b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy], text,
                        max(6.0, min(heights) * sy * 0.8), False, False, "body",
                        page_index + 1, "ocr", page_width=pw)
        blk["confidence"] = "low"
        blocks.append(blk)
    return blocks, lang


# Column detection + reading order


def _mode_rounded(vals):
    """Most common font size, rounded to 0.5 — robust to a few large titles
    or a page of small references."""
    vals = [round(v * 2) / 2 for v in vals if v and v > 0]
    if not vals:
        return 0.0
    return Counter(vals).most_common(1)[0][0]


def _flatten_sections(secs):
    out = []
    def walk(ss):
        for s in ss:
            out.append(s)
            walk(s.get("children", []))
    walk(secs)
    return out


def _assign_sections(blocks, sections):
    flat = sorted(_flatten_sections(sections), key=lambda s: (s["page"], s["order"]))
    if not flat:
        return
    for b in blocks:
        if b["kind"] in ("heading", "header", "footer", "figure", "watermark"):
            continue
        best = None
        for s in flat:
            if (s["page"], s["order"]) <= (b["page"], b["order"]):
                best = s
            else:
                break
        if best is not None:
            b["section"] = (best["number"] + " " + best["title"]).strip() if best["number"] else best["title"]


# Figures
def _merge_logical_figures(figures, gap=18.0):
    """Merge figure bboxes into logical figures per page using containment +
    proximity. IoU alone would leave internal patches un-merged."""
    by_page = defaultdict(list)
    for f in figures:
        by_page[f["page"]].append(f)
    out = []
    for _pg, figs in by_page.items():
        figs = sorted(figs, key=lambda f: -((f["bbox"][2] - f["bbox"][0]) * (f["bbox"][3] - f["bbox"][1])))
        groups = []
        for f in figs:
            b = f["bbox"]
            placed = False
            for g in groups:
                gb = g["bbox"]
                contained = (b[0] >= gb[0] - 1 and b[1] >= gb[1] - 1
                             and b[2] <= gb[2] + 1 and b[3] <= gb[3] + 1)
                x_gap = y_gap = 0.0
                if not contained:
                    x_overlap = min(gb[2], b[2]) - max(gb[0], b[0])
                    y_overlap = min(gb[3], b[3]) - max(gb[1], b[1])
                    x_gap = 0 if x_overlap > 0 else (b[0] - gb[2] if b[0] >= gb[2] else gb[0] - b[2])
                    y_gap = 0 if y_overlap > 0 else (b[1] - gb[3] if b[1] >= gb[3] else gb[1] - b[3])
                if contained or (x_gap <= gap and y_gap <= gap):
                    g["bbox"] = [min(gb[0], b[0]), min(gb[1], b[1]),
                                 max(gb[2], b[2]), max(gb[3], b[3])]
                    g["evidence_ids"] = g.get("evidence_ids", []) + f.get("evidence_ids", [])
                    placed = True
                    break
            if not placed:
                groups.append({"page": f["page"], "bbox": list(b), "block_id": f["block_id"],
                               "evidence_ids": list(f.get("evidence_ids", []))})
        for g in groups:
            out.append({"page": g["page"], "bbox": g["bbox"], "block_id": g["block_id"],
                        "evidence_ids": g["evidence_ids"]})
    out.sort(key=lambda g: (g["page"], g["bbox"][1], g["bbox"][0]))
    return out


def _iou(a, b):
    x0 = max(a[0], b[0]); y0 = max(a[1], b[1])
    x1 = min(a[2], b[2]); y1 = min(a[3], b[3])
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    area_a = max(0, a[2] - a[0]) * max(0, a[3] - a[1])
    area_b = max(0, b[2] - b[0]) * max(0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _detect_vector_figures(page, page_index, blocks, page_width):
    """Vector figures: cluster drawing rects by spatial proximity, keep only
    large regions that do not coincide with text/table grids."""
    out = []
    try:
        drawings = page.get_drawings()
    except Exception:
        return out
    if not drawings:
        return out
    rects = []
    for d in drawings:
        if not d.get("rect"):
            continue
        # skip only LARGE near-white fill-only rects (PDF whiteout / background
        # fills spanning a whole figure region, e.g. [75,39,543,302]); small
        # white chart elements (legend boxes, axis labels) are kept
        fill = d.get("fill")
        if fill is not None and d.get("type") == "f" and all(c >= 0.98 for c in fill):
            w = d["rect"][2] - d["rect"][0]
            h = d["rect"][3] - d["rect"][1]
            if w > 150 and h > 150:
                continue
        rects.append(list(d["rect"]))
    if not rects:
        return out
    # pre-filter tiny fragments to bound O(N^2) clustering on complex figures
    if len(rects) > 3000:
        rects = [r for r in rects
                 if (r[2] - r[0]) > 1.0 or (r[3] - r[1]) > 1.0]
    if len(rects) > 20000:
        rects = rects[:20000]
    rects.sort(key=lambda r: r[0])  # sort by x0 for early break
    # union-find over expanded rects (margin 8pt) so nearby strokes merge
    margin = 8.0
    parent = list(range(len(rects)))
    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    def union(i, j):
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            if rects[j][0] - margin > rects[i][2]:
                break  # x-sorted: no later rect can overlap rects[i]
            a, b = rects[i], rects[j]
            if (a[1] - margin <= b[3] and b[1] - margin <= a[3]):
                union(i, j)
    groups = defaultdict(list)
    for i in range(len(rects)):
        groups[find(i)].append(rects[i])
    for _g, rs in groups.items():
        c = [min(r[0] for r in rs), min(r[1] for r in rs),
             max(r[2] for r in rs), max(r[3] for r in rs)]
        w = c[2] - c[0]; h = c[3] - c[1]
        if w > 40 and h > 30 and w * h > 6000:
            overlaps_text = any(
                b["raw_text"].strip() and _iou(c, b["bbox"]) > 0.5 for b in blocks)
            if overlaps_text:
                continue
            out.append(_mk_block(c, "", 0.0, False, False, "figure",
                                 page_index + 1, "pymupdf", page_width=page_width))
    return out


_ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7,
          "VIII": 8, "IX": 9, "X": 10, "XI": 11, "XII": 12, "XIII": 13}


# Formulas


# Paragraph text
def _paragraph_text(blocks):
    paras = []
    cur = []
    for b in blocks:
        if b["kind"] in ("header", "footer", "watermark", "figure", "figure_text",
                         "table", "reference", "footnote", "algorithm"):
            continue
        t = b["raw_text"].strip()
        if not t:
            continue
        if b["kind"] == "heading":
            if cur:
                paras.append(cur); cur = []
            paras.append([b])
            continue
        if cur:
            prev = cur[-1]
            gap = b["bbox"][1] - prev["bbox"][3]
            same_zone = b["zone"] == prev["zone"] and b["column"] == prev["column"]
            if same_zone and gap <= max(6.0, prev["font_size"] * 1.6) and b["kind"] != "caption":
                cur.append(b)
                continue
            paras.append(cur); cur = [b]
        else:
            cur = [b]
    if cur:
        paras.append(cur)
    out = []
    for p in paras:
        parts = []
        for b in p:
            t = _norm_text(b["raw_text"])
            if not t:
                continue
            if parts and parts[-1].endswith("-") and re.match(r"^[a-z]", t):
                # English hyphenation at line break: de-hyphenate for reading text
                # (evidence[].text keeps the original word for verbatim traceability)
                parts[-1] = parts[-1][:-1] + t
            else:
                parts.append(t)
        out.append(" ".join(parts))
    return "\n\n".join(out)


# Metadata / references / footnotes


# Main
def parse_pdf(pdf_path, out_path=None, engine='auto', view_path=None):
    import layout as L
    warnings=[];review_notes=[];pdf_path=os.path.abspath(pdf_path)
    if out_path:os.makedirs(os.path.dirname(os.path.abspath(out_path)),exist_ok=True)
    if not os.path.isfile(pdf_path):return _failed_result(pdf_path,'input file not found',out_path,'file_not_found',warnings)
    mod=_try_pymupdf() if engine!='pdftotext' else None
    if engine=='pymupdf' and mod is None:return _failed_result(pdf_path,'pymupdf requested but unavailable',out_path,'dependency_missing',warnings)
    doc=None
    if mod is not None:
        try:doc=mod.open(pdf_path)
        except Exception as exc:
            if engine=='pymupdf':return _failed_result(pdf_path,str(exc),out_path,'pdf_read_error',warnings)
            warnings.append('pymupdf open failed; fallback to pdftotext: '+str(exc))
    source='pymupdf' if doc is not None else 'pdftotext'
    if engine=='auto' and mod is None:warnings.append('pymupdf unavailable; auto selected pdftotext fallback')
    if doc is not None:
        if doc.needs_pass:
            doc.authenticate('')
            if doc.needs_pass:return _failed_result(pdf_path,'password_required',out_path,'password_required',warnings)
        n_pages=len(doc);page_meta=[(p.rect.width,p.rect.height,p.rotation) for p in doc]
    else:
        absent=[t for t in ['pdfinfo','pdftotext'] if not shutil.which(t)]
        if absent:return _failed_result(pdf_path,'missing tools: '+','.join(absent),out_path,'dependency_missing',warnings)
        info=_pdfinfo(pdf_path)
        if not info['ok']:return _failed_result(pdf_path,info.get('stderr','pdfinfo failed'),out_path,'password_required' if re.search('password',info.get('stderr',''),re.I) else 'pdf_read_error',warnings)
        n_pages=info.get('pages',0);page_meta=[(info.get('width',612),info.get('height',792),0)]*n_pages
    all_blocks=[];ocr_used=False;ocr_needed=False
    for i,(pw,ph,rot) in enumerate(page_meta):
        try:
            if doc is not None:
                blocks=_lines_from_pymupdf(doc[i],i,pw)
                blocks+=_image_blocks_from_pymupdf(doc[i],i,pw)
                blocks+=_detect_vector_figures(doc[i],i,blocks,pw)
            else:
                blocks,pw,ph=_lines_from_pdftotext(pdf_path,i,pw,ph);page_meta[i]=(pw,ph,rot)
            for n,b in enumerate(blocks):b['block_id']='p%d-b%d'%(i+1,n+1)
            if not any(b['raw_text'].strip() for b in blocks):
                # Scanned page without a text layer: optional tesseract OCR,
                # otherwise an honest needs_ocr gap (never guessed text).
                ocr_blocks,ocr_lang=_ocr_page_lines(pdf_path,i,pw,ph,doc,mod)
                if ocr_blocks:
                    blocks+=ocr_blocks
                    for n,b in enumerate(blocks):b['block_id']='p%d-b%d'%(i+1,n+1)
                    ocr_used=True
                    warnings.append('p%d: no text layer; OCR via tesseract (lang=%s); confidence=low'%(i+1,ocr_lang))
                else:
                    ocr_needed=True
                    if shutil.which('tesseract'):
                        warnings.append('p%d: needs_ocr; no text layer and tesseract produced no lines'%(i+1))
                    else:
                        warnings.append('p%d: needs_ocr; no text layer and tesseract unavailable'%(i+1))
        except Exception as exc:
            blocks=[];warnings.append('p%d: parse_failed: %s'%(i+1,exc))
        all_blocks.append(blocks)
    body_font=_mode_rounded([b['font_size'] for bs in all_blocks for b in bs if b['font_size']>0 and len(b['raw_text'])>30])
    L.headers_footers(all_blocks,page_meta)
    tables_out=[];caps=[];pages_out=[];algorithms_out=[]
    for i,blocks in enumerate(all_blocks):
        pw,ph,_=page_meta[i]
        page_caps=L.captions(blocks);caps+=page_caps
        tabs=L.tables(doc[i] if doc is not None else None,blocks,page_caps,warnings) if blocks else []
        tables_out+=tabs
        # Suppress table rules as figure candidates; do not erase body text in
        # overlarge image boxes (covers, page scans, or complex diagrams).
        images=[b for b in blocks if b['kind']=='figure' and not any(L.inside(b,t['bbox']) and (b['bbox'][2]-b['bbox'][0])*(b['bbox'][3]-b['bbox'][1])<1.6*(t['bbox'][2]-t['bbox'][0])*(t['bbox'][3]-t['bbox'][1]) for t in tabs)]
        for b in blocks:
            if b['kind']!='body' or len(b['raw_text'])>65 or b['bbox'][2]-b['bbox'][0]>.48*pw:continue
            if any(L.inside(b,[f['bbox'][0]-22,f['bbox'][1]-12,f['bbox'][2]+4,f['bbox'][3]+4]) and (f['bbox'][2]-f['bbox'][0])*(f['bbox'][3]-f['bbox'][1])<.85*pw*ph for f in images):b['kind']='figure_text'
        ordered,cols=L.order_page(blocks,pw,ph);all_blocks[i]=ordered
        pages_out.append({'page':i+1,'width':pw,'height':ph,'columns':cols,'blocks':ordered})
    flat=[b for bs in all_blocks for b in bs]
    tables_out=L.merge_continued_tables(tables_out,page_meta,flat)
    L.headings(all_blocks,body_font)
    for index,b in enumerate(flat):b['reading_order_index']=index
    references=L.references(flat)
    footnotes=L.footnotes(flat,body_font,page_meta)
    algorithms_out=L.algorithms(flat)
    formulas_out=L.formulas(flat)
    sections=L.sections(flat);_assign_sections(flat,sections)
    metadata=L.metadata(flat,body_font)
    figures_out=[]
    if doc is not None:
        for i,bs in enumerate(all_blocks):
            candidates=[b for b in bs if b['kind']=='figure' and b['bbox'][3]>.08*page_meta[i][1] and not any(L.inside(b,t['bbox']) for t in tables_out if t['page']==i+1)]
            rawfigs=_merge_logical_figures([{'page':i+1,'bbox':b['bbox'],'block_id':b['block_id'],'evidence_ids':[b['block_id']]} for b in candidates])
            grouped={};unmatched=[]
            for f in rawfigs:
                options=[]
                for c in caps:
                    if c['type']!='figure' or c['page']!=f['page']:continue
                    ov=L.overlap_x(c['bbox'],f['bbox'])/max(1,min(c['bbox'][2]-c['bbox'][0],f['bbox'][2]-f['bbox'][0]))
                    gap=c['bbox'][1]-f['bbox'][3]
                    if ov>.4 and (-40<=gap<=90 or L.inside(c,f['bbox'])):options.append((abs(gap),c))
                if options:
                    c=min(options,key=lambda x:x[0])[1];grouped.setdefault(c['caption_id'],{'cap':c,'figs':[]})['figs'].append(f)
                else:unmatched.append(f)
            # Multi-panel figures are often split into several image/vector
            # fragments (stacked sub-plots or adjacent panels). Absorb an
            # unmatched fragment into a matched caption group when it sits
            # above that caption and horizontally aligns with the caption or
            # the group's already-matched bbox. The x-overlap requirement keeps
            # two neighbouring columns from merging into one figure.
            for f in list(unmatched):
                best=None;best_score=None
                for g in grouped.values():
                    c=g['cap']
                    if c['page']!=f['page']:continue
                    if f['bbox'][3]>c['bbox'][1]+24:continue
                    gb=L.union([x['bbox'] for x in g['figs']])
                    x_ov_cap=L.overlap_x(c['bbox'],f['bbox'])
                    x_ov_grp=L.overlap_x(gb,f['bbox'])
                    xgap=0.0
                    if x_ov_grp<=0:
                        xgap=min(abs(f['bbox'][2]-gb[0]),abs(f['bbox'][0]-gb[2]))
                    if not (x_ov_cap>0 or x_ov_grp>0 or xgap<=12):continue
                    vgap=c['bbox'][1]-f['bbox'][3]
                    score=abs(vgap)+xgap
                    if best_score is None or score<best_score:
                        best_score=score;best=g
                if best is not None:
                    best['figs'].append(f);unmatched.remove(f)
            for group in grouped.values():
                c=group['cap'];fs=group['figs']
                figures_out.append({'figure_id':'figure-'+c['caption_id'],'page':i+1,'bbox':L.union([f['bbox'] for f in fs]),'caption':c['text'],'caption_bbox':c['bbox'],'number':c['number'],'evidence_ids':list(dict.fromkeys([x for f in fs for x in f['evidence_ids']]+c['evidence_ids'])),'bbox_source':'pymupdf','confidence':'medium'})
            for f in unmatched:
                f.update(figure_id='figure-p%d-%d'%(i+1,len(figures_out)+1),caption=None,caption_bbox=None,bbox_source='pymupdf',confidence='low')
                figures_out.append(f);warnings.append('p%d: figure boundary has no matched caption'%f['page'])
    # Image previews are evidence artifacts, never guessed equations or text.
    preview_dir=os.path.splitext(os.path.abspath(out_path))[0]+'_previews' if out_path else None
    if preview_dir:
        os.makedirs(preview_dir,exist_ok=True)
        for obj in formulas_out+algorithms_out:
            try:
                preview=os.path.join(preview_dir,obj.get('formula_id',obj.get('algorithm_id'))+'.png')
                if doc is not None:
                    clip=mod.Rect(obj['bbox'])+(-3,-3,3,3)
                    doc[obj['page']-1].get_pixmap(matrix=mod.Matrix(2,2),clip=clip).save(preview)
                elif shutil.which('pdftoppm'):
                    x0,y0,x1,y1=obj['bbox'];scale=2
                    cmd=['pdftoppm','-f',str(obj['page']),'-l',str(obj['page']),'-singlefile','-r','144','-x',str(max(0,int((x0-3)*scale))),'-y',str(max(0,int((y0-3)*scale))),'-W',str(int((x1-x0+6)*scale)),'-H',str(int((y1-y0+6)*scale)),'-png',pdf_path,preview[:-4]]
                    rc,_,err=_run(cmd,60)
                    if rc:raise RuntimeError(err)
                else:raise RuntimeError('pdftoppm unavailable')
                if not os.path.isfile(preview):raise RuntimeError('preview not produced')
                obj['preview']=preview
            except Exception as exc:warnings.append('p%d: preview unavailable: %s'%(obj['page'],exc))
    warnings,review_notes=L.quality(flat,caps,references,metadata,tables_out,formulas_out,algorithms_out,source,warnings)
    evidence=[{'page':b['page'],'bbox':b['bbox'],'block_id':b['block_id'],'source':b['source'],'kind':b['kind'],'text':b['raw_text'],'section':b.get('section'),'confidence':b['confidence']} for b in flat]
    # Internal matching annotations do not belong in the public page blocks.
    for b in flat:b.pop('_heading',None)
    # Compact pages: per-page metadata only. Every line's text and
    # (page, bbox, block_id) locator lives in evidence[]; blocks keep their
    # internal words/spans out of the public JSON.
    slim_pages=[{'page':p['page'],'width':p['width'],'height':p['height'],'columns':p['columns'],'block_count':len(p['blocks'])} for p in pages_out]
    cap_ocr='supported_tesseract' if ocr_used else ('needs_ocr' if ocr_needed else 'unsupported')
    result={'pdf':os.path.basename(pdf_path),'pdf_path':pdf_path,'engine':source,'num_pages':n_pages,'status':'failed' if not n_pages else 'partial' if warnings else 'success','warnings':warnings,'review_notes':review_notes,'pages':slim_pages,'reading_order_text':_paragraph_text(flat),'sections':sections,'tables':tables_out,'captions':caps,'figures':figures_out,'algorithms':algorithms_out,'formulas':formulas_out,'metadata':metadata,'references':references,'footnotes':footnotes,'capabilities':{'ocr':cap_ocr,'formula_latex':'unsupported','figure_bbox':'supported' if doc is not None else 'unsupported'},'evidence':evidence}
    if doc is not None:doc.close()
    if view_path:
        try:
            _render_document_view(result,flat,view_path)
        except Exception as exc:
            result['warnings'].append('document_view generation failed: %s'%exc)
            if result['status']=='success':result['status']='partial'
    if out_path:
        with open(out_path,'w',encoding='utf-8') as f:
            json.dump(result,f,ensure_ascii=False,separators=(',',':'))
    return result


def _render_document_view(result, flat, view_path):
    """Render a readable document_view.md for fast agent reading.

    Contains metadata, the section tree, reading-order body text with
    [pX-bY] block anchors, every table as Markdown, figure captions,
    formulas/algorithms (numbers, text, preview paths), footnotes and
    references. The agent can cite block_ids directly without re-parsing the
    full JSON.
    """
    lines = []

    def add(s=""):
        lines.append(s)

    meta = result.get("metadata") or {}
    cap = result.get("capabilities") or {}
    add("# Document view: %s" % result.get("pdf", ""))
    add()
    add("- engine: %s | pages: %s | status: %s" % (
        result.get("engine"), result.get("num_pages"), result.get("status")))
    add("- capabilities: ocr=%s, formula_latex=%s, figure_bbox=%s" % (
        cap.get("ocr"), cap.get("formula_latex"), cap.get("figure_bbox")))
    if result.get("warnings"):
        add("- warnings: %d (listed at the end)" % len(result["warnings"]))
    if result.get("review_notes"):
        add("- review_notes: %d (formula/algorithm visual verification suggested)"
            % len(result["review_notes"]))
    add()
    add("## Metadata")
    for key, label in (("title", "title"), ("authors", "authors"),
                       ("affiliations", "affiliations")):
        v = meta.get(key)
        if v:
            add("- %s: %s" % (label, str(v)[:400]))
    if meta.get("abstract"):
        add()
        add("### Abstract")
        add(str(meta["abstract"])[:2000])
        add()
    add()
    add("## Sections")

    def tree(ss, depth):
        for s in ss:
            num = s.get("number") or ""
            title = s.get("title") or ""
            add("%s- %s [%s]" % ("  " * depth,
                                 ((num + " ") if num else "") + title,
                                 s.get("block_id", "")))
            tree(s.get("children", []), depth + 1)
    tree(result.get("sections", []), 0)
    add()
    add("## Body (reading order, with locators)")
    by_page = defaultdict(list)
    for b in flat:
        by_page[b["page"]].append(b)
    for page in sorted(by_page):
        add("### Page %d" % page)
        para = []
        anchor = None

        def flush():
            nonlocal para, anchor
            if para:
                add(" ".join(para)[:3000])
                if anchor:
                    add("> %s" % anchor)
                add()
                para.clear()
                anchor = None

        for b in by_page[page]:
            k = b["kind"]
            t = b["raw_text"].strip()
            if k in ("header", "footer", "watermark", "figure", "figure_text",
                     "table", "caption", "reference", "footnote"):
                continue
            if k == "heading":
                flush()
                add("#### %s [%s]" % (t, b["block_id"]))
                continue
            if k in ("formula", "algorithm"):
                flush()
                add("```text")
                add(t[:800])
                add("```")
                add("> %s (detail in the Formulas/Algorithms section)" % b["block_id"])
                continue
            if not t:
                continue
            if not para:
                anchor = b["block_id"]
            para.append(t)
        flush()
    add("## Tables")
    for t in result.get("tables", []):
        pages = t.get("pages", [t.get("page")])
        add("### Table %s [page %s]" % (
            t.get("number") or t.get("table_id", ""),
            ", ".join(str(p) for p in pages if p)))
        if t.get("caption"):
            add("*%s*" % t["caption"])
        add(t.get("markdown", ""))
        ids = t.get("evidence_ids", [])
        add("- evidence_ids: %s" % ", ".join(ids[:20]) +
            (" ..." if len(ids) > 20 else ""))
        if t.get("continued"):
            add("- continued table merged across pages %s" %
                ", ".join(str(p) for p in pages))
        add()
    add("## Figures")
    for f in result.get("figures", []):
        cap_text = f.get("caption") or ""
        add("- %s p%d bbox=%s %s" % (f.get("figure_id", ""), f.get("page"),
                                     f.get("bbox"), ("(" + cap_text[:120] + ")")
                                     if cap_text else "(no caption)"))
    add()
    add("## Formulas")
    for f in result.get("formulas", []):
        add("### %s (number=%s) [p%d]" % (f.get("formula_id", ""),
                                          f.get("number"), f.get("page")))
        add("```text")
        add(str(f.get("raw_text", ""))[:1200])
        add("```")
        add("- preview: %s | status: %s" % (f.get("preview") or "n/a",
                                           f.get("status")))
    add()
    add("## Algorithms")
    for a in result.get("algorithms", []):
        add("### %s (number=%s) [p%d]" % (a.get("algorithm_id", ""),
                                          a.get("number"), a.get("page")))
        add("```text")
        add(str(a.get("raw_text", ""))[:1200])
        add("```")
        add("- preview: %s | status: %s" % (a.get("preview") or "n/a",
                                           a.get("status")))
    add()
    add("## Footnotes")
    for fn in result.get("footnotes", []):
        add("- [p%d] %s (%s)" % (fn.get("page"), str(fn.get("text", ""))[:300],
                                 ", ".join(fn.get("evidence_ids", [])[:6])))
    add()
    refs = result.get("references", [])
    add("## References (%d)" % len(refs))
    for r in refs:
        add("- [%s] p%d %s" % (r.get("ref_id"), r.get("page"),
                               str(r.get("text", ""))[:400]))
    if result.get("review_notes"):
        add()
        add("## Review notes (visual verification suggested, not extraction gaps)")
        for n in result["review_notes"]:
            add("- %s" % n)
    if result.get("warnings"):
        add()
        add("## Warnings (real extraction gaps)")
        for w in result["warnings"]:
            add("- %s" % w)
    with open(view_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _failed_result(pdf_path, reason, out_path, error_kind, warnings):
    result = {
        "pdf": os.path.basename(pdf_path),
        "pdf_path": os.path.abspath(pdf_path),
        "engine": None,
        "num_pages": 0,
        "status": "failed",
        "error": error_kind,
        "warnings": warnings + [reason],
        "pages": [], "reading_order_text": "", "sections": [],
        "tables": [], "figures": [], "formulas": [],
        "metadata": {"title": None, "authors": None, "affiliations": None,
                     "abstract": None, "evidence_ids": []},
        "references": [], "footnotes": [], "evidence": [],
    }
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("output", nargs="?")
    ap.add_argument("--engine", choices=["auto", "pymupdf", "pdftotext"], default="auto")
    ap.add_argument("--view", default=None,
                    help="document_view.md path (default: next to OUTPUT)")
    args = ap.parse_args()
    view = args.view
    if view is None and args.output:
        view = os.path.join(os.path.dirname(os.path.abspath(args.output)),
                            "document_view.md")
    res = parse_pdf(args.input, args.output, engine=args.engine, view_path=view)
    if args.output:
        print(json.dumps({"ok": res["status"] == "success", "output": args.output,
                          "view": view if (view and os.path.isfile(view)) else None,
                          "status": res["status"], "num_pages": res["num_pages"],
                          "blocks": sum(p["block_count"] for p in res["pages"]),
                          "tables": len(res["tables"]), "figures": len(res["figures"]),
                          "formulas": len(res["formulas"]),
                          "references": len(res["references"]),
                          "review_notes": len(res.get("review_notes", [])),
                          "warnings": res["warnings"]}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    raise SystemExit(1 if res['status']=='failed' else 0)

