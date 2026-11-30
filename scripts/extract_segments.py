#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Extract layout-aware logical translation segments from PDF, Markdown, or TXT.

Reuses parse_pdf.py + layout.py for PDFs (multi-column reading order, headers/
footers/watermark filtering, tables, captions, formulas, footnotes, references),
and performs cross-line de-hyphenation plus cross-column / cross-page paragraph
continuation merging while preserving exact evidence_ids, source_pages, and
bboxes. Also extracts protected tokens (citations, numbers/units, cross-refs,
inline math, URLs) per segment for downstream fidelity checks.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import parse_pdf as PP  # noqa: E402

# Prefixes where a trailing hyphen at line-wrap is normally a real hyphen, not soft wrap
COMPOUND_PREFIXES = (
    "non", "multi", "pre", "post", "cross", "sub", "super", "semi", "anti",
    "auto", "bi", "co", "de", "dis", "end", "ex", "full", "half", "high",
    "inter", "intra", "long", "low", "mid", "mini", "mis", "near", "off",
    "on", "open", "out", "over", "quasi", "re", "real", "self", "short",
    "single", "state", "three", "two", "ultra", "under", "up", "well", "zero",
)
TERMINAL_PUNCT = re.compile(r'(?:[.?!。？！:：;；]|\."|。”|\.\)|\.”|\.\])$')
LOWER_START = re.compile(r'^[a-z,;)\]]')
CJK_CHAR = re.compile(r'[\u3400-\u9fff]')

# Protected tokens for translation fidelity verification
PAT_CIT_NUM = re.compile(r'\[(?:\d+(?:\s*[-–—,]\s*\d+)*)\]')
PAT_CIT_AUTH = re.compile(r'\([A-Z][A-Za-z\-]+(?:\s+et\s+al\.)?(?:\s*(?:&|and)\s+[A-Z][A-Za-z\-]+)?,\s*\d{4}[a-z]?(?:;\s*[A-Z][A-Za-z\-]+.*?,\s*\d{4}[a-z]?)*\)')
PAT_XREF = re.compile(
    r'\b(?:Fig(?:ure)?s?\.?|Tables?|Eq(?:uation)?s?\.?|Sec(?:tion)?s?\.?|Alg(?:orithm)?s?\.?|Appendix)\s*(?:\(?\d+(?:\.\d+)*\)?|[IVXLC]+|[A-Z](?:\.\d+)?)\b'
    r'|(?:图|表|公式|式|第)\s*\(?\d+(?:[.．-]\d+)*\)?'
)
PAT_URL = re.compile(r'https?://[^\s<>()]+|10\.\d{4,9}/[^\s,;]+')
PAT_NUM_UNIT = re.compile(
    r'(?<![A-Za-z0-9_])'
    r'[±+\-−]?\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][+\-−]?\d+)?'
    r'(?:\s*(?:%|％|°C|°|ms|s|Hz|kHz|MHz|GHz|mm|cm|m|km|nm|µm|um|mg|g|kg|mol|mL|L|fps|MB|GB|TB|GFLOPS|FLOPs|MPa|GPa|kPa|Pa|eV|K|V|mV|A|mA|W|kW|dB))?'
    r'(?![A-Za-z0-9_])'
)


def _join_wrapped_lines(texts):
    parts = []
    for raw in texts:
        t = " ".join(str(raw or "").replace("\u00ad", "").split())
        if not t:
            continue
        if parts and parts[-1].endswith("-") and re.match(r"^[a-z]", t):
            stem = re.split(r"[^A-Za-z0-9]", parts[-1][:-1])[-1].lower()
            if stem in COMPOUND_PREFIXES:
                parts[-1] = parts[-1] + t
            else:
                parts[-1] = parts[-1][:-1] + t
        elif parts and CJK_CHAR.search(parts[-1][-1]) and CJK_CHAR.search(t[0]):
            parts[-1] = parts[-1] + t
        else:
            parts.append(t)
    return " ".join(parts)


def extract_protected_tokens(text):
    tokens = {
        "citations": list(dict.fromkeys(PAT_CIT_NUM.findall(text) + PAT_CIT_AUTH.findall(text))),
        "cross_refs": list(dict.fromkeys(m.group(0) for m in PAT_XREF.finditer(text))),
        "urls_dois": list(dict.fromkeys(PAT_URL.findall(text))),
        "numbers_units": list(dict.fromkeys(m.group(0).strip() for m in PAT_NUM_UNIT.finditer(text))),
    }
    return tokens


def _should_merge_continuation(prev_para, next_para):
    """Detect whether next_para continues prev_para across a column or page boundary."""
    if prev_para["kind"] != "body" or next_para["kind"] != "body":
        return False
    p_txt = prev_para["source_text"].strip()
    n_txt = next_para["source_text"].strip()
    if not p_txt or not n_txt:
        return False
    if TERMINAL_PUNCT.search(p_txt):
        return False
    # Never merge across an explicit heading change if next_para clearly starts a new numbered bullet
    if re.match(r"^(?:\(\d+\)|\d+[.)]|[•\-–*]|\[\d+\])\s+", n_txt):
        return False
    # If line-wrap hyphenation occurred across page/column, or lowercase/punctuation start
    if p_txt.endswith("-") and re.match(r"^[a-z]", n_txt):
        return True
    if LOWER_START.match(n_txt):
        return True
    # CJK continuation: previous lacks terminal punctuation and next doesn't look like a title/list
    if CJK_CHAR.search(p_txt[-1]) and CJK_CHAR.search(n_txt[0]) and len(n_txt) > 12:
        if prev_para["source_pages"][-1] != next_para["source_pages"][0] or prev_para.get("_column") != next_para.get("_column"):
            return True
    return False


def _merge_para_pair(prev_para, next_para):
    merged_text = _join_wrapped_lines([prev_para["source_text"], next_para["source_text"]])
    prev_para["source_text"] = merged_text
    prev_para["evidence_ids"] = list(dict.fromkeys(prev_para["evidence_ids"] + next_para["evidence_ids"]))
    prev_para["source_pages"] = sorted(set(prev_para["source_pages"] + next_para["source_pages"]))
    prev_para["bboxes"] = prev_para["bboxes"] + next_para["bboxes"]
    prev_para["cross_boundary_merged"] = True
    prev_para["_column"] = next_para.get("_column")
    return prev_para


def _segments_from_structured(structured, translate_references=False):
    evidence_by_id = {e["block_id"]: e for e in structured.get("evidence", []) if isinstance(e, dict)}
    meta = structured.get("metadata") or {}
    segments = []
    meta_eids = set()

    # 1. Title & Abstract metadata segments
    if meta.get("title"):
        t_eids = [eid for eid in (meta.get("evidence_ids") or []) if eid in evidence_by_id and evidence_by_id[eid].get("page") == 1]
        if not t_eids:
            # Fallback to first page top lines matching title prefix
            head_tok = str(meta["title"]).split()[:3]
            for e in structured.get("evidence", [])[:25]:
                if e.get("page") == 1 and head_tok and head_tok[0].lower() in e.get("text", "").lower():
                    t_eids.append(e["block_id"])
                    break
        meta_eids.update(t_eids)
        segments.append({
            "para_id": "M-TITLE",
            "kind": "title",
            "section": "Metadata",
            "source_pages": sorted({evidence_by_id[i]["page"] for i in t_eids}) or [1],
            "evidence_ids": t_eids,
            "bboxes": [evidence_by_id[i]["bbox"] for i in t_eids],
            "source_text": str(meta["title"]).strip(),
            "translate_mode": "translate",
            "needs_review": False,
        })

    if meta.get("abstract"):
        abs_eids = []
        abs_words = set(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]{3,}", str(meta["abstract"])[:200]))
        for e in structured.get("evidence", []):
            if e.get("page", 99) <= 2 and e.get("kind") in ("body", "other", "heading"):
                e_words = set(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]{3,}", e.get("text", "")))
                if len(abs_words & e_words) >= 3 or re.match(r"^(?:abstract|摘\s*要)\b", e.get("text", "").strip(), re.I):
                    abs_eids.append(e["block_id"])
        meta_eids.update(abs_eids)
        segments.append({
            "para_id": "M-ABS",
            "kind": "abstract",
            "section": "Abstract",
            "source_pages": sorted({evidence_by_id[i]["page"] for i in abs_eids}) or [1],
            "evidence_ids": abs_eids,
            "bboxes": [evidence_by_id[i]["bbox"] for i in abs_eids],
            "source_text": str(meta["abstract"]).strip(),
            "translate_mode": "translate",
            "needs_review": False,
        })

    # 2. Build raw reading-order paragraphs + separate captions/formulas/footnotes/references
    # Reconstruct same-zone/same-column line groups directly from structured.json evidence
    # using vertical line gap heuristics.
    raw_items = []
    cur_group = []
    skip_kinds = {"header", "footer", "watermark", "figure", "figure_text", "table", "caption", "formula", "algorithm", "footnote", "reference"}

    def flush_body():
        nonlocal cur_group
        if not cur_group:
            return
        text = _join_wrapped_lines([b["text"] for b in cur_group])
        if text:
            # Skip duplicated title/abstract blocks already emitted in Metadata
            norm_t = re.sub(r"\s+", "", text.lower())
            abs_norm = re.sub(r"\s+", "", str(meta.get("abstract") or "").lower())
            title_norm = re.sub(r"\s+", "", str(meta.get("title") or "").lower())
            if title_norm and (norm_t == title_norm or (all(b["block_id"] in meta_eids for b in cur_group) and len(norm_t) <= len(title_norm) + 20)):
                cur_group = []
                return
            if abs_norm and len(norm_t) > 30 and norm_t in abs_norm:
                cur_group = []
                return
            raw_items.append({
                "kind": "body",
                "section": cur_group[0].get("section") or "Body",
                "source_pages": sorted({b["page"] for b in cur_group}),
                "evidence_ids": [b["block_id"] for b in cur_group],
                "bboxes": [b["bbox"] for b in cur_group],
                "source_text": text,
                "translate_mode": "translate",
                "needs_review": any(b.get("confidence") == "low" for b in cur_group),
                "_column": (round(cur_group[0]["bbox"][0] / 120.0)),
            })
        cur_group = []

    for e in structured.get("evidence", []):
        k = e.get("kind", "other")
        t = (e.get("text") or "").strip()
        if k in skip_kinds or not t:
            continue
        if k == "heading":
            flush_body()
            raw_items.append({
                "kind": "heading",
                "section": e.get("section") or t,
                "source_pages": [e["page"]],
                "evidence_ids": [e["block_id"]],
                "bboxes": [e["bbox"]],
                "source_text": _join_wrapped_lines([t]),
                "translate_mode": "translate",
                "needs_review": False,
                "_column": round(e["bbox"][0] / 120.0),
            })
            continue
        if cur_group:
            prev = cur_group[-1]
            same_page = e["page"] == prev["page"]
            gap = e["bbox"][1] - prev["bbox"][3]
            same_col = abs(e["bbox"][0] - prev["bbox"][0]) < 80 or (e["bbox"][0] < prev["bbox"][2] and prev["bbox"][0] < e["bbox"][2])
            if same_page and same_col and -4 <= gap <= 18.0:
                cur_group.append(e)
                continue
            flush_body()
        cur_group = [e]
    flush_body()

    # Cross-column & cross-page continuation merge across body paragraphs
    merged_body = []
    for item in raw_items:
        if merged_body and _should_merge_continuation(merged_body[-1], item):
            _merge_para_pair(merged_body[-1], item)
        else:
            merged_body.append(item)

    # Number headings & body paragraphs cleanly
    h_idx = 0
    p_idx = 0
    for item in merged_body:
        item.pop("_column", None)
        if item["kind"] == "heading":
            h_idx += 1
            item["para_id"] = f"H-{h_idx:03d}"
        else:
            p_idx += 1
            item["para_id"] = f"P-{p_idx:04d}"
        segments.append(item)

    # 3. Captions (figure/table/algorithm captions not already tied solely to table below)
    for idx, cap in enumerate(structured.get("captions", []), 1):
        eids = [eid for eid in (cap.get("evidence_ids") or []) if eid in evidence_by_id]
        segments.append({
            "para_id": f"CAP-{idx:03d}",
            "kind": "caption",
            "section": f"Page {cap.get('page')}",
            "source_pages": [cap.get("page")] if cap.get("page") else [],
            "evidence_ids": eids,
            "bboxes": [evidence_by_id[i]["bbox"] for i in eids],
            "source_text": str(cap.get("text") or "").strip(),
            "caption_type": cap.get("type"),
            "label_number": cap.get("number"),
            "translate_mode": "translate",
            "needs_review": False,
        })

    # 4. Tables (preserve markdown structure; translate caption + table text/headers)
    for idx, tbl in enumerate(structured.get("tables", []), 1):
        eids = [eid for eid in (tbl.get("evidence_ids") or []) if eid in evidence_by_id]
        pages = tbl.get("pages") or ([tbl.get("page")] if tbl.get("page") else [])
        md = str(tbl.get("markdown") or "").strip()
        cap_t = str(tbl.get("caption") or "").strip()
        src = ((cap_t + "\n\n") if cap_t else "") + md
        segments.append({
            "para_id": f"TBL-{idx:03d}",
            "kind": "table",
            "section": f"Table {tbl.get('number') or idx}",
            "source_pages": sorted({int(p) for p in pages if p}),
            "evidence_ids": eids,
            "bboxes": [tbl["bbox"]] if tbl.get("bbox") else [evidence_by_id[i]["bbox"] for i in eids],
            "source_text": src.strip(),
            "table_number": tbl.get("number"),
            "continued": bool(tbl.get("continued")),
            "translate_mode": "translate_table" if md else "needs_manual_table",
            "needs_review": not bool(md),
        })

    # 5. Formulas & Algorithms (preserve verbatim / preview; annotate meaning rather than guessing LaTeX)
    for idx, fm in enumerate(structured.get("formulas", []), 1):
        eids = [eid for eid in (fm.get("evidence_ids") or []) if eid in evidence_by_id]
        segments.append({
            "para_id": f"EQ-{idx:03d}",
            "kind": "formula",
            "section": f"Page {fm.get('page')}",
            "source_pages": [fm.get("page")] if fm.get("page") else [],
            "evidence_ids": eids,
            "bboxes": [fm["bbox"]] if fm.get("bbox") else [],
            "source_text": str(fm.get("raw_text") or "").strip(),
            "formula_number": fm.get("number"),
            "preview": fm.get("preview"),
            "translate_mode": "preserve_and_note",
            "needs_review": True,
        })

    for idx, fn in enumerate(structured.get("footnotes", []), 1):
        eids = [eid for eid in (fn.get("evidence_ids") or []) if eid in evidence_by_id]
        segments.append({
            "para_id": f"FN-{idx:03d}",
            "kind": "footnote",
            "section": f"Page {fn.get('page')}",
            "source_pages": [fn.get("page")] if fn.get("page") else [],
            "evidence_ids": eids,
            "bboxes": [evidence_by_id[i]["bbox"] for i in eids],
            "source_text": str(fn.get("text") or "").strip(),
            "translate_mode": "translate",
            "needs_review": False,
        })

    for idx, ref in enumerate(structured.get("references", []), 1):
        eids = [eid for eid in (ref.get("evidence_ids") or []) if eid in evidence_by_id]
        segments.append({
            "para_id": f"REF-{idx:03d}",
            "kind": "reference",
            "section": "References",
            "source_pages": [ref.get("page")] if ref.get("page") else [],
            "evidence_ids": eids,
            "bboxes": [evidence_by_id[i]["bbox"] for i in eids],
            "source_text": str(ref.get("text") or "").strip(),
            "translate_mode": "translate" if translate_references else "keep_verbatim",
            "needs_review": False,
        })

    for seg in segments:
        seg["protected_tokens"] = extract_protected_tokens(seg["source_text"])
    return segments


def _segments_from_text_file(path_obj, translate_references=False):
    raw = path_obj.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    lines = raw.split("\n")
    evidence = []
    segments = []
    cur_section = "Document"
    buf = []
    buf_lines = []
    h_idx = 0
    p_idx = 0
    in_references = False

    def add_ev(txt, kind):
        bid = f"doc-p1-b{len(evidence) + 1}"
        ev = {
            "page": 1,
            "bbox": [0.0, float(len(evidence) * 14), 595.0, float(len(evidence) * 14 + 12)],
            "block_id": bid,
            "source": "text",
            "kind": kind,
            "text": txt,
            "section": cur_section,
            "confidence": "high",
        }
        evidence.append(ev)
        return bid

    def flush_buf():
        nonlocal buf, buf_lines, p_idx
        if not buf:
            return
        text = " ".join(x.strip() for x in buf if x.strip())
        eids = [add_ev(line, "reference" if in_references else "body") for line in buf_lines]
        if text:
            p_idx += 1
            kind = "reference" if in_references else "body"
            mode = ("translate" if translate_references else "keep_verbatim") if in_references else "translate"
            segments.append({
                "para_id": f"REF-{p_idx:04d}" if in_references else f"P-{p_idx:04d}",
                "kind": kind,
                "section": cur_section,
                "source_pages": [1],
                "evidence_ids": eids,
                "bboxes": [evidence[-1]["bbox"]],
                "source_text": text,
                "translate_mode": mode,
                "needs_review": False,
                "protected_tokens": extract_protected_tokens(text),
            })
        buf, buf_lines = [], []

    for line in lines:
        s = line.strip()
        if not s:
            flush_buf()
            continue
        m_h = re.match(r"^(#{1,6})\s+(.+)$", s)
        if m_h:
            flush_buf()
            h_idx += 1
            title = m_h.group(2).strip()
            cur_section = title
            in_references = bool(re.match(r"^(?:references?|bibliography|参考文献)$", title, re.I))
            eid = add_ev(s, "heading")
            segments.append({
                "para_id": "M-TITLE" if h_idx == 1 else f"H-{h_idx:03d}",
                "kind": "title" if h_idx == 1 else "heading",
                "section": cur_section,
                "source_pages": [1],
                "evidence_ids": [eid],
                "bboxes": [evidence[-1]["bbox"]],
                "source_text": title,
                "translate_mode": "translate",
                "needs_review": False,
                "protected_tokens": extract_protected_tokens(title),
            })
            continue
        buf.append(s)
        buf_lines.append(line)
    flush_buf()

    structured = {
        "pdf": path_obj.name,
        "pdf_path": str(path_obj),
        "engine": "text",
        "num_pages": 1,
        "status": "success" if segments else "failed",
        "warnings": [] if segments else ["input text file contains no extractable paragraphs"],
        "review_notes": [],
        "pages": [{"page": 1, "width": 595.0, "height": 842.0, "columns": 1, "block_count": len(evidence)}],
        "reading_order_text": "\n\n".join(s["source_text"] for s in segments),
        "sections": [],
        "tables": [],
        "captions": [],
        "figures": [],
        "algorithms": [],
        "formulas": [],
        "metadata": {"title": segments[0]["source_text"] if segments and segments[0]["kind"] == "title" else None},
        "references": [],
        "footnotes": [],
        "capabilities": {"ocr": "not_applicable", "formula_latex": "passthrough", "figure_bbox": "not_applicable"},
        "evidence": evidence,
    }
    return structured, segments


def apply_scope(segments, pages_spec=None, section_regex=None):
    if not pages_spec and not section_regex:
        return segments, {"filtered": False, "total_before_scope": len(segments), "total_after_scope": len(segments)}
    allowed_pages = set()
    if pages_spec:
        for part in pages_spec.split(","):
            part = part.strip()
            if "-" in part:
                a, b = part.split("-", 1)
                allowed_pages.update(range(int(a), int(b) + 1))
            elif part.isdigit():
                allowed_pages.add(int(part))
    rx = re.compile(section_regex, re.I) if section_regex else None
    out = []
    for seg in segments:
        if allowed_pages and not (set(seg.get("source_pages") or []) & allowed_pages):
            continue
        if rx and not rx.search(seg.get("section") or ""):
            continue
        out.append(seg)
    return out, {
        "filtered": True,
        "pages": sorted(allowed_pages) if allowed_pages else None,
        "section_regex": section_regex,
        "total_before_scope": len(segments),
        "total_after_scope": len(out),
    }


def main():
    ap = argparse.ArgumentParser(description="Extract logical translation segments with evidence locators.")
    ap.add_argument("--context", default=None, help="case_context.json path from prepare_case.py")
    ap.add_argument("--source", default=None, help="Direct PDF/MD/TXT input path (overrides context)")
    ap.add_argument("--work", default="/app/work", help="Work directory")
    ap.add_argument("--engine", choices=["auto", "pymupdf", "pdftotext"], default="auto")
    ap.add_argument("--pages", default=None, help="Optional page range e.g. 1-3,5")
    ap.add_argument("--sections", default=None, help="Optional section regex filter")
    ap.add_argument("--translate-references", action="store_true")
    args = ap.parse_args()

    work = Path(args.work).resolve()
    work.mkdir(parents=True, exist_ok=True)

    ctx = {}
    if args.context and Path(args.context).is_file():
        ctx = json.loads(Path(args.context).read_text(encoding="utf-8-sig"))
    elif (work / "case_context.json").is_file():
        ctx = json.loads((work / "case_context.json").read_text(encoding="utf-8-sig"))

    source_path = args.source or ctx.get("source_path") or ctx.get("pdf_path")
    if not source_path:
        raise SystemExit("ERROR: no --source or case_context.json source_path found")
    src = Path(source_path).resolve()
    translate_refs = args.translate_references or bool((ctx.get("translation_spec") or {}).get("translate_references"))

    structured_path = work / "structured.json"
    view_path = work / "document_view.md"
    if src.suffix.lower() == ".pdf":
        structured = PP.parse_pdf(str(src), str(structured_path), engine=args.engine, view_path=str(view_path))
        segments = _segments_from_structured(structured, translate_references=translate_refs)
    else:
        structured, segments = _segments_from_text_file(src, translate_references=translate_refs)
        structured_path.write_text(json.dumps(structured, ensure_ascii=False, indent=2), encoding="utf-8")

    scoped, scope_info = apply_scope(segments, args.pages, args.sections)
    payload = {
        "source_path": str(src),
        "source_kind": src.suffix.lower().lstrip("."),
        "engine": structured.get("engine"),
        "status": structured.get("status"),
        "num_pages": structured.get("num_pages", 0),
        "warnings": structured.get("warnings", []),
        "review_notes": structured.get("review_notes", []),
        "translation_spec": ctx.get("translation_spec") or {"source_lang": "auto", "target_lang": "zh"},
        "scope": scope_info,
        "segment_counts": {
            "total": len(scoped),
            "translatable": sum(1 for s in scoped if s["translate_mode"] in ("translate", "translate_table")),
            "cross_boundary_merged": sum(1 for s in scoped if s.get("cross_boundary_merged")),
            "preserve_and_note": sum(1 for s in scoped if s["translate_mode"] == "preserve_and_note"),
            "keep_verbatim": sum(1 for s in scoped if s["translate_mode"] == "keep_verbatim"),
        },
        "segments": scoped,
    }
    seg_path = work / "segments.json"
    seg_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "ok": structured.get("status") != "failed",
        "segments_path": str(seg_path),
        "structured_path": str(structured_path),
        "engine": payload["engine"],
        "status": payload["status"],
        "segment_counts": payload["segment_counts"],
        "warnings": payload["warnings"],
    }, ensure_ascii=False, indent=2))
    return 1 if structured.get("status") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
