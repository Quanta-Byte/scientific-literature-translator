#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Extract domain terminology candidates, merge case glossaries, and enforce locking."""
import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import re

EN_STOP = {
    "the", "a", "an", "and", "or", "of", "in", "on", "at", "to", "for", "from",
    "with", "by", "as", "is", "are", "was", "were", "be", "been", "being",
    "this", "that", "these", "those", "such", "each", "other", "another",
    "paper", "work", "study", "method", "methods", "approach", "result",
    "results", "table", "figure", "section", "appendix", "et", "al", "using",
    "based", "proposed", "existing", "previous", "previously", "different",
    "various", "diverse", "many", "more", "most", "some", "all", "both",
    "first", "second", "third", "order", "case", "cases", "example", "examples",
    "number", "data", "information", "problem", "system", "value", "values",
    "level", "set", "high", "low", "large", "small", "new", "same", "similar",
    "better", "however", "therefore", "moreover", "furthermore", "addition",
    "general", "particular", "contrast", "fact", "way", "time", "part", "use",
    "used", "can", "may", "will", "would", "could", "should", "must", "show",
    "shown", "shows", "note", "noted", "see", "given", "well", "also", "only",
    "even", "our", "its", "their", "your", "his", "her", "we", "they", "it",
    "than", "within", "across", "among", "between", "through", "into", "over",
    "under", "while", "though", "although", "whereas", "specifically",
    "respectively", "potentially", "further", "inherent", "demonstrate",
    "demonstrates", "demonstrating", "facilitate", "facilitates", "facilitating",
    "achieve", "achieves", "achieved", "conduct", "conducted", "conducting",
    "compare", "compared", "comparative", "present", "presents", "presented",
    "provide", "provides", "provided", "obtain", "obtained", "enable", "enables",
    "allow", "allows", "allowed", "require", "requires", "required",
    "performance", "comparison", "paradigms", "model", "models", "abstract",
    "introduction", "conclusion", "conclusions", "methodology", "experiments",
    "experimental", "setup", "overview", "training", "inference", "evaluation",
    "discussion", "references", "acknowledgments", "acknowledgment",
}

PAT_PAREN_DEF = re.compile(
    r"\b([A-Z][A-Za-z0-9\-/]*(?:\s+(?:[A-Za-z0-9\-/]+|of|for|and|in|on|to)){1,5})\s*\(([A-Z][A-Za-z0-9\-]{1,12})\)"
)
PAT_BI_PAREN = re.compile(
    r"([\u4e00-\u9fff]{2,14})\s*[（(]\s*([A-Za-z][A-Za-z0-9\-\s]{2,40})\s*[)）]"
    r"|([A-Za-z][A-Za-z0-9\-\s]{2,40})\s*[（(]\s*([\u4e00-\u9fff]{2,14})\s*[)）]"
)
PAT_ACRONYM = re.compile(r"\b([A-Z]{2,}[A-Za-z0-9\-]*)\b")
PAT_HYPHEN = re.compile(r"\b([A-Za-z]{2,}(?:-[A-Za-z0-9]{2,}){1,3})\b")
PAT_NP = re.compile(r"\b([A-Za-z][a-z0-9\-]{2,}(?:\s+[A-Za-z][a-z0-9\-]{2,}){1,2})\b")
PAT_CJK_TERM = re.compile(r"[\u4e00-\u9fff]{2,8}")
PAT_SEC_CODE = re.compile(r"^[IVXLC]+-[A-Z0-9]+$")
CJK_EDGE_STOP = set("的了在和与及或对将把由从为是中上下内外等该本其这那各每可并被而向于到")

GENERIC_ACRONYMS = {
    "THE", "AND", "FOR", "WITH", "FROM", "THIS", "THAT", "URL", "PDF", "DOI",
    "HTTP", "HTTPS", "USA", "IEEE", "CVPR", "ICCV", "ECCV", "NEURIPS", "ICLR",
    "AAAI", "IJCAI", "FIG", "TABLE", "VOL", "NO", "PP", "ET", "AL", "ED",
    "ABSTRACT", "INTRODUCTION", "CONCLUSION", "CONCLUSIONS", "METHODOLOGY",
    "EXPERIMENTS", "EXPERIMENTAL", "PERFORMANCE", "COMPARISON", "PARADIGMS",
    "MODEL", "MODELS", "OVERVIEW", "TRAINING", "INFERENCE", "EVALUATION",
    "DISCUSSION", "REFERENCES", "APPENDIX", "ACKNOWLEDGMENTS", "ALGORITHM",
}


def _norm_key(term):
    return re.sub(r"\s+", " ", term.strip().lower())


def _add_candidate(store, source_term, category, seg, locked_target="", do_not_translate=False, aliases=None, related_terms=None, priority_boost=0):
    term = re.sub(r"\s+", " ", source_term.strip())
    if len(term) < 2 or len(term) > 80:
        return
    key = _norm_key(term)
    if key in EN_STOP:
        return
    if key not in store:
        store[key] = {
            "term_id": "",
            "source_term": term,
            "aliases": [],
            "related_terms": [],
            "category": category,
            "locked_target": locked_target,
            "allowed_variants": [],
            "do_not_translate": do_not_translate,
            "status": "locked" if locked_target else "candidate",
            "freq": 0,
            "sections": [],
            "evidence_ids": [],
            "source_pages": [],
            "_score": 0,
        }
    entry = store[key]
    entry["freq"] += 1
    entry["_score"] += 1 + priority_boost
    if seg["kind"] in ("title", "abstract", "heading", "caption"):
        entry["_score"] += 2
    sec = seg.get("section") or seg["kind"]
    if sec not in entry["sections"]:
        entry["sections"].append(sec)
    for eid in (seg.get("evidence_ids") or [])[:4]:
        if eid not in entry["evidence_ids"] and len(entry["evidence_ids"]) < 12:
            entry["evidence_ids"].append(eid)
    for p in (seg.get("source_pages") or []):
        if p not in entry["source_pages"]:
            entry["source_pages"].append(p)
    for al in (aliases or []):
        if al and al not in entry["aliases"] and _norm_key(al) != key:
            entry["aliases"].append(al)
    for rel in (related_terms or []):
        if rel and rel not in entry["related_terms"] and _norm_key(rel) != key:
            entry["related_terms"].append(rel)


def extract_candidates(segments, max_terms=60):
    store = {}
    ngram_counts = Counter()
    ngram_segs = defaultdict(list)

    for seg in segments:
        if seg["kind"] == "reference" and seg.get("translate_mode") == "keep_verbatim":
            continue
        txt = seg.get("source_text", "")
        if not txt:
            continue

        # 1. Parenthetical acronym definitions: "Stereo Depth Network (SDN)"
        for m in PAT_PAREN_DEF.finditer(txt):
            full_phrase, acr = m.group(1).strip(), m.group(2).strip()
            if acr not in GENERIC_ACRONYMS and len(full_phrase.split()) >= 2:
                _add_candidate(store, full_phrase, "acronym_definition", seg, related_terms=[acr], priority_boost=5)
                _add_candidate(store, acr, "acronym", seg, locked_target=acr, do_not_translate=True, related_terms=[full_phrase], priority_boost=4)

        # 2. Bilingual parenthetical pairs
        for m in PAT_BI_PAREN.finditer(txt):
            if m.group(1) and m.group(2):
                zh, en = m.group(1).strip(), m.group(2).strip()
            else:
                en, zh = m.group(3).strip(), m.group(4).strip()
            _add_candidate(store, en, "bilingual_pair", seg, locked_target=zh, priority_boost=6)

        # 3. Standalone technical acronyms
        for m in PAT_ACRONYM.finditer(txt):
            acr = m.group(1)
            if acr.upper() in GENERIC_ACRONYMS or len(acr) > 15 or acr.isdigit() or PAT_SEC_CODE.match(acr):
                continue
            if not re.fullmatch(r"[IVXLC]+", acr):
                _add_candidate(store, acr, "acronym", seg, locked_target=acr, do_not_translate=True, priority_boost=1)

        # 4. Hyphenated technical compounds
        for m in PAT_HYPHEN.finditer(txt):
            hw = m.group(1).strip("-")
            if not hw or "-" not in hw:
                continue
            parts = [p.lower() for p in hw.split("-")]
            if all(p not in EN_STOP for p in parts) and not re.search(r"\d", hw):
                ngram_counts[hw.lower()] += 1
                ngram_segs[hw.lower()].append((hw, seg))

        # 5. Multi-word English noun phrases
        for m in PAT_NP.finditer(txt):
            cand = m.group(1).strip("-")
            if cand.endswith("-") or cand.startswith("-"):
                continue
            words = cand.split()
            lows = [w.lower().strip("-") for w in words]
            if not all(lows) or lows[0] in EN_STOP or lows[-1] in EN_STOP:
                continue
            if sum(1 for w in lows if w in EN_STOP) > 0:
                continue
            key = " ".join(lows)
            ngram_counts[key] += 1
            ngram_segs[key].append((cand, seg))

        # 6. Recurring CJK domain terms (for ZH->EN translation)
        if re.search(r"[\u4e00-\u9fff]", txt):
            cjk_bad_chars = set("的了是在和与及或个每至进以把将被由从为中上下内外等该本其这那各一二三四五六七八九十")
            for span in re.findall(r"[\u4e00-\u9fff]{2,12}", txt):
                for n in range(2, min(8, len(span) + 1)):
                    for i in range(0, len(span) - n + 1):
                        sub = span[i:i + n]
                        if sub[0] in CJK_EDGE_STOP or sub[-1] in CJK_EDGE_STOP:
                            continue
                        if any(c in cjk_bad_chars for c in sub):
                            continue
                        ngram_counts[sub] += 1
                        ngram_segs[sub].append((sub, seg))

    # Suppress truncated CJK substrings subsumed by a longer superstring of similar frequency
    cjk_keys = [k for k in ngram_counts if re.search(r"[\u4e00-\u9fff]", k)]
    cjk_drop = set()
    for k in cjk_keys:
        if any(k != s and k in s and ngram_counts[s] >= max(2, int(0.6 * ngram_counts[k])) for s in cjk_keys):
            cjk_drop.add(k)
    for k in cjk_drop:
        ngram_counts.pop(k, None)

    for key, cnt in ngram_counts.items():
        min_cnt = 3 if re.search(r"[\u4e00-\u9fff]", key) else 2
        if cnt < min_cnt:
            # Allow single-occurrence terms only if in title/abstract/heading
            if not any(seg["kind"] in ("title", "abstract", "heading") for _, seg in ngram_segs[key]):
                continue
        rep_surface = Counter(s for s, _ in ngram_segs[key]).most_common(1)[0][0]
        cat = "cjk_domain_term" if re.search(r"[\u4e00-\u9fff]", rep_surface) else "domain_phrase"
        for _, seg in ngram_segs[key]:
            _add_candidate(store, rep_surface, cat, seg, priority_boost=1)

    ranked = sorted(
        store.values(),
        key=lambda e: (-e["_score"], -e["freq"], -len(e["sections"]), e["source_term"]),
    )
    selected = []
    for idx, item in enumerate(ranked[:max_terms], 1):
        item.pop("_score", None)
        item["term_id"] = f"T-{idx:03d}"
        item["source_pages"] = sorted(item["source_pages"])
        selected.append(item)
    return selected


def _load_external_glossary(paths):
    items = []
    for p_str in paths:
        p = Path(p_str)
        if not p.is_file():
            continue
        if p.suffix.lower() == ".json":
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            rows = data.get("terms", data) if isinstance(data, dict) else data
            if isinstance(rows, dict):
                for k, v in rows.items():
                    items.append({"source_term": k, "locked_target": str(v)})
            elif isinstance(rows, list):
                for r in rows:
                    if isinstance(r, dict) and r.get("source_term"):
                        items.append(r)
        elif p.suffix.lower() in (".tsv", ".csv"):
            delim = "\t" if p.suffix.lower() == ".tsv" else ","
            with p.open(encoding="utf-8-sig", newline="") as f:
                for r in csv.DictReader(f, delimiter=delim):
                    src = r.get("source_term") or r.get("source") or r.get("en") or r.get("term")
                    tgt = r.get("locked_target") or r.get("target") or r.get("zh") or r.get("translation") or ""
                    if src:
                        items.append({
                            "source_term": src.strip(),
                            "locked_target": tgt.strip(),
                            "category": r.get("category", "supplied"),
                            "aliases": [x.strip() for x in (r.get("aliases") or "").split(";") if x.strip()],
                            "allowed_variants": [x.strip() for x in (r.get("allowed_variants") or "").split(";") if x.strip()],
                            "do_not_translate": str(r.get("do_not_translate", "")).lower() in ("1", "true", "yes"),
                        })
    return items


def merge_glossary(candidates, external_items):
    by_key = {_norm_key(c["source_term"]): c for c in candidates}
    for ext in external_items:
        src = str(ext.get("source_term") or "").strip()
        if not src:
            continue
        k = _norm_key(src)
        tgt = str(ext.get("locked_target") or ext.get("target_term") or "").strip()
        dnt = bool(ext.get("do_not_translate", False))
        if dnt and not tgt:
            tgt = src
        if k in by_key:
            cur = by_key[k]
            if tgt:
                cur["locked_target"] = tgt
                cur["status"] = "locked_by_case" if ext.get("_from_case") else "locked"
            if ext.get("aliases"):
                cur["aliases"] = list(dict.fromkeys(cur["aliases"] + list(ext["aliases"])))
            if ext.get("allowed_variants"):
                cur["allowed_variants"] = list(dict.fromkeys(cur.get("allowed_variants", []) + list(ext["allowed_variants"])))
            if dnt:
                cur["do_not_translate"] = True
        else:
            by_key[k] = {
                "term_id": f"T-{len(by_key) + 1:03d}",
                "source_term": src,
                "aliases": list(ext.get("aliases") or []),
                "category": ext.get("category") or "supplied",
                "locked_target": tgt,
                "allowed_variants": list(ext.get("allowed_variants") or []),
                "do_not_translate": dnt,
                "status": "locked" if tgt else "candidate",
                "freq": 0,
                "sections": [],
                "evidence_ids": [],
                "source_pages": [],
            }
    terms = list(by_key.values())
    for i, t in enumerate(terms, 1):
        t["term_id"] = f"T-{i:03d}"
    return terms


def write_glossary_outputs(terms, out_json, out_tsv=None, out_md=None):
    payload = {
        "schema_version": "literature-translation-glossary/v1",
        "total_terms": len(terms),
        "locked_count": sum(1 for t in terms if t.get("status") in ("locked", "locked_by_case") and t.get("locked_target")),
        "candidate_count": sum(1 for t in terms if not t.get("locked_target")),
        "terms": terms,
    }
    Path(out_json).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if out_tsv:
        with Path(out_tsv).open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, delimiter="\t")
            w.writerow(["term_id", "source_term", "locked_target", "status", "category", "freq", "do_not_translate", "aliases", "allowed_variants", "source_pages", "evidence_ids"])
            for t in terms:
                w.writerow([
                    t["term_id"], t["source_term"], t.get("locked_target", ""),
                    t["status"], t.get("category", ""), t.get("freq", 0),
                    t.get("do_not_translate", False),
                    ";".join(t.get("aliases", [])),
                    ";".join(t.get("allowed_variants", [])),
                    ",".join(str(p) for p in t.get("source_pages", [])),
                    ",".join(t.get("evidence_ids", [])[:6]),
                ])
    if out_md:
        lines = [
            "# Terminology Glossary",
            "",
            f"- total_terms: {payload['total_terms']} | locked: {payload['locked_count']} | unlocked_candidates: {payload['candidate_count']}",
            "",
            "| ID | Source Term | Locked Target | Status | Freq | Pages | Evidence |",
            "|---|---|---|---|---:|---|---|",
        ]
        for t in terms:
            tgt = t.get("locked_target") or "*[pending lock]*"
            pages = ",".join(str(p) for p in t.get("source_pages", [])) or "-"
            eids = ",".join(t.get("evidence_ids", [])[:4]) or "-"
            lines.append(f"| {t['term_id']} | {t['source_term']} | {tgt} | {t['status']} | {t.get('freq', 0)} | {pages} | {eids} |")
        Path(out_md).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return payload


def main():
    ap = argparse.ArgumentParser(description="Build, merge, or lock terminology glossary.")
    ap.add_argument("--segments", required=True, help="segments.json from extract_segments.py")
    ap.add_argument("--work", default="/app/work")
    ap.add_argument("--case-context", default=None)
    ap.add_argument("--apply-locks", default=None, help="JSON/TSV/CSV file with source_term -> locked_target")
    ap.add_argument("--max-terms", type=int, default=60)
    args = ap.parse_args()

    work = Path(args.work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    seg_doc = json.loads(Path(args.segments).read_text(encoding="utf-8-sig"))
    segments = seg_doc.get("segments", [])

    glossary_json = work / "glossary.json"
    if args.apply_locks and glossary_json.is_file():
        existing = json.loads(glossary_json.read_text(encoding="utf-8-sig")).get("terms", [])
        ext = _load_external_glossary([args.apply_locks])
        terms = merge_glossary(existing, ext)
    else:
        candidates = extract_candidates(segments, max_terms=args.max_terms)
        ext_paths = []
        ctx_path = Path(args.case_context) if args.case_context else (work / "case_context.json")
        if ctx_path.is_file():
            ctx = json.loads(ctx_path.read_text(encoding="utf-8-sig"))
            ext_paths.extend(ctx.get("glossary_sources") or [])
        ext = _load_external_glossary(ext_paths)
        for item in ext:
            item["_from_case"] = True
        if args.apply_locks:
            ext.extend(_load_external_glossary([args.apply_locks]))
        terms = merge_glossary(candidates, ext)

    summary = write_glossary_outputs(
        terms,
        glossary_json,
        out_tsv=work / "glossary.tsv",
        out_md=work / "glossary.md",
    )
    print(json.dumps({
        "ok": True,
        "glossary_json": str(glossary_json),
        "glossary_tsv": str(work / "glossary.tsv"),
        "total_terms": summary["total_terms"],
        "locked_count": summary["locked_count"],
        "candidate_count": summary["candidate_count"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
