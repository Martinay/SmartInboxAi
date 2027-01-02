"""Data models for SmartInboxAI.

Uses Pydantic for validated, typed representations of LLM output,
activity logs, correction rules, and REST API payloads.
"""

from typing import Literal

from pydantic import BaseModel, Field


class DocumentMetadata(BaseModel):
    """Structured metadata extracted from a document by the LLM.

    All eight fields are required by the JSON-schema enforced via
    ``response_format`` in the LLM call.
    """

    year: str
    month: str
    day: str
    title: str
    suggested_category: str
    is_new_category: bool
    alternative_1: str
    alternative_2: str


class ActivityRecord(BaseModel):
    """Represents a document lifecycle event displayed in the frontend."""

    id: str
    timestamp: str
    filename: str
    original_filename: str = ""
    status: Literal[
        "auto_filed",
        "pending",
        "filed_by_user",
        "corrected",
        "rejected",
        "error",
    ]
    category: str = ""
    previous_category: str = ""
    message: str = ""
    text_excerpt: str = ""
    metadata: DocumentMetadata | None = None


class CorrectionRule(BaseModel):
    """A learned sorting rule distilled from a user correction or manual entry."""

    id: str
    created_at: str
    source_filename: str = ""
    wrong_category: str = ""
    correct_category: str
    rule: str
    keywords: list[str] = Field(default_factory=list)
    user_note: str = ""
    text_excerpt: str = ""


class PendingDecisionRequest(BaseModel):
    """Payload for resolving a pending decision from the web frontend."""

    action: Literal["create", "alt1", "alt2", "custom", "reject"]
    target_category: str | None = None
    new_filename: str | None = None
    learn: bool = True
    user_note: str = ""


class CorrectFileRequest(BaseModel):
    """Payload for moving/renaming an archived file and teaching the system."""

    current_category: str = ""
    filename: str
    target_category: str
    new_filename: str | None = None
    user_note: str = ""
    learn: bool = True
    remove_empty_source: bool = False


class ManualRuleRequest(BaseModel):
    """Payload for creating a sorting rule manually from AI Memory."""

    correct_category: str
    wrong_category: str = ""
    rule: str
    keywords: list[str] = Field(default_factory=list)


class ErrorActionRequest(BaseModel):
    """Payload for retrying, manually filing, or deleting an error document."""

    filename: str
    action: Literal["retry", "move", "delete"]
    target_category: str | None = None
