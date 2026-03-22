"""
Google Drive / Docs API wrapper for the CV workflow agent.

Responsibilities:
  1. Build authenticated Drive + Docs API clients.
  2. Copy the correct template into the target folder.
  3. Fill every placeholder via Docs API batchUpdate (replaceAllText).
  4. Return the final Google Doc URL.

Auth priority:
  1. SA impersonation via GOOGLE_IMPERSONATE_SA env var (recommended — no key file needed).
     Requires: user has `roles/iam.serviceAccountTokenCreator` on the SA.
  2. Service account key file via GOOGLE_SERVICE_ACCOUNT_KEY_PATH env var.
  3. Application Default Credentials (gcloud auth application-default login with Drive scopes).
"""

from __future__ import annotations

import os

from google.oauth2 import service_account
from google.auth import default as google_default_auth
from google.auth import impersonated_credentials
from googleapiclient.discovery import build

# ── Constants ─────────────────────────────────────────────────────────────────

HEBREW_TEMPLATE_ID = "10D_IrhJzXYDNjzZ_BdPQwaW51Uzv1ew_hN-kOC0Q1n0"
ENGLISH_TEMPLATE_ID = "1wvtJ_ygvdAVoHLyTbevyZEjW0ErPXTod3MRsuu8_mLI"
TARGET_FOLDER_ID = "114TRD3XV3A1qbId_9iqg1FCI8qhQEQOy"

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
]

# Placeholder tokens present in both templates
PLACEHOLDERS = [
    "{{CANDIDATE_NAME}}",
    "{{PHONE}}",
    "{{EMAIL}}",
    "{{SUMMARY}}",
    "{{EXPERIENCE}}",
    "{{EDUCATION}}",
    "{{CORE_SKILLS}}",
    "{{LANGUAGE}}",
    "{{MILITARY}}",
    "{{ADDITIONAL_SECTIONS}}",
]

# Section headers: placeholder → (hebrew_header, english_header)
# None means no standalone header exists for that placeholder.
SECTION_HEADERS: dict[str, tuple[str | None, str | None]] = {
    "{{SUMMARY}}":              (None, None),
    "{{EXPERIENCE}}":           ("ניסיון תעסוקתי",        "Work Experience"),
    "{{EDUCATION}}":            ("השכלה והכשרה מקצועית",   "Education & Training"),
    "{{CORE_SKILLS}}":          ("כישורים ומיומנויות",     "Skills"),
    "{{LANGUAGE}}":             ("שפות",                   "Languages"),
    "{{MILITARY}}":             ("שירות צבאי",             "Military Service"),
    "{{ADDITIONAL_SECTIONS}}":  (None, None),
}

# Phone/email are embedded inside labelled lines; replace the whole line when empty.
LINE_PREFIXED: dict[str, tuple[str, str]] = {
    "{{PHONE}}":  ('מספר טלפון: {{PHONE}}', "Phone: {{PHONE}}"),
    "{{EMAIL}}":  ('דוא"ל: {{EMAIL}}',       "Email: {{EMAIL}}"),
}

# Personal-details section header (removed only when both phone AND email are empty)
PERSONAL_HEADER_HE = "פרטים אישיים"
PERSONAL_HEADER_EN = "Personal Details:"


# ── Auth ──────────────────────────────────────────────────────────────────────

def _get_credentials():
    """Return Google credentials scoped for Drive + Docs.

    Auth priority:
      1. SA impersonation (GOOGLE_IMPERSONATE_SA env var) — no key file needed.
         Source credentials come from ADC (cloud-platform scope) + iam token creator role.
      2. Service account key file (GOOGLE_SERVICE_ACCOUNT_KEY_PATH env var).
      3. Application Default Credentials with Drive scopes (requires re-auth with Drive scope).
    """
    # 1. SA impersonation — preferred for local dev and Cloud Run
    sa_to_impersonate = os.getenv("GOOGLE_IMPERSONATE_SA")
    if sa_to_impersonate:
        source_credentials, _ = google_default_auth(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        return impersonated_credentials.Credentials(
            source_credentials=source_credentials,
            target_principal=sa_to_impersonate,
            target_scopes=SCOPES,
            lifetime=3600,
        )

    # 2. Service account key file
    key_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_KEY_PATH")
    if key_path and os.path.isfile(key_path):
        return service_account.Credentials.from_service_account_file(
            key_path, scopes=SCOPES
        )

    # 3. Application Default Credentials (must have Drive scopes)
    credentials, _ = google_default_auth(scopes=SCOPES)
    return credentials


def _build_clients():
    credentials = _get_credentials()
    drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
    docs = build("docs", "v1", credentials=credentials, cache_discovery=False)
    return drive, docs


# ── Core helpers ──────────────────────────────────────────────────────────────

def _copy_template(drive, template_id: str, title: str) -> str:
    """Copy a template file into the target folder and return the new file ID."""
    body = {
        "name": title,
        "parents": [TARGET_FOLDER_ID],
    }
    response = drive.files().copy(
        fileId=template_id,
        body=body,
        fields="id",
        supportsAllDrives=True,
    ).execute()
    return response["id"]


def _build_replace_request(placeholder: str, value: str) -> dict:
    """Build a single replaceAllText request for the Docs API."""
    return {
        "replaceAllText": {
            "containsText": {
                "text": placeholder,
                "matchCase": True,
            },
            "replaceText": value or "",
        }
    }


def _fill_placeholders(docs, doc_id: str, values: dict[str, str]) -> None:
    """Replace placeholder tokens that have content; skip line-prefixed ones (handled separately)."""
    requests = []
    for placeholder in PLACEHOLDERS:
        if placeholder in LINE_PREFIXED:
            # These are handled by _remove_empty_sections together with their label prefix.
            value = values.get(placeholder, "")
            he_line, en_line = LINE_PREFIXED[placeholder]
            # Replace the full labelled line with "label: value" when value present,
            # or with "" when value is absent (entire line disappears).
            if value:
                requests.append(_build_replace_request(he_line, f"{he_line.split('{{')[0]}{value}"))
                requests.append(_build_replace_request(en_line, f"{en_line.split('{{')[0]}{value}"))
            else:
                requests.append(_build_replace_request(he_line, ""))
                requests.append(_build_replace_request(en_line, ""))
        else:
            requests.append(_build_replace_request(placeholder, values.get(placeholder, "")))
    docs.documents().batchUpdate(
        documentId=doc_id,
        body={"requests": requests},
    ).execute()


def _remove_empty_sections(docs, doc_id: str, values: dict[str, str], language: str) -> None:
    """For every placeholder whose value is empty, also erase its section header.

    This ensures that sections with no content are fully removed from the document
    rather than leaving behind orphaned header lines.
    """
    requests = []
    is_hebrew = language == "hebrew"

    for placeholder, (he_header, en_header) in SECTION_HEADERS.items():
        value = values.get(placeholder, "")
        if value:
            continue  # Section has content — keep header
        header = he_header if is_hebrew else en_header
        if header:
            requests.append(_build_replace_request(header, ""))

    # Remove personal-details section header if both phone and email are absent
    phone_empty = not values.get("{{PHONE}}", "").strip()
    email_empty = not values.get("{{EMAIL}}", "").strip()
    if phone_empty and email_empty:
        header = PERSONAL_HEADER_HE if is_hebrew else PERSONAL_HEADER_EN
        requests.append(_build_replace_request(header, ""))

    if requests:
        docs.documents().batchUpdate(
            documentId=doc_id,
            body={"requests": requests},
        ).execute()


def _apply_list_formatting(docs, doc_id: str) -> None:
    """Convert every paragraph that starts with '•' into a proper Google Docs list item.

    Two-pass approach (two batchUpdate calls) to avoid index-shifting issues:
      Pass 1 — apply createParagraphBullets to all identified paragraphs.
      Pass 2 — strip the now-redundant '• ' text prefix with replaceAllText.
    """
    doc = docs.documents().get(documentId=doc_id).execute()

    bullet_ranges: list[tuple[int, int]] = []
    for element in doc.get("body", {}).get("content", []):
        para = element.get("paragraph")
        if not para:
            continue
        text = "".join(
            r.get("textRun", {}).get("content", "")
            for r in para.get("elements", [])
        )
        if text.lstrip().startswith("•"):
            start = element.get("startIndex", 0)
            end = element.get("endIndex", 0)
            bullet_ranges.append((start, end))

    if not bullet_ranges:
        return

    # Pass 1: apply list formatting (does not change character indices)
    docs.documents().batchUpdate(
        documentId=doc_id,
        body={
            "requests": [
                {
                    "createParagraphBullets": {
                        "range": {
                            "startIndex": start,
                            "endIndex": end - 1,  # exclude trailing newline
                        },
                        "bulletPreset": "BULLET_DISC_CIRCLE_SQUARE",
                    }
                }
                for start, end in bullet_ranges
            ]
        },
    ).execute()

    # Pass 2: remove the "• " text prefix now that the list glyph is applied
    docs.documents().batchUpdate(
        documentId=doc_id,
        body={"requests": [_build_replace_request("• ", "")]},
    ).execute()


# ── Public API ────────────────────────────────────────────────────────────────

def create_cv_google_doc(
    language: str,
    candidate_name: str,
    phone: str,
    email: str,
    summary: str,
    experience: str,
    education: str,
    core_skills: str,
    languages: str,
    military: str,
    additional_sections: str,
) -> str:
    """
    Copy the correct CV template, fill all placeholders, and return the Google Doc URL.

    All text fields must contain VERBATIM content from the CV — never summarized.

    Args:
        language:            "hebrew" or "english"
        candidate_name:      Full name of the candidate
        phone:               Phone number
        email:               Email address
        summary:             Professional summary paragraph(s) verbatim
        experience:          Full work experience with all bullets verbatim
        education:           All education and certifications verbatim
        core_skills:         Comma-separated skills list
        languages:           Languages spoken
        military:            Military service details, or ""
        additional_sections: ALL remaining CV sections verbatim, or ""

    Returns:
        Google Doc URL string, e.g. "https://docs.google.com/document/d/{id}"
    """
    drive, docs = _build_clients()

    template_id = HEBREW_TEMPLATE_ID if language == "hebrew" else ENGLISH_TEMPLATE_ID
    doc_title = f"{candidate_name}_CV"

    doc_id = _copy_template(drive, template_id, doc_title)

    placeholder_values = {
        "{{CANDIDATE_NAME}}": candidate_name,
        "{{PHONE}}": phone,
        "{{EMAIL}}": email,
        "{{SUMMARY}}": summary,
        "{{EXPERIENCE}}": experience,
        "{{EDUCATION}}": education,
        "{{CORE_SKILLS}}": core_skills,
        "{{LANGUAGE}}": languages,
        "{{MILITARY}}": military,
        "{{ADDITIONAL_SECTIONS}}": additional_sections,
    }

    _fill_placeholders(docs, doc_id, placeholder_values)
    _remove_empty_sections(docs, doc_id, placeholder_values, language)
    _apply_list_formatting(docs, doc_id)

    return f"https://docs.google.com/document/d/{doc_id}"
