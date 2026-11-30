#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Assemble final bilingual outputs, glossary, audit report, previews, and result.json."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import verify_translation as VT  # noqa: E402

_TYPES = {
    "string": str, "array": list, "object": dict, "integer": int,
    "number": (int, float), "boolean": bool, "null": type(None),
}
_PRIMITIVE_NAMES = ("string", "number", "integer", "boolean", "array")
_RESERVED = (
    "case_id", "status", "engine", "evidence", "pages", "sources",
    "uncertainty", "change_log", "field_status", "field_evidence", "review_notes",
)

CONTRACT_FIELD_MAP = {
    "bilingual_paragraphs": "bilingual_paragraphs",
    "bilingual_segments": "bilingual_paragraphs",
    "aligned_paragraphs": "bilingual_paragraphs",
    "translations": "bilingual_paragraphs",
    "translated_text": "translated_text",
    "translation": "translated_text",
    "full_translation": "translated_text",
    "target_text": "translated_text",
    "bilingual_markdown": "bilingual_markdown",
    "bilingual_document": "bilingual_markdown",
    "glossary": "glossary",
    "terminology": "glossary",
    "terms": "glossary",
    "audit_report": "audit_summary",
    "verification_report": "audit_summary",
    "quality_check": "audit_summary",
    "manual_review_checklist": "manual_review_checklist",
    "text": "reading_order_text",
    "reading_order_text": "reading_order_text",
    "sections": "sections",
    "tables": "tables",
    "figures": "figures",
    "captions": "captions",
    "formulas": "formulas",
    "algorithms": "algorithms",
    "metadata": "metadata",
    "title": "metadata.title",
    "abstract": "metadata.abstract",
    "authors": "metadata.authors",
    "references": "references",
    "footnotes": "footnotes",
    "evidence": "evidence",
    "pages": "pages",
    "num_pages": "num_pages",
    "uncertainty": "uncertainty",
    "status": "status",
}


def _load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _expected_names(expected):
    if isinstance(expected, list):
        return expected
    return [expected] if expected else []


def _type_ok(value, expected):
    names = _expected_names(expected)
    if not names:
        return True
    for t in names:
        if t not in _TYPES:
            return True
        if isinstance(value, _TYPES[t]) and (t not in ("number", "integer") or not isinstance(value, bool)):
            return True
    return False


def _contract_field_names(contract):
    if isinstance(contract, dict):
        props = contract.get("properties")
        if isinstance(props, dict) and props:
            return list(props.keys())
        req = contract.get("required")
        if isinstance(req, list):
            return [x for x in req if isinstance(x, str)]
        return [k for k in contract.keys() if k not in ("type", "properties", "required", "additionalProperties")]
    if isinstance(contract, list):
        out = []
        for item in contract:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                name = item.get("name") or item.get("field")
                if isinstance(name, str):
                    out.append(name)
        return out
    return []


def _spec_by_name(contract):
    specs = {}
    if isinstance(contract, dict) and isinstance(contract.get("properties"), dict):
        for k, v in contract["properties"].items():
            if isinstance(v, dict) and "type" in v:
                specs[k] = v
    elif isinstance(contract, list):
        for item in contract:
            if isinstance(item, dict) and "type" in item:
                name = item.get("name") or item.get("field")
                if isinstance(name, str):
                    specs[name] = item
    return specs


def _get_nested(obj, dotted):
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _collect_evidence_ids(obj):
    ids = set()
    if isinstance(obj, dict):
        if isinstance(obj.get("evidence_ids"), list):
            ids.update(x for x in obj["evidence_ids"] if isinstance(x, str))
        if isinstance(obj.get("block_id"), str):
            ids.add(obj["block_id"])
        for v in obj.values():
            ids |= _collect_evidence_ids(v)
    elif isinstance(obj, list):
        for v in obj:
            ids |= _collect_evidence_ids(v)
    return ids


def render_bilingual_markdown(case_id, source_name, bilingual_paragraphs, glossary_terms, audit_report):
    m = audit_report.get("metrics", {})
    lines = [
        f"# Bilingual Literature Translation ({case_id or source_name})",
        "",
        f"- **Source**: {source_name}",
        f"- **Completeness**: {m.get('completed_segments', 0)}/{m.get('translatable_segments', 0)} ({m.get('completion_rate', 0) * 100:.1f}%)",
        f"- **Terminology Consistency**: {m.get('terminology_consistent', 0)}/{m.get('terminology_checks', 0)} ({m.get('terminology_consistency_rate', 0) * 100:.1f}%)",
        f"- **Manual Review Items**: {m.get('manual_review_items', 0)}",
        "",
        "## Locked Terminology Glossary",
        "",
        "| ID | Source Term | Locked Target | Status | Pages | Evidence |",
        "|---|---|---|---|---|---|",
    ]
    for t in glossary_terms:
        if not t.get("locked_target"):
            continue
        pages = ",".join(str(p) for p in t.get("source_pages", [])) or "-"
        eids = ",".join(t.get("evidence_ids", [])[:4]) or "-"
        lines.append(f"| {t['term_id']} | {t['source_term']} | {t['locked_target']} | {t['status']} | {pages} | {eids} |")

    lines.extend(["", "## Aligned Bilingual Segments", ""])
    for item in bilingual_paragraphs:
        pid = item.get("para_id")
        kind = item.get("kind")
        pages = ",".join(str(p) for p in item.get("source_pages", [])) or "?"
        eids = ", ".join(item.get("evidence_ids", [])[:6]) or "-"
        sec = item.get("section") or ""
        lines.append(f"### [{pid}] ({kind} | p{pages} | {sec})")
        lines.append(f"- **Evidence**: `{eids}` | **Status**: `{item.get('status')}`")
        if item.get("active_terms"):
            tlist = ", ".join(f"{t['source_term']} -> {t['locked_target']}" for t in item["active_terms"])
            lines.append(f"- **Glossary Applied**: {tlist}")
        if item.get("verification_flags"):
            lines.append(f"- **Review Flags**: {', '.join(item['verification_flags'])}")
        lines.append("")
        lines.append("**Source:**")
        lines.append(item.get("source_text", ""))
        lines.append("")
        lines.append("**Translation:**")
        lines.append(item.get("translated_text", "") or "*[untranslated]*")
        if item.get("translation_basis"):
            lines.append("")
            lines.append(f"> **Basis**: {item['translation_basis']}")
        if item.get("uncertainty_note"):
            lines.append(f"> **Note**: {item['uncertainty_note']}")
        lines.append("")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description="Assemble bilingual deliverables and schema-compliant result.json.")
    ap.add_argument("--structured", required=True)
    ap.add_argument("--segments", required=True)
    ap.add_argument("--glossary", required=True)
    ap.add_argument("--translations", required=True)
    ap.add_argument("--audit", default=None)
    ap.add_argument("--case", required=True)
    ap.add_argument("--extra-fields", default=None)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    out_path = Path(args.out).resolve()
    out_dir = out_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    structured = _load_json(args.structured)
    segments_doc = _load_json(args.segments)
    glossary_doc = _load_json(args.glossary)
    translations_doc = _load_json(args.translations)
    case = _load_json(args.case)
    audit = _load_json(args.audit) if (args.audit and Path(args.audit).is_file()) else VT.audit_translations(segments_doc, glossary_doc, translations_doc)

    extra_fields = _load_json(args.extra_fields) if (args.extra_fields and Path(args.extra_fields).is_file()) else None

    case_id = case.get("case_id") or case.get("id")
    bilingual_paragraphs = audit.get("audited_translations", [])
    translated_parts = [
        p.get("translated_text", "").strip()
        for p in bilingual_paragraphs
        if p.get("translated_text", "").strip() and p.get("kind") != "reference"
    ]
    full_translated_text = "\n\n".join(translated_parts)
    glossary_terms = glossary_doc.get("terms", [])
    bilingual_md = render_bilingual_markdown(
        case_id,
        os.path.basename(structured.get("pdf_path") or structured.get("pdf") or "source"),
        bilingual_paragraphs,
        glossary_terms,
        audit,
    )

    # Write human-facing deliverables in output dir
    (out_dir / "bilingual_document.md").write_text(bilingual_md, encoding="utf-8")
    (out_dir / "glossary.json").write_text(json.dumps(glossary_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "translation_audit.md").write_text(VT.render_audit_markdown(audit), encoding="utf-8")
    g_lines = ["# Terminology Glossary", "", "| ID | Source Term | Locked Target | Status | Freq |", "|---|---|---|---|---:|"]
    for t in glossary_terms:
        if t.get("locked_target"):
            g_lines.append(f"| {t['term_id']} | {t['source_term']} | {t['locked_target']} | {t['status']} | {t.get('freq', 0)} |")
    (out_dir / "glossary.md").write_text("\n".join(g_lines) + "\n", encoding="utf-8")

    warnings = list(structured.get("warnings", []) or [])
    if not audit.get("ok"):
        warnings.append("translation audit flagged missing or leaked segments")
    if audit["metrics"].get("terminology_checks", 0) > audit["metrics"].get("terminology_consistent", 0):
        warnings.append("terminology consistency below 100%; see manual_review_checklist")
    if any(p.get("verification_flags") for p in bilingual_paragraphs):
        warnings.append("verification flags present on some segments; see manual_review_checklist")

    status = "failed" if structured.get("status") == "failed" else ("partial" if warnings else "success")

    # Copy formula/algorithm preview PNGs into output/previews/<engine>/
    formulas = structured.get("formulas", [])
    algorithms = structured.get("algorithms", [])
    for item in formulas + algorithms:
        prev = item.get("preview")
        if prev and Path(prev).is_file():
            dest = out_dir / "previews" / str(structured.get("engine", "unknown")) / Path(prev).name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if Path(prev).resolve() != dest.resolve():
                shutil.copyfile(prev, dest)
            item["preview"] = str(dest)

    result = {
        "case_id": case_id,
        "status": status,
        "engine": structured.get("engine"),
        "num_pages": structured.get("num_pages", 0),
        "translation_spec": segments_doc.get("translation_spec", {}),
        "bilingual_paragraphs": bilingual_paragraphs,
        "translated_text": full_translated_text,
        "bilingual_markdown": bilingual_md,
        "glossary": glossary_terms,
        "audit_summary": audit.get("metrics", {}),
        "manual_review_checklist": audit.get("manual_review_checklist", []),
        "reading_order_text": structured.get("reading_order_text", ""),
        "sections": structured.get("sections", []),
        "tables": structured.get("tables", []),
        "figures": structured.get("figures", []),
        "captions": structured.get("captions", []),
        "formulas": formulas,
        "algorithms": algorithms,
        "metadata": structured.get("metadata"),
        "references": structured.get("references", []),
        "footnotes": structured.get("footnotes", []),
        "pages": structured.get("pages", []),
        "evidence": structured.get("evidence", []),
        "field_status": {},
        "field_evidence": {},
        "review_notes": list(structured.get("review_notes", []) or []),
        "uncertainty": list(dict.fromkeys(warnings)),
        "sources": {
            "source_file": structured.get("pdf_path") or structured.get("pdf"),
            "engine": structured.get("engine"),
            "deliverables": {
                "bilingual_document": str(out_dir / "bilingual_document.md"),
                "glossary": str(out_dir / "glossary.json"),
                "translation_audit": str(out_dir / "translation_audit.md"),
            },
        },
        "change_log": [
            f"extracted segments with engine={structured.get('engine')}",
            f"locked glossary terms={glossary_doc.get('locked_count', 0)}",
            f"audited {audit['metrics'].get('completed_segments', 0)}/{audit['metrics'].get('translatable_segments', 0)} translatable segments",
        ],
    }

    evidence_ids = {e["block_id"] for e in result["evidence"] if isinstance(e, dict) and e.get("block_id")}
    contract = case.get("output_contract")
    specs = _spec_by_name(contract)

    if isinstance(extra_fields, dict):
        for k, v in extra_fields.items():
            if k.startswith("__") or k in _RESERVED:
                continue
            spec = specs.get(k, {})
            expected = spec.get("type") if isinstance(spec, dict) else None
            names = _expected_names(expected)
            prim = [t for t in names if t in _PRIMITIVE_NAMES]
            if prim and isinstance(v, dict) and "value" in v:
                val = v.get("value")
                ids = v.get("evidence_ids") if isinstance(v.get("evidence_ids"), list) else []
                pgs = v.get("source_pages") if isinstance(v.get("source_pages"), list) else []
                result["field_evidence"][k] = {"evidence_ids": ids, "source_pages": pgs}
                if v.get("note") is not None:
                    result["field_evidence"][k]["note"] = str(v["note"])
                if val is not None and _type_ok(val, names):
                    result[k] = val
                    result["field_status"][k] = {"status": v.get("status") or "extracted"}
                elif val is None and "null" in names:
                    result[k] = None
                    result["field_status"][k] = {"status": v.get("status") or "unknown"}
                else:
                    result[k] = "" if "string" in names else [] if "array" in names else None
                    result["field_status"][k] = {"status": "unknown", "reason": "null or mismatched extra field value"}
            else:
                result[k] = v

    contract_errors = []
    for name in _contract_field_names(contract):
        if name not in result:
            mapped = CONTRACT_FIELD_MAP.get(name.strip().lower())
            if mapped:
                result[name] = _get_nested(result, mapped) if "." in mapped else result.get(mapped)
            else:
                result[name] = {"value": None, "status": "unknown", "note": "contract field not supplied"}
        spec = specs.get(name, {})
        expected = spec.get("type") if isinstance(spec, dict) else None
        if not _type_ok(result.get(name), expected):
            names = _expected_names(expected)
            if "string" in names and result.get(name) is None and "null" not in names:
                result[name] = ""
                result["field_status"][name] = {"status": "unknown", "reason": "missing string"}
            else:
                contract_errors.append(f"field '{name}': expected {expected}, got {type(result.get(name)).__name__}")

    missing_refs = sorted(_collect_evidence_ids({k: v for k, v in result.items() if k != "evidence"}) - evidence_ids)
    if missing_refs:
        contract_errors.append(f"unresolved evidence_ids: {missing_refs[:10]}")
    result["uncertainty"] = list(dict.fromkeys(result["uncertainty"] + contract_errors))
    if contract_errors and result["status"] != "failed":
        result["status"] = "partial"

    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "ok": result["status"] != "failed" and not contract_errors,
        "output": str(out_path),
        "bilingual_document": str(out_dir / "bilingual_document.md"),
        "status": result["status"],
        "case_id": case_id,
        "contract_errors": contract_errors,
    }, ensure_ascii=False, indent=2))
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
