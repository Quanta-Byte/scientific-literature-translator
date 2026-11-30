#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Create budget-aware semantic translation chunks with active glossary and carryover context,
or merge completed chunk translations back into a unified translations.json."""
import argparse
import json
from pathlib import Path
import re


def _match_terms_in_text(text, terms):
    hits = []
    if not text:
        return hits
    for t in terms:
        if not t.get("locked_target"):
            continue
        candidates = [t["source_term"]] + list(t.get("aliases") or [])
        matched = False
        for c in candidates:
            c = c.strip()
            if not c:
                continue
            if re.search(r"[\u3400-\u9fff]", c):
                if c in text:
                    matched = True
                    break
            else:
                if re.search(r"(?<![A-Za-z0-9])" + re.escape(c) + r"(?![A-Za-z0-9])", text, re.I):
                    matched = True
                    break
        if matched:
            hits.append({
                "term_id": t["term_id"],
                "source_term": t["source_term"],
                "locked_target": t["locked_target"],
                "allowed_variants": t.get("allowed_variants", []),
                "do_not_translate": bool(t.get("do_not_translate")),
            })
    return hits


def build_chunks(segments_doc, glossary_doc, work_dir, max_chars=3600, max_segments=14):
    work = Path(work_dir).resolve()
    chunks_dir = work / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)

    segments = segments_doc.get("segments", [])
    terms = glossary_doc.get("terms", []) if glossary_doc else []

    translatable = [s for s in segments if s.get("translate_mode") in ("translate", "translate_table")]
    non_translatable = [s for s in segments if s.get("translate_mode") not in ("translate", "translate_table")]

    chunks = []
    cur_segs = []
    cur_chars = 0

    def flush():
        nonlocal cur_segs, cur_chars
        if not cur_segs:
            return
        chunks.append(cur_segs)
        cur_segs = []
        cur_chars = 0

    for seg in translatable:
        slen = len(seg.get("source_text", ""))
        if cur_segs and (cur_chars + slen > max_chars or len(cur_segs) >= max_segments):
            flush()
        cur_segs.append(seg)
        cur_chars += slen
    flush()

    manifest = []
    prev_tail = []
    for idx, grp in enumerate(chunks, 1):
        chunk_id = f"chunk_{idx:03d}"
        active_map = {}
        items = []
        for seg in grp:
            hits = _match_terms_in_text(seg.get("source_text", ""), terms)
            for h in hits:
                active_map[h["term_id"]] = h
            items.append({
                "para_id": seg["para_id"],
                "kind": seg["kind"],
                "section": seg.get("section"),
                "source_pages": seg.get("source_pages", []),
                "evidence_ids": seg.get("evidence_ids", []),
                "cross_boundary_merged": bool(seg.get("cross_boundary_merged")),
                "translate_mode": seg["translate_mode"],
                "source_text": seg["source_text"],
                "protected_tokens": seg.get("protected_tokens", {}),
                "active_terms": hits,
                "translated_text": "",
                "translation_basis": "",
                "needs_review": bool(seg.get("needs_review")),
                "uncertainty_note": "",
            })

        chunk_payload = {
            "chunk_id": chunk_id,
            "chunk_index": idx,
            "total_chunks": len(chunks),
            "translation_spec": segments_doc.get("translation_spec", {}),
            "carryover_previous_segments": prev_tail,
            "active_glossary": list(active_map.values()),
            "items": items,
        }
        cpath = chunks_dir / f"{chunk_id}.json"
        cpath.write_text(json.dumps(chunk_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        manifest.append({
            "chunk_id": chunk_id,
            "file": str(cpath),
            "segment_count": len(items),
            "chars": sum(len(x["source_text"]) for x in items),
            "para_ids": [x["para_id"] for x in items],
        })
        prev_tail = [
            {"para_id": seg["para_id"], "section": seg.get("section"), "source_tail": seg["source_text"][-260:]}
            for seg in grp[-2:]
        ]

    # Pre-populate template with passthrough/preserve items too so total segments stay aligned
    passthrough_items = []
    for seg in non_translatable:
        mode = seg.get("translate_mode")
        passthrough_items.append({
            "para_id": seg["para_id"],
            "kind": seg["kind"],
            "section": seg.get("section"),
            "source_pages": seg.get("source_pages", []),
            "evidence_ids": seg.get("evidence_ids", []),
            "translate_mode": mode,
            "source_text": seg["source_text"],
            "translated_text": seg["source_text"] if mode in ("keep_verbatim", "preserve_and_note") else "",
            "translation_basis": (
                "Formula preserved verbatim; consult preview and mathematical context"
                if mode == "preserve_and_note"
                else "Reference kept verbatim per academic citation convention"
            ),
            "needs_review": bool(seg.get("needs_review")),
            "uncertainty_note": "Formula/algorithm region: verify symbol fidelity against preview image" if mode == "preserve_and_note" else "",
        })

    (work / "chunks_manifest.json").write_text(json.dumps({
        "total_chunks": len(chunks),
        "translatable_segments": len(translatable),
        "passthrough_segments": len(passthrough_items),
        "chunks": manifest,
        "passthrough_items": passthrough_items,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "chunks_dir": str(chunks_dir),
        "total_chunks": len(chunks),
        "translatable_segments": len(translatable),
        "passthrough_segments": len(passthrough_items),
    }


def merge_chunks(segments_doc, chunks_dir, out_path, manifest_path=None):
    cdir = Path(chunks_dir).resolve()
    by_pid = {}
    for p in sorted(cdir.glob("chunk_*.json")):
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        for item in data.get("items", []):
            pid = item.get("para_id")
            if pid:
                by_pid[pid] = item

    if manifest_path and Path(manifest_path).is_file():
        man = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
        for item in man.get("passthrough_items", []):
            pid = item.get("para_id")
            if pid and pid not in by_pid:
                by_pid[pid] = item

    ordered = []
    missing = []
    for seg in segments_doc.get("segments", []):
        pid = seg["para_id"]
        if pid in by_pid:
            entry = dict(by_pid[pid])
            entry.setdefault("source_text", seg["source_text"])
            entry.setdefault("kind", seg["kind"])
            entry.setdefault("section", seg.get("section"))
            entry.setdefault("source_pages", seg.get("source_pages", []))
            entry.setdefault("evidence_ids", seg.get("evidence_ids", []))
            entry.setdefault("bboxes", seg.get("bboxes", []))
            entry.setdefault("translate_mode", seg.get("translate_mode", "translate"))
            ordered.append(entry)
        else:
            mode = seg.get("translate_mode")
            if mode in ("keep_verbatim", "preserve_and_note"):
                ordered.append({
                    "para_id": pid,
                    "kind": seg["kind"],
                    "section": seg.get("section"),
                    "source_pages": seg.get("source_pages", []),
                    "evidence_ids": seg.get("evidence_ids", []),
                    "bboxes": seg.get("bboxes", []),
                    "translate_mode": mode,
                    "source_text": seg["source_text"],
                    "translated_text": seg["source_text"],
                    "translation_basis": "Preserved verbatim",
                    "needs_review": bool(seg.get("needs_review")),
                    "uncertainty_note": "",
                })
            else:
                missing.append(pid)

    merged = {
        "schema_version": "literature-translation-merged/v1",
        "total_segments": len(segments_doc.get("segments", [])),
        "merged_count": len(ordered),
        "missing_para_ids": missing,
        "translations": ordered,
    }
    Path(out_path).write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged


def main():
    ap = argparse.ArgumentParser(description="Chunk segments for translation or merge translated chunks.")
    ap.add_argument("--segments", required=True)
    ap.add_argument("--glossary", default=None)
    ap.add_argument("--work", default="/app/work")
    ap.add_argument("--max-chars", type=int, default=3600)
    ap.add_argument("--max-segments", type=int, default=14)
    ap.add_argument("--merge", action="store_true", help="Merge chunks/*.json into translations.json")
    ap.add_argument("--chunks-dir", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    work = Path(args.work).resolve()
    segments_doc = json.loads(Path(args.segments).read_text(encoding="utf-8-sig"))

    if args.merge:
        cdir = Path(args.chunks_dir) if args.chunks_dir else (work / "chunks")
        out_p = Path(args.out) if args.out else (work / "translations.json")
        res = merge_chunks(segments_doc, cdir, out_p, manifest_path=work / "chunks_manifest.json")
        print(json.dumps({
            "ok": len(res["missing_para_ids"]) == 0,
            "translations_path": str(out_p),
            "merged_count": res["merged_count"],
            "missing_para_ids": res["missing_para_ids"],
        }, ensure_ascii=False, indent=2))
        return 0 if not res["missing_para_ids"] else 1

    glossary_doc = None
    gpath = Path(args.glossary) if args.glossary else (work / "glossary.json")
    if gpath.is_file():
        glossary_doc = json.loads(gpath.read_text(encoding="utf-8-sig"))
    summary = build_chunks(segments_doc, glossary_doc, work, max_chars=args.max_chars, max_segments=args.max_segments)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
