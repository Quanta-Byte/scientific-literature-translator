#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Programmatic quality audit for literature translations.

Verifies:
  1. Segment completeness & 1-to-1 para_id alignment (zero omissions/duplicates)
  2. Locked terminology consistency across Title/Abstract/Body/Captions/Tables
  3. Numeric, decimal, percentage & unit fidelity
  4. Citation markers & figure/table/equation cross-reference preservation
  5. Negation / conditional / exception cue audit
  6. Untranslated copy-paste leak & unresolved placeholder check

Optionally compares against a supplied baseline translation file when running
local controlled evaluations (never fabricates baseline comparisons).
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re

PAT_NUM = re.compile(r"(?<![A-Za-z0-9_])[±+\-−]?\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][+\-−]?\d+)?(?:\s*[%％])?(?![A-Za-z0-9_])")
PAT_CIT = re.compile(r"\[(\d+(?:\s*[-–—,]\s*\d+)*)\]")
PAT_XREF_NUM = re.compile(
    r"(?:Fig(?:ure)?s?\.?|Tables?|Eq(?:uation)?s?\.?|Sec(?:tion)?s?\.?|Alg(?:orithm)?s?\.?|图|表|公式|式)\s*\(?([IVXLC]+|\d+(?:\.\d+)*)\)?",
    re.I,
)
EN_NEG_CUES = re.compile(r"\b(?:not|never|neither|nor|without|cannot|can't|no\s+longer|unless|except|only\s+if|at\s+most|at\s+least)\b", re.I)
ZH_NEG_MARKERS = re.compile(r"(?:不|非|无|未|没|绝不|不能|无法|不再|既不|除非|除了|仅当|只有|至多|最多|不超过|至少|不少于|并非|毫[无不]|难以)")
ZH_NEG_CUES = re.compile(r"(?:不得|不能|无法|没有|从未|除非|仅当|至多|至少|并非)")
EN_NEG_MARKERS = re.compile(r"\b(?:not|never|no|none|neither|nor|without|cannot|unable|fail|unless|except|only|at\s+most|at\s+least)\b", re.I)
PLACEHOLDER_LEAK = re.compile(r"\[\[.*?\]\]|\b(?:TODO|FIXME|TBD|UNTRANSLATED)\b|<REDACTED>|待译", re.I)
CJK_RE = re.compile(r"[\u3400-\u9fff]")
LATIN_WORD = re.compile(r"[A-Za-z]{3,}")


def _norm_num(s):
    s = s.replace(",", "").replace("％", "%").replace("−", "-").replace(" ", "")
    if re.fullmatch(r"[+\-]?\d+\.0+", s):
        s = s.split(".")[0]
    return s


def _extract_numbers(text):
    nums = []
    for m in PAT_NUM.finditer(text or ""):
        raw = m.group(0).strip()
        nums.append(_norm_num(raw))
    return nums


def _section_bucket(seg):
    k = seg.get("kind", "")
    sec = str(seg.get("section") or "").lower()
    if k == "title":
        return "title"
    if k == "abstract" or "abstract" in sec or "摘要" in sec:
        return "abstract"
    if k == "caption":
        return "caption"
    if k == "table":
        return "table"
    if "conclusion" in sec or "结论" in sec:
        return "conclusion"
    return "body"


def _term_in_source(term_str, aliases, text):
    for cand in [term_str] + list(aliases or []):
        c = (cand or "").strip()
        if not c:
            continue
        if CJK_RE.search(c):
            if c in text:
                return True
        else:
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(c) + r"(?![A-Za-z0-9])", text, re.I):
                return True
    return False


def _target_in_translation(locked_target, variants, text):
    for cand in [locked_target] + list(variants or []):
        c = (cand or "").strip()
        if not c:
            continue
        if CJK_RE.search(c):
            if c in text:
                return True
        else:
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(c) + r"(?![A-Za-z0-9])", text, re.I):
                return True
    return False


def audit_translations(segments_doc, glossary_doc, translations_doc):
    segments = segments_doc.get("segments", [])
    seg_by_id = {s["para_id"]: s for s in segments}
    trans_list = translations_doc.get("translations", translations_doc) if isinstance(translations_doc, dict) else translations_doc
    if not isinstance(trans_list, list):
        raise ValueError("translations JSON must be a list or contain a 'translations' list")

    trans_by_id = {}
    duplicates = []
    extra_ids = []
    for item in trans_list:
        pid = item.get("para_id")
        if not pid:
            continue
        if pid in trans_by_id:
            duplicates.append(pid)
        trans_by_id[pid] = item
        if pid not in seg_by_id:
            extra_ids.append(pid)

    terms = [t for t in (glossary_doc.get("terms", []) if glossary_doc else [])
             if t.get("status") in ("locked", "locked_by_case") and t.get("locked_target")]

    target_lang = (segments_doc.get("translation_spec") or {}).get("target_lang", "zh")

    missing_ids = []
    empty_ids = []
    term_checks_total = 0
    term_checks_pass = 0
    term_violations = []
    term_stats_by_section = defaultdict(lambda: {"matched": 0, "consistent": 0})
    number_mismatches = []
    citation_mismatches = []
    xref_mismatches = []
    negation_flags = []
    leak_flags = []
    untranslated_flags = []
    manual_checklist = []
    audited_segments = []

    for seg in segments:
        pid = seg["para_id"]
        mode = seg.get("translate_mode", "translate")
        t_item = trans_by_id.get(pid)
        src = seg.get("source_text", "")
        if t_item is None:
            if mode in ("translate", "translate_table"):
                missing_ids.append(pid)
                manual_checklist.append({"para_id": pid, "severity": "error", "issue": "missing_translation", "source_pages": seg.get("source_pages", [])})
            continue

        tgt = str(t_item.get("translated_text") or "").strip()
        flags = []
        if mode in ("translate", "translate_table") and not tgt:
            empty_ids.append(pid)
            flags.append("empty_translation")
            manual_checklist.append({"para_id": pid, "severity": "error", "issue": "empty_translation", "source_pages": seg.get("source_pages", [])})

        if mode in ("translate", "translate_table") and tgt:
            bucket = _section_bucket(seg)
            # 1. Terminology check
            for t in terms:
                if _term_in_source(t["source_term"], t.get("aliases"), src):
                    term_checks_total += 1
                    term_stats_by_section[bucket]["matched"] += 1
                    if _target_in_translation(t["locked_target"], t.get("allowed_variants"), tgt):
                        term_checks_pass += 1
                        term_stats_by_section[bucket]["consistent"] += 1
                    else:
                        flags.append(f"term_mismatch:{t['source_term']}->{t['locked_target']}")
                        term_violations.append({
                            "para_id": pid,
                            "section": seg.get("section"),
                            "bucket": bucket,
                            "source_term": t["source_term"],
                            "locked_target": t["locked_target"],
                            "source_pages": seg.get("source_pages", []),
                            "evidence_ids": seg.get("evidence_ids", []),
                            "target_snippet": tgt[:160],
                        })

            # 2. Numeric & percentage fidelity
            src_nums = _extract_numbers(src)
            tgt_nums_norm = _extract_numbers(tgt)
            tgt_flat = tgt.replace(",", "").replace("％", "%").replace("−", "-")
            missing_nums = []
            for num in src_nums:
                bare = num.lstrip("+").rstrip("%")
                if num not in tgt_nums_norm and bare not in tgt_flat:
                    missing_nums.append(num)
            if missing_nums:
                flags.append("numeric_mismatch")
                number_mismatches.append({
                    "para_id": pid,
                    "missing_numbers": missing_nums[:8],
                    "source_pages": seg.get("source_pages", []),
                    "evidence_ids": seg.get("evidence_ids", []),
                })

            # 3. Citation markers [N]
            src_cits = [m.group(0) for m in PAT_CIT.finditer(src)]
            tgt_cits_flat = re.sub(r"\s+", "", tgt)
            miss_cits = [c for c in src_cits if re.sub(r"\s+", "", c) not in tgt_cits_flat]
            if miss_cits:
                flags.append("citation_mismatch")
                citation_mismatches.append({
                    "para_id": pid,
                    "missing_citations": miss_cits[:8],
                    "source_pages": seg.get("source_pages", []),
                    "evidence_ids": seg.get("evidence_ids", []),
                })

            # 4. Figure/Table/Eq cross-ref numbers
            src_xrefs = [m.group(1) for m in PAT_XREF_NUM.finditer(src)]
            miss_xrefs = [x for x in src_xrefs if not re.search(r"(?<![A-Za-z0-9])" + re.escape(x) + r"(?![A-Za-z0-9])", tgt)]
            if miss_xrefs:
                flags.append("xref_mismatch")
                xref_mismatches.append({
                    "para_id": pid,
                    "missing_xref_numbers": miss_xrefs[:8],
                    "source_pages": seg.get("source_pages", []),
                    "evidence_ids": seg.get("evidence_ids", []),
                })

            # 5. Negation / conditional cue check
            if target_lang == "zh":
                src_negs = EN_NEG_CUES.findall(src)
                if src_negs and not ZH_NEG_MARKERS.search(tgt):
                    flags.append("negation_condition_review")
                    negation_flags.append({
                        "para_id": pid,
                        "source_cues": sorted({w.lower() for w in src_negs}),
                        "source_pages": seg.get("source_pages", []),
                        "evidence_ids": seg.get("evidence_ids", []),
                    })
            elif target_lang == "en":
                src_negs = ZH_NEG_CUES.findall(src)
                if src_negs and not EN_NEG_MARKERS.search(tgt):
                    flags.append("negation_condition_review")
                    negation_flags.append({
                        "para_id": pid,
                        "source_cues": sorted(set(src_negs)),
                        "source_pages": seg.get("source_pages", []),
                        "evidence_ids": seg.get("evidence_ids", []),
                    })

            # 6. Placeholder / untranslated leaks
            if PLACEHOLDER_LEAK.search(tgt):
                flags.append("placeholder_leak")
                leak_flags.append({"para_id": pid, "snippet": tgt[:120]})
            if target_lang == "zh" and seg["kind"] == "body" and len(LATIN_WORD.findall(src)) >= 8:
                cjk_count = len(CJK_RE.findall(tgt))
                if cjk_count < 3 or tgt == src:
                    flags.append("untranslated_leak")
                    untranslated_flags.append({"para_id": pid, "snippet": tgt[:120]})

        if flags or seg.get("needs_review") or t_item.get("needs_review"):
            manual_checklist.append({
                "para_id": pid,
                "severity": "error" if any(x in ("empty_translation", "placeholder_leak", "untranslated_leak") for x in flags) else "review",
                "flags": flags or ["formula_or_ocr_visual_review"],
                "source_pages": seg.get("source_pages", []),
                "evidence_ids": seg.get("evidence_ids", []),
                "note": t_item.get("uncertainty_note") or "",
            })

        audited_segments.append({
            **t_item,
            "verification_flags": flags,
            "status": "needs_review" if (flags or t_item.get("needs_review") or seg.get("needs_review")) else "verified",
        })

    translatable_total = sum(1 for s in segments if s.get("translate_mode") in ("translate", "translate_table"))
    completed_count = translatable_total - len(missing_ids) - len(empty_ids)
    completion_rate = round(completed_count / translatable_total, 4) if translatable_total else 1.0
    term_rate = round(term_checks_pass / term_checks_total, 4) if term_checks_total else 1.0

    sec_summary = {
        b: {
            "matched": d["matched"],
            "consistent": d["consistent"],
            "rate": round(d["consistent"] / d["matched"], 4) if d["matched"] else 1.0,
        }
        for b, d in term_stats_by_section.items()
    }

    critical_errors = len(missing_ids) + len(empty_ids) + len(duplicates) + len(leak_flags) + len(untranslated_flags)
    report = {
        "schema_version": "literature-translation-audit/v1",
        "ok": critical_errors == 0,
        "metrics": {
            "total_segments": len(segments),
            "translatable_segments": translatable_total,
            "completed_segments": completed_count,
            "completion_rate": completion_rate,
            "terminology_checks": term_checks_total,
            "terminology_consistent": term_checks_pass,
            "terminology_consistency_rate": term_rate,
            "terminology_by_section": sec_summary,
            "numeric_mismatch_count": len(number_mismatches),
            "citation_mismatch_count": len(citation_mismatches),
            "xref_mismatch_count": len(xref_mismatches),
            "negation_review_count": len(negation_flags),
            "leak_or_untranslated_count": len(leak_flags) + len(untranslated_flags),
            "manual_review_items": len(manual_checklist),
        },
        "issues": {
            "missing_para_ids": missing_ids,
            "empty_para_ids": empty_ids,
            "duplicate_para_ids": duplicates,
            "extra_para_ids": extra_ids,
            "terminology_violations": term_violations,
            "numeric_mismatches": number_mismatches,
            "citation_mismatches": citation_mismatches,
            "xref_mismatches": xref_mismatches,
            "negation_flags": negation_flags,
            "leak_flags": leak_flags,
            "untranslated_flags": untranslated_flags,
        },
        "manual_review_checklist": manual_checklist,
        "audited_translations": audited_segments,
    }
    return report


def render_audit_markdown(report):
    m = report["metrics"]
    lines = [
        "# Translation Verification & Audit Report",
        "",
        "## Summary Metrics",
        f"- **Completeness**: {m['completed_segments']}/{m['translatable_segments']} ({m['completion_rate'] * 100:.1f}%)",
        f"- **Terminology Consistency**: {m['terminology_consistent']}/{m['terminology_checks']} ({m['terminology_consistency_rate'] * 100:.1f}%)",
        f"- **Numeric Mismatches**: {m['numeric_mismatch_count']}",
        f"- **Citation Mismatches**: {m['citation_mismatch_count']}",
        f"- **Cross-Ref Mismatches**: {m['xref_mismatch_count']}",
        f"- **Negation/Condition Review Flags**: {m['negation_review_count']}",
        f"- **Leak / Untranslated Flags**: {m['leak_or_untranslated_count']}",
        f"- **Manual Review Checklist Items**: {m['manual_review_items']}",
        "",
    ]
    if m.get("terminology_by_section"):
        lines.append("## Terminology Consistency by Section")
        lines.append("| Section Bucket | Matched | Consistent | Rate |")
        lines.append("|---|---:|---:|---:|")
        for b, d in m["terminology_by_section"].items():
            lines.append(f"| {b} | {d['matched']} | {d['consistent']} | {d['rate'] * 100:.1f}% |")
        lines.append("")

    if report.get("baseline_comparison"):
        bc = report["baseline_comparison"]
        lines.append("## Controlled Comparison vs Baseline")
        for k, v in bc.items():
            lines.append(f"- **{k}**: {v}")
        lines.append("")

    lines.append("## Manual Review Checklist")
    if not report["manual_review_checklist"]:
        lines.append("- None (all automated checks passed without flags).")
    else:
        for item in report["manual_review_checklist"][:50]:
            pages = ",".join(str(p) for p in item.get("source_pages", []))
            flags = ", ".join(item.get("flags", [item.get("issue", "")]))
            lines.append(f"- `{item['para_id']}` [p{pages}] ({item['severity']}): {flags}" + (f" — {item['note']}" if item.get("note") else ""))
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description="Verify translation completeness, terminology, numbers, citations, and negations.")
    ap.add_argument("--segments", required=True)
    ap.add_argument("--glossary", required=True)
    ap.add_argument("--translations", required=True)
    ap.add_argument("--work", default="/app/work")
    ap.add_argument("--compare-baseline", default=None, help="Optional unguided baseline translations JSON for local comparison")
    ap.add_argument("--strict", action="store_true", help="Exit non-zero if critical errors exist")
    args = ap.parse_args()

    work = Path(args.work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    segments_doc = json.loads(Path(args.segments).read_text(encoding="utf-8-sig"))
    glossary_doc = json.loads(Path(args.glossary).read_text(encoding="utf-8-sig"))
    translations_doc = json.loads(Path(args.translations).read_text(encoding="utf-8-sig"))

    report = audit_translations(segments_doc, glossary_doc, translations_doc)

    if args.compare_baseline and Path(args.compare_baseline).is_file():
        base_doc = json.loads(Path(args.compare_baseline).read_text(encoding="utf-8-sig"))
        base_rep = audit_translations(segments_doc, glossary_doc, base_doc)
        bm, cm = base_rep["metrics"], report["metrics"]
        report["baseline_comparison"] = {
            "baseline_completion_rate": bm["completion_rate"],
            "skill_completion_rate": cm["completion_rate"],
            "completion_delta": round(cm["completion_rate"] - bm["completion_rate"], 4),
            "baseline_terminology_consistency_rate": bm["terminology_consistency_rate"],
            "skill_terminology_consistency_rate": cm["terminology_consistency_rate"],
            "terminology_delta": round(cm["terminology_consistency_rate"] - bm["terminology_consistency_rate"], 4),
            "baseline_numeric_mismatches": bm["numeric_mismatch_count"],
            "skill_numeric_mismatches": cm["numeric_mismatch_count"],
            "baseline_citation_mismatches": bm["citation_mismatch_count"],
            "skill_citation_mismatches": cm["citation_mismatch_count"],
        }

    audit_json_path = work / "translation_audit.json"
    audit_md_path = work / "translation_audit.md"
    audit_json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    audit_md_path.write_text(render_audit_markdown(report), encoding="utf-8")

    print(json.dumps({
        "ok": report["ok"],
        "audit_json": str(audit_json_path),
        "audit_md": str(audit_md_path),
        "metrics": report["metrics"],
        "baseline_comparison": report.get("baseline_comparison"),
    }, ensure_ascii=False, indent=2))
    return 1 if (args.strict and not report["ok"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
