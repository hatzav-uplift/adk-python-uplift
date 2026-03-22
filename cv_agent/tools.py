"""
ADK tool functions for the CV workflow agent.

Tools:
  1. download_cv_from_url  — download PDF/DOCX from a GCS URL and extract text
  2. fix_hebrew_text_spacing — fix spacing artefacts from Hebrew PDF extraction
  3. create_cv_google_doc  — copy template, fill placeholders, return Google Doc URL
"""

from __future__ import annotations

import io
import os
import re
import unicodedata

import httpx

from .google_docs_service import create_cv_google_doc as _create_doc


# ── Tool 1: Download CV from GCS URL ─────────────────────────────────────────

def download_cv_from_url(url: str) -> str:
    """Download a CV file from a GCS URL and extract its text content.

    Supports PDF (.pdf) and Word (.docx) files. The GCS bucket is private;
    authentication is handled automatically via Application Default Credentials
    or a service account key (GOOGLE_SERVICE_ACCOUNT_KEY_PATH in .env).

    Args:
        url: Direct GCS URL, e.g.
             https://storage.googleapis.com/uplift-workflows-data/hms/.../cv.pdf

    Returns:
        The full extracted text of the CV, or an error message starting with
        "Error:" if something went wrong.
    """
    try:
        headers = _build_gcs_auth_headers()
        with httpx.Client(follow_redirects=True, timeout=60) as client:
            response = client.get(url, headers=headers)
            response.raise_for_status()

        content_type = response.headers.get("content-type", "")
        url_lower = url.lower()

        if "pdf" in content_type or url_lower.endswith(".pdf"):
            return _extract_pdf_text(response.content)
        elif "word" in content_type or "officedocument" in content_type or url_lower.endswith(".docx"):
            return _extract_docx_text(response.content)
        else:
            # Try PDF first, then DOCX as fallback
            try:
                return _extract_pdf_text(response.content)
            except Exception:
                return _extract_docx_text(response.content)

    except Exception as e:
        return f"Error: Failed to download or extract CV — {e}"


def _build_gcs_auth_headers() -> dict:
    """Build Authorization headers for GCS.

    Auth priority:
      1. Service account key file (GOOGLE_SERVICE_ACCOUNT_KEY_PATH env var)
      2. gcloud CLI token (`gcloud auth print-access-token`)
      3. Application Default Credentials
      4. Unauthenticated (public buckets only)
    """
    import subprocess

    # 1. Service account key
    key_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_KEY_PATH")
    if key_path and os.path.isfile(key_path):
        try:
            import google.auth.transport.requests
            from google.oauth2 import service_account
            creds = service_account.Credentials.from_service_account_file(
                key_path,
                scopes=["https://www.googleapis.com/auth/devstorage.read_only"],
            )
            auth_request = google.auth.transport.requests.Request()
            creds.refresh(auth_request)
            return {"Authorization": f"Bearer {creds.token}"}
        except Exception:
            pass

    # 2. gcloud CLI token (works when `gcloud auth login` has been run)
    try:
        result = subprocess.run(
            ["gcloud", "auth", "print-access-token"],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0 and result.stdout.strip():
            return {"Authorization": f"Bearer {result.stdout.strip()}"}
    except Exception:
        pass

    # 3. Application Default Credentials
    try:
        import google.auth
        import google.auth.transport.requests
        creds, _ = google.auth.default()
        auth_request = google.auth.transport.requests.Request()
        creds.refresh(auth_request)
        if creds.token:
            return {"Authorization": f"Bearer {creds.token}"}
    except Exception:
        pass

    # 4. No auth — will work only for public buckets
    return {}


def _extract_pdf_text(content: bytes) -> str:
    """Extract text from PDF bytes using pypdf."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    pages = []
    for page in reader.pages:
        text = page.extract_text() or ""
        pages.append(text)
    return "\n".join(pages)


def _extract_docx_text(content: bytes) -> str:
    """Extract text from DOCX bytes using python-docx."""
    import docx

    doc = docx.Document(io.BytesIO(content))
    paragraphs = [para.text for para in doc.paragraphs if para.text.strip()]
    return "\n".join(paragraphs)


# ── Tool 2: Fix Hebrew text spacing ──────────────────────────────────────────

def fix_hebrew_text_spacing(text: str) -> str:
    """Fix spacing artefacts that occur when Hebrew text is extracted from PDFs.

    Google Docs PDFs sometimes drop spaces between Hebrew words during text
    extraction, producing runs of Hebrew characters that belong to separate
    words. This function detects those runs and re-inserts spaces.

    Hebrew Unicode range: U+0590–U+05FF (also includes niqqud / cantillation).

    Args:
        text: Raw extracted CV text, potentially with missing spaces.

    Returns:
        The same text with spacing artefacts corrected.
    """
    # Hebrew Unicode block: \u0590-\u05ff
    # Adds a space between a Hebrew character followed immediately (no space)
    # by another Hebrew character when a word boundary is expected.
    # Strategy: insert space before a Hebrew char when preceded by a
    # Hebrew char and the combined bigram is not a known niqqud pair.

    HEBREW_RE = re.compile(r"[\u0590-\u05ff]")

    if not HEBREW_RE.search(text):
        # No Hebrew — return as-is
        return text

    # Insert space between consecutive Hebrew "word" characters when there
    # is no whitespace between them but a natural word break is implied.
    # We detect this as: Hebrew letter → (optional niqqud/cantillation) → Hebrew letter
    # without any intervening space or punctuation.
    fixed = re.sub(
        r"([\u05d0-\u05ea\u05f0-\u05f4])([\u0591-\u05c7]*)([\u05d0-\u05ea\u05f0-\u05f4])",
        _insert_space_if_needed,
        text,
    )

    # Collapse any double spaces introduced
    fixed = re.sub(r"  +", " ", fixed)
    return fixed


def _insert_space_if_needed(match: re.Match) -> str:
    """Return the matched Hebrew bigram, inserting a space only when appropriate."""
    left, niqqud, right = match.group(1), match.group(2), match.group(3)
    # Niqqud/cantillation marks (U+0591-U+05C7) are part of the same word — no space
    if niqqud:
        return f"{left}{niqqud}{right}"
    # Two adjacent Hebrew base letters without any diacritic → likely two words merged
    return f"{left} {right}"


# ── Tool 3: Create CV Google Doc ──────────────────────────────────────────────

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
    """Create a formatted CV Google Doc from the appropriate template.

    Copies the correct Hebrew or English template into the shared Drive folder,
    fills all placeholders with the candidate's data, and returns the URL.

    ALL text fields must be provided in the ORIGINAL language of the CV —
    never translate Hebrew content to English or vice versa.
    ALL text must be VERBATIM from the CV — never summarized or shortened.

    Args:
        language:            Language of the CV — must be "hebrew" or "english"
        candidate_name:      Full name of the candidate
        phone:               Phone number
        email:               Email address
        summary:             Full professional summary paragraph(s), verbatim
        experience:          Full work experience with ALL bullet points verbatim
        education:           All education and certifications verbatim
        core_skills:         Comma-separated skills list
        languages:           Languages spoken
        military:            Military service details, or "" if none
        additional_sections: ALL remaining CV sections not covered above, verbatim.
                             Each section with its title, separated by blank lines.
                             Use "" if there are no additional sections.

    Returns:
        Google Doc URL string, or an error message starting with "Error:".
    """
    try:
        url = _create_doc(
            language=language,
            candidate_name=candidate_name,
            phone=phone,
            email=email,
            summary=summary,
            experience=experience,
            education=education,
            core_skills=core_skills,
            languages=languages,
            military=military,
            additional_sections=additional_sections,
        )
        return url
    except Exception as e:
        return f"Error: Failed to create Google Doc — {e}"
