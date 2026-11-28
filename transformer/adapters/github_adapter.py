"""
github_adapter.py — GitHub public API source adapter.

Extracts from: GET /users/{username} and GET /users/{username}/repos
Languages used across repos → proxy for technical skills.

Uses the public REST API with optional authentication through GITHUB_TOKEN.

Confidence notes:
  - Profile fields (name, bio, location): 0.75 (self-reported, unstructured bio)
  - Languages: 0.65 (proxy signal — not a skills list)
  - Repos/pinned: not used (too noisy)
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

try:
    import requests
    _REQUESTS_AVAILABLE = True
except ImportError:
    _REQUESTS_AVAILABLE = False

from transformer.adapters.base import SourceAdapter
from transformer.models.canonical import RawExtraction
from transformer.normalizers.email import extract_emails_from_text, normalize_email
from transformer.normalizers.url import extract_github_username, normalize_url

_GITHUB_API_BASE = "https://api.github.com"
_MAX_REPOS = 30          # Limit to avoid too many API calls
_RETRY_BACKOFF = [1, 2, 4]   # seconds


class GitHubAdapter(SourceAdapter):
    source_type = "github"
    BASE_CONFIDENCE = 0.75

    def __init__(self, github_url: str):
        self.github_url = github_url
        username = extract_github_username(github_url)
        self.username = username.lower() if username else None
        self.source_id = f"github:{self.username or 'unknown'}"
        token = os.environ.get("GITHUB_TOKEN")
        self._headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            self._headers["Authorization"] = f"Bearer {token}"

    def extract(self) -> List[RawExtraction]:
        self.failure = None
        if not _REQUESTS_AVAILABLE:
            return self._fail("requests library not installed")

        if not self.username:
            return self._fail("Expected a GitHub profile URL", url=self.github_url)

        profile = self._fetch_user_profile()
        if profile is None:
            return self._fail("Could not load GitHub profile", username=self.username)
        if profile.get("type", "User") != "User":
            return self._fail("GitHub profile is not a person", username=self.username)

        languages = self._fetch_languages()
        if languages is None:
            self._report_failure("Could not load GitHub repositories", username=self.username)
            languages = {}

        extraction = self._build_extraction(profile, languages)
        self._info("Extraction complete", username=self.username, languages=len(languages))
        return [extraction]

    # ------------------------------------------------------------------

    def _fetch_user_profile(self) -> Optional[Dict[str, Any]]:
        url = f"{_GITHUB_API_BASE}/users/{self.username}"
        resp = self._get(url)
        if resp is None:
            return None
        if resp.status_code == 404:
            self._warn("GitHub user not found", username=self.username)
            return None
        if resp.status_code != 200:
            self._warn("GitHub API error", status=resp.status_code, username=self.username)
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _fetch_languages(self) -> Optional[Dict[str, int]]:
        """Aggregate repository sizes by language. Return None if the request fails."""
        repos_url = f"{_GITHUB_API_BASE}/users/{self.username}/repos"
        params = {"per_page": _MAX_REPOS, "sort": "pushed", "type": "owner"}
        resp = self._get(repos_url, params=params)
        if resp is None or resp.status_code != 200:
            return None

        try:
            repos = resp.json()
        except ValueError:
            return None
        if not isinstance(repos, list):
            return None

        aggregated: Dict[str, int] = {}
        for repo in repos:
            if not isinstance(repo, dict) or repo.get("fork"):
                continue   # Skip forks — not the user's own code
            lang = repo.get("language")
            size = repo.get("size")
            if isinstance(lang, str) and lang and type(size) is int and size >= 0:
                # Repository size is a rough signal, grouped by primary language.
                aggregated[lang] = aggregated.get(lang, 0) + size

        return aggregated

    def _build_extraction(
        self, profile: Dict[str, Any], languages: Dict[str, int]
    ) -> RawExtraction:
        warnings = []

        # Bio may contain multiple emails — extract all
        def text(field: str) -> str:
            value = profile.get(field)
            return value.strip() if isinstance(value, str) else ""

        bio = text("bio")
        emails_from_bio = self._extract_emails_from_text(bio)

        # GitHub profile email (may be None if user hides it)
        profile_email, _ = normalize_email(text("email"))
        emails: List[str] = []
        if profile_email:
            emails.append(profile_email)
        emails.extend(e for e in emails_from_bio if e not in emails)

        # Location
        location_raw = text("location") or None

        # Links
        blog, _ = normalize_url(text("blog"))
        links: Dict[str, str] = {
            "github": f"https://github.com/{self.username}",
        }
        if blog:
            links["portfolio"] = blog

        # Skills from languages — ordered by aggregated repository size
        skill_names = [
            lang for lang, _ in sorted(languages.items(), key=lambda x: -x[1])
        ]
        if not skill_names:
            warnings.append("no_languages_found")

        # Headline from bio
        headline = bio.strip()[:200] if bio else None

        # Company
        company = text("company").removeprefix("@").strip()
        experience = []
        if company:
            experience.append({
                "company": company,
                "title": "",
                "start": None,
                "end": None,
                "is_current": True,
                "summary": None,
            })

        return RawExtraction(
            source_id=self.source_id,
            source_type=self.source_type,
            extracted_at=datetime.now(timezone.utc),
            base_confidence=self.BASE_CONFIDENCE,
            full_name=text("name") or None,
            emails=emails,
            phones=[],
            location_raw=location_raw,
            headline=headline,
            skills_raw=skill_names,
            experience=experience,
            links=links,
            warnings=warnings,
            record_key=self.username.lower(),
            # Other addresses in free text may belong to someone else.
            identity_emails=[profile_email] if profile_email else [],
        )

    def _get(self, url: str, params: Optional[dict] = None):
        """HTTP GET with retry + exponential backoff."""
        for attempt, wait in enumerate(_RETRY_BACKOFF):
            try:
                resp = requests.get(url, headers=self._headers, params=params, timeout=10)
            except requests.exceptions.RequestException as e:
                self._warn("Request failed", url=url, error=str(e), attempt=attempt + 1)
            else:
                retry_after = resp.headers.get("Retry-After")
                if resp.status_code != 429 and not (resp.status_code == 403 and retry_after):
                    return resp
                if retry_after:
                    try:
                        wait = max(0, int(retry_after))
                    except ValueError:
                        pass
                self._warn("Rate limited", retry_after=wait, attempt=attempt + 1)
                if wait > 30:
                    return resp

            if attempt + 1 < len(_RETRY_BACKOFF):
                time.sleep(wait)
        return None

    @staticmethod
    def _extract_emails_from_text(text: str) -> List[str]:
        return extract_emails_from_text(text)
