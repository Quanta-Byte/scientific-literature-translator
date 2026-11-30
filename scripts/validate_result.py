#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Validate result.json schema types, evidence closure, page bounds, previews, and translation completeness."""
import argparse
import json
from pathlib import Path
import re


def load(p):
    return json.loads(Path(p).read_text(encoding="utf-8-sig"))


def validate(result, case):
    errors = []
    notes = []
    schema = case.get("output_contract") or {}
    types = {
        "string": str, "array": list, "object": dict, "integer": int,
        "number": (int, float), "boolean": bool, "null": type(None),
    }

    def check(value, spec, path):
        if not isinstance(spec, dict):
            return
        typ = spec.get("type")
        valid = lambda t: t not in types or isinstance(value, types[t]) and (t not in ("number", "integer") or not isinstance(value, bool))
        if typ and not (any(valid(t) for t in typ) if isinstance(typ, list) else valid(typ)):
            errors.append(f"{path}: expected {typ}, got {type(value).__name__}")
            return
        if isinstance(value, dict):
            for k in spec.get("required", []):
                if k not in value:
                    errors.append(f"{path}.{k} missing")
            for k, v in spec.get("properties", {}).items():
                if k in value:
                    check(value[k], v, f"{path}.{k}")
        if isinstance(value, list) and isinstance(spec.get("items"), dict):
            for i, v in enumerate(value):
                check(v, spec["items"], f"{path}[{i}]")

    if isinstance(schema, dict) and schema:
        check(result, schema, "result")
    for key in ("case_id", "status", "evidence", "bilingual_paragraphs", "glossary", "uncertainty", "change_log"):
        if key not in result:
            errors.append(f"missing {key}")
    expected_cid = case.get("case_id") or case.get("id")
    if expected_cid and result.get("case_id") != expected_cid:
        errors.append("case_id mismatch")
    if result.get("status") == "failed":
        notes.append("pipeline reported failed; inspect uncertainty")

    ids = {}
    for e in result.get("evidence", []):
        bid = e.get("block_id")
        page = e.get("page")
        bb = e.get("bbox")
        if not bid or bid in ids:
            errors.append(f"empty/duplicate block_id {bid}")
        ids[bid] = e
        if not isinstance(page, int) or page < 1 or page > max(1, result.get("num_pages", 0)):
            errors.append(f"invalid evidence page {bid}")
        if not isinstance(bb, list) or len(bb) != 4 or not all(isinstance(v, (int, float)) for v in bb) or bb[2] < bb[0] or bb[3] < bb[1]:
            errors.append(f"invalid bbox {bid}")
        if isinstance(bid, str) and re.match(r"p\d+-b", bid) and not bid.startswith(f"p{page}-"):
            errors.append(f"block_id/page mismatch {bid}")

    refs = 0

    def walk(obj, path):
        nonlocal refs
        if isinstance(obj, dict):
            if "evidence_ids" in obj:
                for bid in obj["evidence_ids"]:
                    refs += 1
                    if bid not in ids:
                        errors.append(f"{path}: unresolved {bid}")
                if "page" in obj and obj["evidence_ids"]:
                    src_pages = {ids[b]["page"] for b in obj["evidence_ids"] if b in ids}
                    if obj["page"] not in src_pages:
                        errors.append(f"{path}: page not in cited evidence")
            if "preview" in obj and obj["preview"] and not Path(obj["preview"]).is_file():
                errors.append(f"{path}: preview missing")
            for k, v in obj.items():
                if k not in ("evidence", "pages"):
                    walk(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                walk(v, f"{path}[{i}]")

    walk(result, "result")

    fe = result.get("field_evidence") or {}
    if not isinstance(fe, dict):
        errors.append("field_evidence must be an object")
    else:
        for name, ev in fe.items():
            if not isinstance(ev, dict):
                errors.append(f"field_evidence.{name} must be an object")
                continue
            for sp in ev.get("source_pages", []):
                if not isinstance(sp, int) or sp < 1 or sp > max(1, result.get("num_pages", 0)):
                    errors.append(f"field_evidence.{name}: invalid source page {sp!r}")

    return {
        "ok": not errors,
        "errors": errors,
        "notes": notes,
        "evidence_count": len(ids),
        "bilingual_paragraph_count": len(result.get("bilingual_paragraphs", [])),
        "references_checked": refs,
        "status": result.get("status"),
    }


def main():
    ap = argparse.ArgumentParser(description="Validate result.json against case contract and evidence graph.")
    ap.add_argument("--result", required=True)
    ap.add_argument("--case", required=True)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    try:
        report = validate(load(args.result), load(args.case))
    except Exception as exc:
        report = {"ok": False, "errors": [str(exc)]}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
