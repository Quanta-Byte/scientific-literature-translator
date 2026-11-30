# Scientific Literature Translator (`scientific-literature-translator`)

A Skill package for **terminology-locked, paragraph-aligned, evidence-traceable scientific literature translation and automated quality auditing** (`EN <-> ZH`), supporting multi-column academic PDFs, Markdown, and plain-text manuscripts.

Entry point: [SKILL.md](SKILL.md). Installation directory (`SKILL_DIR`) is independent of `/input`, `/app/work`, and `/app/output`.

## Included Files

- `SKILL.md`: End-to-end execution workflow for coding/research agents inside a 64-request / 900-second budget.
- `requirements.txt`: Python dependency specification (`pymupdf>=1.24,<3`, plus optional system Poppler/Tesseract).
- `scripts/prepare_case.py`: Resolves `case.json`, `task.md`, source documents (`.pdf`, `.md`, `.txt`, `.tex`, inline JSON text), pre-supplied glossaries (`.json`/`.csv`/`.tsv`), language direction, and runtime dependencies; supports `--path-map OLD=NEW`.
- `scripts/layout.py`, `scripts/parse_pdf.py`: Layout-aware dual-engine PDF parser (`pymupdf` primary, `pdftotext` fallback, optional `tesseract` 300 DPI OCR) preserving reading order across 1/2/3+ columns, tables, captions, formulas (with PNG previews), footnotes, references, and line-level `(page, bbox, block_id)` locators.
- `scripts/extract_segments.py`: Reconstructs logical translation segments (`segments.json`), performs hyphenation repair and cross-column/cross-page sentence continuation merging (`cross_boundary_merged`), and extracts protected tokens (`citations`, `cross_refs`, `numbers_units`, `urls_dois`).
- `scripts/build_glossary.py`: Extracts acronym definitions, bilingual pairs, domain noun phrases, and technical symbols; merges case glossaries and applies term locks (`glossary.json`, `glossary.tsv`, `glossary.md`).
- `scripts/chunk_for_translation.py`: Splits segments into budget-safe chunks (`chunks/chunk_*.json`) carrying active locked terms, trailing context from the prior chunk, and protected tokens; `--merge` reassembles `translations.json` in exact segment order.
- `scripts/verify_translation.py`: Audits completeness, per-section terminology consistency rate, numbers/units/percentages, `[N]` citations, `Fig./Table/Eq.` cross-references, negation/conditional cues, and untranslated/placeholder leaks; produces `translation_audit.json`, `translation_audit.md`, and optional `--compare-baseline` metrics.
- `scripts/make_result.py`: Writes `bilingual_document.md`, `glossary.md`, `glossary.json`, `translation_audit.md`, copies formula previews, and builds schema-compliant `result.json` (unwrapping `extra_fields.json` and mapping flexible `output_contract` field names).
- `scripts/validate_result.py`: Validates `output_contract` schema types, `case_id`, `evidence[]` uniqueness/page/bbox bounds, `evidence_ids` closure across all outputs, and preview file existence.
- `examples/`: Synthetic minimal example (`case.json`, `task.md`, `sample_paper.md`, `sample_bilingual_output.md`).

## Quick Start

```bash
SKILL_DIR=/path/to/submission
python3 "$SKILL_DIR/scripts/prepare_case.py" --input /input --work /app/work --output /app/output
python3 "$SKILL_DIR/scripts/extract_segments.py" --context /app/work/case_context.json --work /app/work --engine auto
python3 "$SKILL_DIR/scripts/build_glossary.py" --segments /app/work/segments.json --work /app/work
# Review glossary.tsv and lock target terms:
python3 "$SKILL_DIR/scripts/build_glossary.py" --segments /app/work/segments.json --work /app/work --apply-locks /app/work/glossary_locks.json
python3 "$SKILL_DIR/scripts/chunk_for_translation.py" --segments /app/work/segments.json --glossary /app/work/glossary.json --work /app/work
# Agent translates chunks/chunk_NNN.json, then merges and audits:
python3 "$SKILL_DIR/scripts/chunk_for_translation.py" --segments /app/work/segments.json --work /app/work --merge
python3 "$SKILL_DIR/scripts/verify_translation.py" --segments /app/work/segments.json --glossary /app/work/glossary.json --translations /app/work/translations.json --work /app/work
python3 "$SKILL_DIR/scripts/make_result.py" --structured /app/work/structured.json --segments /app/work/segments.json --glossary /app/work/glossary.json --translations /app/work/translations.json --audit /app/work/translation_audit.json --case /input/case.json --out /app/output/result.json
python3 "$SKILL_DIR/scripts/validate_result.py" --result /app/output/result.json --case /input/case.json
```

## Glossary & Alignment Conventions

- **Glossary format**: `glossary.json` (`terms[]` with `term_id`, `source_term`, `locked_target`, `allowed_variants`, `aliases`, `do_not_translate`, `status`, `evidence_ids`, `source_pages`) or TSV/CSV (`source_term`, `locked_target`, `allowed_variants`, `aliases`, `do_not_translate`).
- **Paragraph IDs (`para_id`)**: `M-TITLE` (title), `M-ABS` (abstract), `H-NNN` (headings), `P-NNNN` (body paragraphs), `CAP-NNN` (captions), `TBL-NNN` (tables), `EQ-NNN` (formulas), `FN-NNN` (footnotes), `REF-NNN` (references).
- **Untranslated / Review Rules**: Display equations (`preserve_and_note`) and bibliography entries (`keep_verbatim` by default) are retained verbatim alongside previews/notes rather than rewritten; OCR or flagged segments are marked `needs_review` and listed in `manual_review_checklist`.

## Dependencies, Compatibility, and Limitations

- **Python**: Python 3.8+ (tested on Python 3.13.5).
- **PDF parsing**: `pymupdf>=1.24,<3` (tested on PyMuPDF 2.2 / MuPDF 1.28.6); Poppler (`pdftotext`, `pdfinfo`, `pdftoppm`) serves as fallback/preview renderer; optional `tesseract` (`eng`, `chi_sim`) handles image-only scanned pages.
- **Limitations**: Complex display formulas and rasterized/embedded-image tables cannot be reliably converted to LaTeX automatically; they are preserved with source bounding boxes/PNG previews and flagged `needs_review`. Encrypted PDFs fail explicitly with `password_required`. Negation/conditional auditing uses lexical cue heuristics and flags potential polarity omissions for human/Agent inspection rather than claiming semantic proof.
