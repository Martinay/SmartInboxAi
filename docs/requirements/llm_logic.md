# LLM Logic

## Provider
All calls go through `litellm.acompletion` with model `gpt-4o-mini` (temperature 0.2).

## Input
The LLM receives:
- A system prompt defining extraction rules
- The document text (first 3 pages, max 4000 chars)
- The current list of archive subfolder paths

## Structured Output Schema
Enforced via `response_format` with `json_schema` (strict mode, `additionalProperties: false`):

```json
{
  "year": "YYYY",
  "month": "MM",
  "day": "DD",
  "title": "Max_Four_Words",
  "suggested_category": "path/to/folder",
  "is_new_category": false,
  "alternative_1": "existing/path",
  "alternative_2": "another/existing/path"
}
```

All 8 fields are required.

## Key Rules (from system prompt)
- Date defaults to today if not recognizable
- Title: max 4 words, underscores instead of spaces, no special chars
- `suggested_category`: best-matching existing path, or a new path if none fits
- `is_new_category`: `true` only when the suggested path does not exist in the list
- `alternative_1` / `alternative_2`: must be existing paths from the list
- If fewer than 2 categories exist, the best match is used for both alternatives

## Self-Improving Correction Rules
When a user corrects a wrongly moved file (or overrides an AI suggestion in the frontend/ntfy):
1. `synthesize_correction_rule` distills a concise 1-sentence German rule plus 3–8 distinctive lowercase keywords (falling back deterministically to keyword extraction if no API key is configured or the LLM call fails).
2. Rules are stored persistently in `/app/data/state.json` via `StateStore` and can be inspected, manually added, or deleted in the **AI Memory** tab.
3. For each new incoming PDF, `StateStore.select_relevant_rules(text, categories)` ranks matching rules by keyword/token overlap and injects them into `analyze_with_llm` as high-priority instructions.
