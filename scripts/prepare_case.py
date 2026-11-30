#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Resolve actual case inputs, glossary overrides, translation scope, and runtime tools."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys

DOC_KEYS = (
    "pdf", "paper", "paper_path", "file", "file_path", "input",
    "input_path", "material", "document", "pdf_path", "source",
    "source_path", "path", "doc", "doc_path", "markdown", "text_path",
)
TEXT_INLINE_KEYS = (
    "source_text", "text", "content", "document_text", "article",
    "passage", "paragraphs", "manuscript",
)
GLOSSARY_KEYS = ("glossary", "terminology", "terms", "glossary_path", "terms_path")
TASK_KEYS = ("task", "prompt", "instruction", "question", "description")
SUPPORTED_EXTS = (".pdf", ".md", ".markdown", ".txt", ".tex")


def _doc_candidates(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() in DOC_KEYS and isinstance(v, str) and v.lower().endswith(SUPPORTED_EXTS):
                yield v
            if isinstance(v, (dict, list)):
                yield from _doc_candidates(v)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, str) and v.lower().endswith(SUPPORTED_EXTS):
                yield v
            else:
                yield from _doc_candidates(v)


def _looks_supplemental(path_str):
    name = Path(path_str).name.lower()
    return bool(re.search(r"(^|[-_])supp|appendix|appendices|supplementary|si[-_0-9]", name))


def _looks_glossary_file(path_obj):
    name = path_obj.name.lower()
    return (
        path_obj.suffix.lower() in (".json", ".csv", ".tsv")
        and any(tok in name for tok in ("glossary", "terminology", "terms", "dict"))
    )


def _map_path(original, input_dir, maps):
    candidates = [(Path(original), "declared_path")]
    norm = original.replace("\\", "/")
    for old, new in sorted(maps, key=lambda m: -len(m[0])):
        old_n = old.replace("\\", "/").rstrip("/")
        if norm == old_n or norm.startswith(old_n + "/"):
            candidates.append((Path(new) / norm[len(old_n):].lstrip("/"), "explicit_path_map"))
    if norm.startswith("/input/"):
        candidates.append((input_dir / norm[len("/input/"):], "input_directory_map"))
    if not Path(original).is_absolute():
        candidates.append((input_dir / original, "relative_to_case"))
    for path_obj, reason in candidates:
        if path_obj.is_file():
            return str(path_obj.resolve()), reason
    return None, None


def resolve_materials(case, input_dir, maps, work_dir):
    """Resolve source document (PDF/MD/TXT/inline text) and optional glossary files."""
    attempts = []
    found = {}
    for original in _doc_candidates(case):
        if original.startswith(("http://", "https://")):
            attempts.append({"original": original, "status": "remote_url_not_downloaded"})
            continue
        resolved, reason = _map_path(original, input_dir, maps)
        if resolved:
            found[resolved] = {
                "source_path": resolved,
                "original_source_path": original,
                "source_kind": Path(resolved).suffix.lower().lstrip("."),
                "resolution": reason,
            }
        else:
            attempts.append({"original": original, "status": "not_found"})

    if not found:
        for ext in SUPPORTED_EXTS:
            scanned = sorted(
                (p for p in Path(input_dir).iterdir()
                 if p.is_file() and p.suffix.lower() == ext and p.name.lower() != "task.md"
                 and not _looks_glossary_file(p)),
                key=lambda p: -p.stat().st_size,
            )
            for p in scanned:
                key = str(p.resolve())
                found[key] = {
                    "source_path": key,
                    "original_source_path": str(p),
                    "source_kind": p.suffix.lower().lstrip("."),
                    "resolution": "input_dir_scan",
                }
            if found:
                break

    # Fallback: inline text / paragraphs inside case.json
    if not found and isinstance(case, dict):
        lower = {k.lower(): k for k in case if isinstance(k, str)}
        for k in TEXT_INLINE_KEYS:
            actual = lower.get(k)
            val = case.get(actual) if actual else None
            if isinstance(val, str) and val.strip():
                inline_path = (work_dir / "inline_source.txt").resolve()
                inline_path.write_text(val, encoding="utf-8")
                found[str(inline_path)] = {
                    "source_path": str(inline_path),
                    "original_source_path": f"case.json:{actual}",
                    "source_kind": "txt",
                    "resolution": "inline_case_text",
                }
                break
            if isinstance(val, list) and val:
                joined = "\n\n".join(
                    item.get("text", "") if isinstance(item, dict) else str(item)
                    for item in val
                ).strip()
                if joined:
                    inline_path = (work_dir / "inline_source.txt").resolve()
                    inline_path.write_text(joined, encoding="utf-8")
                    found[str(inline_path)] = {
                        "source_path": str(inline_path),
                        "original_source_path": f"case.json:{actual}",
                        "source_kind": "txt",
                        "resolution": "inline_case_paragraphs",
                    }
                    break

    if not found:
        raise FileNotFoundError(
            "no source PDF/text/markdown found in case.json or input_dir; "
            "use --path-map OLD=NEW or --source; attempts=" + json.dumps(attempts, ensure_ascii=False)
        )

    materials = list(found.values())
    multiple = len(materials) > 1
    if not multiple:
        primary = materials[0]
    else:
        non_supp = [m for m in materials if not _looks_supplemental(m["source_path"])]
        pool = non_supp or materials
        primary = max(pool, key=lambda m: Path(m["source_path"]).stat().st_size)
        for extra in materials:
            if extra is not primary:
                attempts.append({"original": extra["original_source_path"], "status": "multiple_sources; kept in source_paths"})

    # Check pre-supplied glossary
    glossary_sources = []
    if isinstance(case, dict):
        for k in GLOSSARY_KEYS:
            if k in case and case[k]:
                v = case[k]
                if isinstance(v, str):
                    resolved, _ = _map_path(v, input_dir, maps)
                    if resolved:
                        glossary_sources.append(resolved)
                elif isinstance(v, (list, dict)):
                    cg_path = (work_dir / "case_glossary_inline.json").resolve()
                    cg_path.write_text(json.dumps(v, ensure_ascii=False, indent=2), encoding="utf-8")
                    glossary_sources.append(str(cg_path))
    for p in sorted(Path(input_dir).iterdir()):
        if p.is_file() and _looks_glossary_file(p):
            rp = str(p.resolve())
            if rp not in glossary_sources:
                glossary_sources.append(rp)

    return primary, attempts, materials, multiple, glossary_sources


def read_task(inp, case):
    """task.md first; fall back to common case.json keys; honest 'missing'."""
    task_path = inp / "task.md"
    if task_path.is_file():
        return task_path.read_text(encoding="utf-8-sig"), "task.md"
    lower = {k.lower(): k for k in case if isinstance(k, str)}
    for key in TASK_KEYS:
        actual = lower.get(key)
        if actual and isinstance(case.get(actual), str) and case[actual].strip():
            return case[actual], "case.json:" + actual
    return "", "missing"


def infer_translation_spec(task_text, case):
    """Infer target/source language and explicit directives without overriding user intent."""
    combined = (task_text or "") + "\n" + json.dumps(
        {k: case.get(k) for k in ("source_lang", "target_lang", "direction", "language", "scope") if isinstance(case, dict) and k in case},
        ensure_ascii=False,
    )
    src_lang = case.get("source_lang") if isinstance(case, dict) else None
    tgt_lang = case.get("target_lang") if isinstance(case, dict) else None
    if not tgt_lang:
        if re.search(r"译成英文|翻译为英文|英译|translate\s+into\s+english|to\s+english|zh\s*[-–>]+\s*en", combined, re.I):
            src_lang = src_lang or "zh"
            tgt_lang = "en"
        else:
            src_lang = src_lang or "en"
            tgt_lang = "zh"
    return {
        "source_lang": src_lang or "auto",
        "target_lang": tgt_lang,
        "bilingual_requested": bool(re.search(r"双语|对照|bilingual|parallel", combined, re.I)) or True,
        "translate_references": bool(re.search(r"翻译参考文献|translate\s+references", combined, re.I)),
    }


def main():
    ap = argparse.ArgumentParser(description="Resolve input material, glossary, task, and runtime tools.")
    ap.add_argument("--input", default="/input")
    ap.add_argument("--work", default="/app/work")
    ap.add_argument("--output", default="/app/output")
    ap.add_argument("--path-map", action="append", default=[])
    ap.add_argument("--source", "--pdf", dest="source", default=None)
    args = ap.parse_args()

    inp = Path(args.input).resolve()
    work = Path(args.work).resolve()
    output = Path(args.output).resolve()
    work.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)

    try:
        case_path = inp / "case.json"
        if not case_path.is_file():
            raise FileNotFoundError(f"missing case.json under {inp}")
        case = json.loads(case_path.read_text(encoding="utf-8-sig"))
        task, task_source = read_task(inp, case)

        maps = []
        for v in args.path_map:
            if "=" not in v:
                raise ValueError("--path-map requires OLD=NEW")
            maps.append(tuple(v.split("=", 1)))

        if args.source:
            p = Path(args.source).resolve()
            if not p.is_file():
                raise FileNotFoundError(str(p))
            primary = {
                "source_path": str(p),
                "original_source_path": None,
                "source_kind": p.suffix.lower().lstrip("."),
                "resolution": "explicit_source",
            }
            attempts, materials, multiple, glossary_sources = [], [primary], False, []
        else:
            primary, attempts, materials, multiple, glossary_sources = resolve_materials(case, inp, maps, work)

        pymupdf = None
        try:
            import pymupdf as pm
            pymupdf = list(pm.version)
        except ImportError:
            try:
                import fitz as pm
                pymupdf = list(pm.version)
            except ImportError:
                pass

        context = {
            "status": "ready",
            "case_id": case.get("case_id") or case.get("id"),
            "case_path": str(case_path),
            "task_path": str(inp / "task.md"),
            "task_source": task_source,
            "input_dir": str(inp),
            "work_dir": str(work),
            "output_dir": str(output),
            **primary,
            "pdf_path": primary["source_path"] if primary["source_kind"] == "pdf" else None,
            "source_paths": [m["source_path"] for m in materials],
            "multiple_sources_detected": multiple,
            "glossary_sources": glossary_sources,
            "resolution_attempts": attempts,
            "translation_spec": infer_translation_spec(task, case),
            "output_contract": case.get("output_contract"),
            "task": task,
            "runtime": {
                "python": sys.version,
                "executable": sys.executable,
                "pymupdf": pymupdf,
                "tools": {k: shutil.which(k) for k in ("pdftotext", "pdfinfo", "pdftoppm", "tesseract")},
            },
        }
        (work / "case_context.json").write_text(json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(context, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        result = {
            "case_id": None,
            "status": "failed",
            "error": "input_resolution_failed",
            "uncertainty": [str(exc)],
            "sources": [],
            "evidence": [],
            "bilingual_paragraphs": [],
            "change_log": ["prepare_case.py could not resolve actual inputs"],
        }
        (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
