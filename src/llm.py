"""LLM analysis and self-improving rule synthesis for SmartInboxAI.

Uses ``litellm.acompletion`` with a strict JSON-schema response format
to enforce structured output.
"""

from collections import Counter
import json
import logging
import re

import litellm

from src.models import CorrectionRule, DocumentMetadata

logger = logging.getLogger("SmartInboxAI")

_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_?")
_WORD_RE = re.compile(r"[a-zA-ZäöüÄÖÜß0-9]{3,}")

_FALLBACK_STOPWORDS = frozenset(
    {
        "der", "die", "das", "und", "oder", "für", "von", "mit", "bei", "aus",
        "auf", "nach", "über", "unter", "durch", "wie", "was", "wer", "ein",
        "eine", "einer", "einem", "einen", "eines", "ist", "sind", "war",
        "wird", "werden", "hat", "haben", "nicht", "auch", "noch", "nur",
        "schon", "mehr", "sehr", "zur", "zum", "vom", "beim", "alle", "dies",
        "diese", "dieser", "dieses", "diesem", "diesen", "ihr", "ihre", "wir",
        "sie", "ich", "man", "bitte", "vielen", "dank", "geehrte", "herr",
        "frau", "datum", "seite", "eur", "pdf", "the", "and", "for", "with",
        "from", "this", "that", "your", "our", "have", "has", "was", "were",
        "are", "not", "but", "you", "all", "can", "will", "about", "into",
        "more", "per", "page", "date", "scan", "dokument", "document",
    }
)

SYSTEM_PROMPT = """\
Du bist ein Dokumentenmanagement-Assistent. Analysiere den folgenden Dokumenttext \
und extrahiere Metadaten. Antworte ausschließlich im vorgegebenen JSON-Format.

Regeln:
- "year", "month", "day": Datum des Dokuments im Format YYYY, MM, DD. \
Falls nicht erkennbar, verwende das heutige Datum.
- "title": Kurzer, beschreibender Titel (maximal 4 Wörter, keine Sonderzeichen, \
Leerzeichen durch Unterstriche ersetzen).
- "suggested_category": Der am besten passende Ordnerpfad aus der Kategorie-Liste. \
Falls keine passt, schlage einen NEUEN, sinnvollen Pfad vor. \
WICHTIG: Wenn ein existierender Ordner gewählt wird, muss der Pfad EXAKT so geschrieben \
werden, wie er in der Liste steht – gleiche Groß-/Kleinschreibung, gleiche Leerzeichen, \
keine Unterstriche einfügen oder entfernen.
- "is_new_category": true, wenn "suggested_category" NICHT in der Liste existiert; \
false, wenn er existiert.
- "alternative_1": Ein bestehender Ordnerpfad als erste Alternative. \
Muss EXAKT so geschrieben werden, wie er in der Kategorie-Liste steht.
- "alternative_2": Ein anderer bestehender Ordnerpfad als zweite Alternative. \
Muss EXAKT so geschrieben werden, wie er in der Kategorie-Liste steht.
- Falls gelernte Nutzer-Regeln angegeben sind, haben diese höchste Priorität.

Falls weniger als 2 Kategorien existieren, verwende den am besten passenden für beide Alternativen.\
"""

RULE_SYSTEM_PROMPT = """\
Du hilfst einem Dokumentenmanagement-System dabei, aus Benutzer-Korrekturen zu lernen.
Erstelle aus der Korrektur eine prägnante, verallgemeinerbare Sortierregel auf Deutsch \
und extrahiere 3 bis 8 charakteristische Schlüsselwörter (Kleinbuchstaben, z. B. Absender, \
Vertragsart, Behördenname, Dokumenttyp), anhand derer ähnliche künftige Dokumente erkannt \
werden können. Antworte ausschließlich im vorgegebenen JSON-Format.\
"""

JSON_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "year": {"type": "string", "description": "Year in YYYY format"},
        "month": {"type": "string", "description": "Month in MM format"},
        "day": {"type": "string", "description": "Day in DD format"},
        "title": {
            "type": "string",
            "description": "Short title, max 4 words, underscores instead of spaces",
        },
        "suggested_category": {
            "type": "string",
            "description": "Suggested folder path",
        },
        "is_new_category": {
            "type": "boolean",
            "description": "True if the category should be newly created",
        },
        "alternative_1": {
            "type": "string",
            "description": "First alternative existing category",
        },
        "alternative_2": {
            "type": "string",
            "description": "Second alternative existing category",
        },
    },
    "required": [
        "year",
        "month",
        "day",
        "title",
        "suggested_category",
        "is_new_category",
        "alternative_1",
        "alternative_2",
    ],
    "additionalProperties": False,
}

RULE_JSON_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "rule": {
            "type": "string",
            "description": "Concise 1-sentence generalizable sorting rule in German",
        },
        "keywords": {
            "type": "array",
            "items": {"type": "string"},
            "description": "3 to 8 distinctive lowercase keywords",
        },
    },
    "required": ["rule", "keywords"],
    "additionalProperties": False,
}


def _match_category(value: str, categories: list[str]) -> str:
    """Return the exact category from *categories* that best matches *value*.

    Uses case-insensitive + whitespace/underscore-normalised comparison so
    that LLM variations like ``TC_Mörsch`` still resolve to the real folder
    name ``Tc Mörsch``.  Returns *value* unchanged if no match is found
    (e.g. genuinely new category).
    """
    if not categories:
        return value

    def _normalise(s: str) -> str:
        return (
            s.replace("\\", "/")
            .strip("/")
            .lower()
            .replace("_", " ")
            .replace("-", " ")
            .strip()
        )

    norm_value = _normalise(value)

    # 1. Exact match (fast path).
    if value in categories:
        return value

    # 2. Normalised match.
    for cat in categories:
        if _normalise(cat) == norm_value:
            logger.debug(
                "Corrected LLM category %r → %r (normalised match)",
                value,
                cat,
            )
            return cat

    return value


def _build_fallback_rule(
    filename: str,
    text_excerpt: str,
    wrong_category: str,
    correct_category: str,
    user_note: str = "",
) -> tuple[str, list[str]]:
    """Deterministic fallback rule & keyword extractor when LLM is unavailable."""
    stem = _DATE_PREFIX_RE.sub("", filename.rsplit(".", 1)[0])
    keywords: list[str] = []
    seen: set[str] = set()

    def _add_kw(token: str) -> None:
        cleaned = token.strip().lower()
        if (
            len(cleaned) < 3
            or cleaned.isdigit()
            or cleaned in _FALLBACK_STOPWORDS
            or cleaned in seen
        ):
            return
        seen.add(cleaned)
        keywords.append(cleaned)

    for tok in _WORD_RE.findall(user_note):
        _add_kw(tok)
    for tok in _WORD_RE.findall(stem.replace("_", " ").replace("-", " ")):
        _add_kw(tok)

    if len(keywords) < 6 and text_excerpt:
        counts = Counter(
            tok.lower()
            for tok in _WORD_RE.findall(text_excerpt)
            if not tok.isdigit() and tok.lower() not in _FALLBACK_STOPWORDS
        )
        for tok, _ in counts.most_common(10):
            if len(keywords) >= 8:
                break
            _add_kw(tok)

    keywords = keywords[:8]

    note_clean = user_note.strip()
    if note_clean:
        rule_text = f"Dokumente wie '{note_clean}' nach '{correct_category}' ablegen"
    elif keywords:
        sample = ", ".join(keywords[:4])
        rule_text = (
            f"Dokumente mit Bezug zu {sample} nach '{correct_category}' ablegen"
        )
    else:
        rule_text = f"Ähnliche Dokumente wie '{filename}' nach '{correct_category}' ablegen"

    if wrong_category and wrong_category != correct_category:
        rule_text += f" (statt '{wrong_category}')"
    rule_text += "."

    return rule_text, keywords


async def synthesize_correction_rule(
    filename: str,
    text_excerpt: str,
    wrong_category: str,
    correct_category: str,
    *,
    user_note: str = "",
    api_key: str = "",
    model: str = "gpt-4o-mini",
) -> tuple[str, list[str]]:
    """Distill a generalizable sorting rule from a user correction.

    Falls back gracefully to deterministic keyword extraction if no API
    key is configured or the LLM call fails.
    """
    fallback_rule, fallback_keywords = _build_fallback_rule(
        filename,
        text_excerpt,
        wrong_category,
        correct_category,
        user_note=user_note,
    )

    if not api_key:
        return fallback_rule, fallback_keywords

    prompt_parts = [
        f"Dateiname: {filename}",
        f"Bisherige/falsche Kategorie: {wrong_category or '(keine)'}",
        f"Richtige Kategorie: {correct_category}",
    ]
    if user_note.strip():
        prompt_parts.append(f"Benutzerhinweis: {user_note.strip()}")
    if text_excerpt.strip():
        prompt_parts.append(f"Dokumenttext-Auszug:\n{text_excerpt[:2000]}")

    try:
        response = await litellm.acompletion(
            model=model,
            api_key=api_key,
            messages=[
                {"role": "system", "content": RULE_SYSTEM_PROMPT},
                {"role": "user", "content": "\n".join(prompt_parts)},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "correction_rule",
                    "strict": True,
                    "schema": RULE_JSON_SCHEMA,
                },
            },
            temperature=0.1,
        )
        content = response.choices[0].message.content
        parsed = json.loads(content)
        rule_text = str(parsed.get("rule", "")).strip() or fallback_rule
        raw_keywords = parsed.get("keywords", [])
        keywords = [
            str(k).strip().lower()
            for k in raw_keywords
            if str(k).strip()
        ]
        # Deduplicate preserving order
        deduped: list[str] = []
        seen: set[str] = set()
        for kw in keywords:
            if kw not in seen and len(kw) >= 2:
                seen.add(kw)
                deduped.append(kw)
        return rule_text, (deduped[:8] if deduped else fallback_keywords)
    except Exception as exc:
        logger.warning(
            "Rule synthesis via LLM failed for %s, using fallback: %s",
            filename,
            exc,
        )
        return fallback_rule, fallback_keywords


def _format_learned_rules(learned_rules: list[CorrectionRule]) -> str:
    lines = [
        "Gelernte Regeln aus früheren Nutzer-Korrekturen (STRIKT BEACHTEN):"
    ]
    for r in learned_rules:
        detail = f"- Zielordner '{r.correct_category}'"
        if r.wrong_category:
            detail += f" (NICHT '{r.wrong_category}')"
        detail += f": {r.rule}"
        if r.keywords:
            detail += f" [Schlüsselwörter: {', '.join(r.keywords)}]"
        lines.append(detail)
    return "\n".join(lines)


async def analyze_with_llm(
    text: str,
    categories: list[str],
    *,
    api_key: str,
    model: str = "gpt-5.4-nano",
    temperature: float = 0.2,
    max_text_chars: int = 4000,
    learned_rules: list[CorrectionRule] | None = None,
) -> DocumentMetadata:
    """Send document text, categories, and optional learned rules to the LLM.

    Returns a validated :class:`DocumentMetadata` instance.
    """
    categories_str = (
        "\n".join(f"- {c}" for c in categories)
        if categories
        else "- (keine Kategorien vorhanden)"
    )

    sections = [
        f"Dokumenttext:\n{text[:max_text_chars]}",
        f"Verfügbare Kategorien:\n{categories_str}",
    ]
    if learned_rules:
        sections.append(_format_learned_rules(learned_rules))

    user_message = "\n\n".join(sections)

    response = await litellm.acompletion(
        model=model,
        api_key=api_key,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_message},
        ],
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "document_metadata",
                "strict": True,
                "schema": JSON_SCHEMA,
            },
        },
        temperature=temperature,
    )

    content = response.choices[0].message.content
    metadata = DocumentMetadata(**json.loads(content))

    # Correct category fields to match real folder names exactly.
    metadata.suggested_category = _match_category(
        metadata.suggested_category, categories
    )
    metadata.alternative_1 = _match_category(metadata.alternative_1, categories)
    metadata.alternative_2 = _match_category(metadata.alternative_2, categories)

    # Enforce consistency with existing categories in both directions.
    metadata.is_new_category = metadata.suggested_category not in categories

    logger.info("LLM analysis completed: %s", metadata.model_dump())
    return metadata
