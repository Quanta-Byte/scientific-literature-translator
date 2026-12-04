"""Prepare paragraph-aligned translation batches and audit returned drafts."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import unicodedata


KINDS = {"heading", "paragraph", "caption", "table_header", "table_cell", "equation", "reference", "gap"}
MARKER = re.compile(r"⟦S[0-9]+⟧")
ROW_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+"
UNIT = (
    r"%|‰|°[CF]|°|μmol/L|µmol/L|mmol/L|mg/mL|g/L|mg/kg|m/s|km/h|"
    r"mmHg|kPa|MPa|Pa|GHz|MHz|kHz|Hz|μmol|µmol|mmol|mol|"
    r"μM|µM|mM|nM|pM|μg|µg|mg|kg|ng|g|"
    r"μL|µL|mL|ml|L|μm|µm|nm|mm|cm|km|m|"
    r"μs|µs|ms|min|s|h|d|K|eV|keV|MeV|mV|kV|V|W|mW"
)
LITERAL = re.compile(
    rf"(?P<math>\$\$[\s\S]+?\$\$|(?<!\$)\$(?!\$)[^\n$]+?\$(?!\$)|"
    rf"\\\([\s\S]+?\\\)|\\\[[\s\S]+?\\\])"
    rf"|(?P<doi>\b10\.\d{{4,9}}/[\w./;()_:-]*[\w/])"
    rf"|(?P<author_cite>\([A-Z][A-Za-z'’\-]+(?:\s+et al\.)?,\s*(?:19|20)\d{{2}}[a-z]?\))"
    rf"|(?P<reference>\[\s*\d+[a-z]?(?:\s*[,;–—-]\s*\d+[a-z]?)*\s*\])"
    rf"|(?P<label>(?:\b(?i:fig(?:ure)?s?\.?|tables?|eq(?:uation)?s?\.?|"
    rf"sections?|appendix)|[图圖表]|公式|方程)\s*\(?[A-Z]?\d+(?:\.\d+)*[a-zA-Z]?\)?)"
    rf"|(?P<quantity>(?<![A-Za-z0-9_.])(?:[≤≥<>≈=]\s*)?[+−-]?(?:{NUMBER})"
    rf"(?:[eE][+−-]?\d+)?(?:[ \t]*(?:{UNIT})(?![A-Za-z]))?)"
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic_write(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
    ) as handle:
        handle.write(contents)
        temp_path = Path(handle.name)
    try:
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def write_json(path, payload):
    atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def require_string(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


def normalize_terms(terms):
    if not isinstance(terms, list):
        raise ValueError("terms must be a JSON array")
    normalized = []
    seen = set()
    for term in terms:
        if not isinstance(term, dict):
            raise ValueError("each glossary term must be an object")
        source = require_string(term.get("source"), "term.source").strip()
        target = require_string(term.get("target"), "term.target").strip()
        case_sensitive = term.get("case_sensitive", False)
        if not isinstance(case_sensitive, bool):
            raise ValueError(f"{source}: case_sensitive must be true or false")
        key = source.casefold()
        if key in seen:
            raise ValueError(f"duplicate glossary source: {source}")
        seen.add(key)
        entry = {"source": source, "target": target, "case_sensitive": case_sensitive}
        if term.get("origin"):
            entry["origin"] = require_string(term["origin"], f"{source}.origin")
        normalized.append(entry)
    return sorted(normalized, key=lambda term: -len(term["source"]))


def term_pattern(text):
    start = r"(?<![A-Za-z0-9_])" if text[0].isascii() and text[0].isalnum() else ""
    end = r"(?![A-Za-z0-9_])" if text[-1].isascii() and text[-1].isalnum() else ""
    phrase = r"\s+".join(re.escape(part) for part in text.split())
    return start + phrase + end


def term_hits(source, terms):
    hits = []
    claimed = []
    for term in terms:
        pattern = term_pattern(term["source"])
        flags = 0 if term["case_sensitive"] else re.IGNORECASE
        matches = [
            match.span() for match in re.finditer(pattern, source, flags)
            if all(match.end() <= start or match.start() >= end for start, end in claimed)
        ]
        if matches:
            hits.append({**term, "source_count": len(matches)})
            claimed.extend(matches)
    return hits


def prepare(args):
    document = read_json(args.blocks)
    if not isinstance(document, dict) or not isinstance(document.get("blocks"), list):
        raise ValueError("blocks input must be an object containing a blocks array")
    case_id = require_string(document.get("case_id"), "case_id")
    terms = normalize_terms(read_json(args.terms) if args.terms else [])
    rows, seen = [], set()
    for position, block in enumerate(document["blocks"], 1):
        if not isinstance(block, dict):
            raise ValueError(f"block {position} must be an object")
        row_id = require_string(block.get("id", f"P{position:04d}"), "block id")
        if not ROW_ID.fullmatch(row_id) or row_id in seen:
            raise ValueError(f"invalid or duplicate block id: {row_id}")
        seen.add(row_id)
        kind = block.get("kind", "paragraph")
        if not isinstance(kind, str) or kind not in KINDS:
            raise ValueError(f"{row_id}: unsupported block kind: {kind}")
        locator = block.get("locator")
        if not isinstance(locator, dict):
            raise ValueError(f"{row_id}: locator must be an object")
        require_string(locator.get("source"), f"{row_id}.locator.source")
        require_string(locator.get("anchor"), f"{row_id}.locator.anchor")
        pages = locator.get("pages", [])
        if not isinstance(pages, list) or any(type(page) is not int or page < 1 for page in pages):
            raise ValueError(f"{row_id}.locator.pages must contain one-based PDF page numbers")
        row = {"id": row_id, "kind": kind, "locator": locator}
        if kind == "gap":
            row["reason"] = require_string(block.get("reason"), f"{row_id}.reason")
            rows.append(row)
            continue
        source = require_string(block.get("source"), f"{row_id}.source")
        if "⟦" in source or "⟧" in source:
            raise ValueError(f"{row_id}: reserved marker brackets appear in source")
        protected = []

        def mask(literal, category):
            marker = f"⟦S{len(protected) + 1:03d}⟧"
            protected.append({"marker": marker, "literal": literal, "kind": category})
            return marker

        masked = (
            mask(source, "math") if kind == "equation"
            else LITERAL.sub(lambda match: mask(match[0], match.lastgroup), source)
        )
        row.update(
            source=source, source_sha256=hashlib.sha256(source.encode()).hexdigest(),
            masked=masked, protected=protected, terms=term_hits(source, terms),
        )
        rows.append(row)
    if not rows:
        raise ValueError("at least one source or gap block is required")
    if args.max_chars < 1:
        raise ValueError("max-chars must be positive")
    batch_number, batch, batch_size = 1, [], 0
    for row in rows:
        if row["kind"] == "gap":
            continue
        item = {key: row[key] for key in ("id", "kind", "locator", "masked", "terms", "protected")}
        size = len(item["masked"])
        if batch and batch_size + size > args.max_chars:
            write_json(args.work / "batches" / f"batch-{batch_number:03d}.json", batch)
            batch_number += 1
            batch, batch_size = [], 0
        batch.append(item)
        batch_size += size
    if batch:
        write_json(args.work / "batches" / f"batch-{batch_number:03d}.json", batch)
    plan = {"case_id": case_id, "terms": terms, "rows": rows, "batch_count": batch_number if batch else 0}
    write_json(args.work / "plan.json", plan)
    print(f"{len(rows)} source/gap rows; {plan['batch_count']} batches")


def drafts(path):
    records = {}
    duplicates = set()
    issues = []
    if not path.exists():
        return records, duplicates, issues
    for line_number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("draft record must be an object")
            row_id = require_string(record.get("id"), "id")
            require_string(record.get("translation"), "translation")
            notes = record.get("notes", [])
            if not isinstance(notes, list) or any(not isinstance(note, str) for note in notes):
                raise ValueError("notes must be an array of strings")
        except ValueError as exc:
            issues.append({"code": "invalid_draft_record", "at": line_number, "detail": str(exc)})
            continue
        if row_id in records:
            duplicates.add(row_id)
            continue
        records[row_id] = record
    return records, duplicates, issues


def literal_key(value, kind):
    if kind in {"math", "doi"}:
        return value
    value = unicodedata.normalize("NFKC", value).translate(str.maketrans({"−": "-", "μ": "µ"}))
    if kind == "label":
        match = re.search(r"\d+(?:\.\d+)*[A-Za-z]?", value)
        label = re.sub(r"[.()\s]", "", value[:match.start()]).lower()
        prefix = re.search(r"[A-Z]$", value[:match.start()])
        if prefix:
            label = label[:-1]
        if label.startswith("fig") or label in {"图", "圖"}:
            label = "figure"
        elif label.startswith("table") or label == "表":
            label = "table"
        elif label.startswith("eq") or label in {"公式", "方程"}:
            label = "equation"
        identifier = (prefix[0] if prefix else "") + match[0]
        return label + ":" + identifier
    return re.sub(r"\s+", "", value)


def literal_inventory(text):
    return Counter((match.lastgroup, literal_key(match[0], match.lastgroup)) for match in LITERAL.finditer(text))


def inventory_delta(want, actual):
    return [{"kind": kind, "literal": value, "count": count} for (kind, value), count in (want - actual).items()]


def inspect_draft(row, translation, direct):
    if direct:
        if row["kind"] == "equation":
            issues = [] if row["source"].strip() == translation.strip() else [{"code": "equation_text_changed"}]
            return translation, issues
        expected, observed = literal_inventory(row["source"]), literal_inventory(translation)
        missing, extra = inventory_delta(expected, observed), inventory_delta(observed, expected)
        issues = []
        if missing:
            issues.append({"code": "literal_missing", "expected": missing})
        if extra:
            issues.append({"code": "literal_added_or_changed", "observed": extra})
        return translation, issues

    by_marker = {item["marker"]: item["literal"] for item in row["protected"]}
    expected, observed = Counter(by_marker.keys()), Counter(MARKER.findall(translation))
    remainder = MARKER.sub(" ", translation)
    unrecognized = "⟦" in remainder or "⟧" in remainder
    if observed != expected or unrecognized:
        return None, [{
            "code": "marker_mismatch",
            "missing": dict(expected - observed),
            "extra_or_repeated": dict(observed - expected),
            "malformed": unrecognized,
        }]
    residual = literal_inventory(remainder)
    issues = []
    if residual:
        issues.append({"code": "new_literal_in_draft", "observed": inventory_delta(residual, Counter())})
    restored = MARKER.sub(lambda match: by_marker[match[0]], translation)
    return restored, issues


def markdown_text(value):
    return re.sub(r"([\\*_<>])", r"\\\1", value)


def render_markdown(case_id, rows):
    lines = [f"# Bilingual translation ({markdown_text(case_id)})", ""]
    for row in rows:
        loc = row["locator"]
        lines.extend((f"## {row['id']} · {markdown_text(loc['anchor'])}", ""))
        location = markdown_text(loc["source"])
        if loc.get("pages"):
            location += " · pages " + ", ".join(map(str, loc["pages"]))
        lines.extend((location, ""))
        if row["status"] == "source_gap":
            lines.extend((f"Source gap: {row['reason']}", ""))
            continue
        lines.extend(("**Source**", "", row["source"], "", "**Translation**", "",
                      row["translation"] or f"[{row['status']}]", ""))
        if row.get("notes"):
            lines.extend((f"**Notes** — {' / '.join(row['notes'])}", ""))
        if row["issues"]:
            lines.extend(("Checks: " + ", ".join(issue["code"] for issue in row["issues"]), ""))
    return "\n".join(lines)


def audit(args):
    plan = read_json(args.plan)
    records, duplicates, draft_issues = drafts(args.draft)
    source_ids = {row["id"] for row in plan["rows"] if row["kind"] != "gap"}
    for extra in sorted(records.keys() - source_ids):
        draft_issues.append({"id": extra, "code": "unknown_or_gap_id"})
    for repeated in sorted(duplicates):
        draft_issues.append({"id": repeated, "code": "duplicate_draft_id"})

    results = []
    term_counts = Counter()
    for row in plan["rows"]:
        row_id = row["id"]
        result = {key: row[key] for key in ("id", "kind", "locator")}
        if row["kind"] == "gap":
            results.append({**result, "status": "source_gap", "translation": None, "reason": row["reason"]})
            continue
        result.update(source=row["source"], source_sha256=row["source_sha256"], issues=[], translation=None)
        results.append(result)
        record = records.get(row_id)
        if not record or row_id in duplicates:
            result["status"] = "duplicate_draft" if row_id in duplicates else "untranslated"
            continue
        result["notes"] = record.get("notes", [])
        translation, issues = inspect_draft(row, record["translation"], args.literal_draft)
        if translation is None:
            result.update(status="needs_repair", issues=issues)
            continue
        for term in row["terms"]:
            term_counts["applicable_rows"] += 1
            preferred = term["target"]
            flags = 0 if term["case_sensitive"] else re.IGNORECASE
            if re.search(term_pattern(preferred), translation, flags):
                term_counts["matched_rows"] += 1
            else:
                issues.append({"code": "preferred_term_missing", "source": term["source"], "target": preferred})
        result.update(
            translation=translation, status="review" if issues else "checked",
            issues=issues, protected_count=len(row["protected"]),
        )

    counts = Counter(row["status"] for row in results)
    audit_report = {
        "case_id": plan["case_id"],
        "mode": "literal_comparison" if args.literal_draft else "marker_validation",
        "structural_checks_only": True,
        "rows_by_status": dict(sorted(counts.items())),
        "term_row_checks": {"applicable": term_counts["applicable_rows"], "matched": term_counts["matched_rows"]},
        "draft_issues": draft_issues,
        "follow_up": [
            {key: row[key] for key in ("id", "locator", "status", "issues", "reason") if key in row}
            for row in results if row["status"] != "checked"
        ],
    }
    write_json(args.out / "aligned-translation.json", {"case_id": plan["case_id"], "rows": results})
    atomic_write(args.out / "bilingual.md", render_markdown(plan["case_id"], results))
    write_json(args.out / "translation-audit.json", audit_report)
    print(json.dumps(audit_report["rows_by_status"], ensure_ascii=False))
    if args.strict and (draft_issues or any(status != "checked" for status in counts)):
        return 2
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    planning = commands.add_parser("prepare", help="turn source blocks into translation batches")
    planning.add_argument("--blocks", type=Path, required=True)
    planning.add_argument("--terms", type=Path)
    planning.add_argument("--work", type=Path, required=True)
    planning.add_argument("--max-chars", type=int, default=3600)
    planning.set_defaults(run=prepare)
    check = commands.add_parser("audit", help="restore source literals and audit independently by block")
    check.add_argument("--plan", type=Path, required=True)
    check.add_argument("--draft", type=Path, required=True)
    check.add_argument("--out", type=Path, required=True)
    check.add_argument("--literal-draft", action="store_true", help="audit a preexisting, unmasked translation")
    check.add_argument("--strict", action="store_true", help="return 2 if rows or drafts need follow-up")
    check.set_defaults(run=audit)
    args = parser.parse_args()
    try:
        return args.run(args)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        print(f"translation: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
