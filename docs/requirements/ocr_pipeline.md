# OCR Pipeline

## Processing Steps

Each supported document entering `/app/inbox` goes through this pipeline (as an async task). Supported extensions are PDF, DOCX, XLS, XLSX, PPT, PPTX, ODT, ODS, and ODP (case-insensitive).

1. **Stability check** – Poll file size every 3s, require 3 consecutive identical readings before proceeding. Prevents processing partially-written files from NAS transfers.

   Office files are rendered by headless LibreOffice (Writer, Calc, or Impress) into a temporary PDF using an isolated profile. All analysis and OCR operate on that rendering, including spreadsheet print pages and presentation slides. The editable source file is retained for filing, downloads, and error recovery.

2. **Text detection** – `pypdf.PdfReader` checks the first 3 pages for extractable text. Substantial invisible text layers with very few common German or English words are flagged for re-OCR. Visible digital text is retained.

3. **OCR (if needed)** – Invoked via `asyncio.create_subprocess_exec`:
   ```
   ocrmypdf -l eng+deu --rotate-pages --skip-text <input> <output>
   ```
   `--rotate-pages` corrects scan orientation and `--skip-text` preserves existing text layers. Flagged pages use `--redo-ocr --pages` to replace their hidden text. A re-OCR result replaces the source only if the affected pages show improved text quality. The OCR'd file replaces the input PDF in-place (the temporary rendering for Office files).

4. **Text extraction** – `pypdf` reads text from the first 3 pages (configurable via `MAX_TEXT_PAGES`). The text is truncated to 4000 chars before sending to the LLM.

5. **Preview generation** – `pdf2image.convert_from_path` renders page 1 as JPEG (150 DPI, quality 85). Attached to ntfy push notifications for decision requests.

6. **Category scan** – `os.walk(/app/archive)` builds a fresh list of all subfolder paths (relative), excluding blacklisted names. This runs before every LLM call to pick up any changes.

7. **LLM analysis** – See `llm_logic.md`.

8. **Rename** – File is renamed to `{YYYY}-{MM}-{DD}_{Title}{extension}`, keeping its original format. Title is sanitized (alphanumeric + underscores only).

9. **Route** – Based on `is_new_category`:
   - `false` → move directly to `/app/archive/{suggested_category}/`, send ✅ text notification
   - `true` → move to `/app/pending/`, send photo + action buttons via ntfy push notification

## Error Handling
Any exception during processing:
- Moves the file to `/app/error/`
- Sends an ntfy error notification with the exception message (priority: high)
- Never crashes the main loop
