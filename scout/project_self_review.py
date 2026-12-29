"""Bounded first-party documentation discovery for public GitHub leads."""

import asyncio
import json
import re
import time
from urllib.parse import urlsplit

from .control import transaction
from .project_discovery import AI_TOPIC, Project, ProjectBacklog, repository_url
from .research_progress import reviewable_url
from .research import Candidate, ResearchFailure, Source
from .research_transport import public_request

MAX_EXCERPT = 1800
MAX_README_BYTES = 80_000
MIN_STARS = 100
LIFETIME = 14 * 86400
REVISION = re.compile(r"[0-9a-f]{40}")
PERMISSIVE_SPDX = frozenset({
    "MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "Unlicense", "0BSD", "CC0-1.0",
})
LIKELY_AI_REPO = re.compile(r"(?:^|[-_.])(?:ai|llm|ollama|whisper|diffusion|mcp|agent|rag)(?:$|[-_.])", re.I)
NICHE_OR_LEGACY_REPO = re.compile(
    r"(?:^|/)(?:unity-mcp|blender-[a-z0-9-]+|cpp-3d-[a-z0-9-]+|open-3d-skills|awesome-[a-z0-9-]+-skills|"
    r"mediapipe|metagpt|motion-design-skill|papercraft)$",
    re.I,
)
README_MIT = re.compile(
    r"\]\((?:\./)?LICENSE\)|SPDX-License-Identifier:\s*MIT\b|"
    r"licen[cs]ed under (?:the )?MIT licen[cs]e|(?:^|\n)\s*MIT licen[cs]e\s*(?:\n|$)", re.I
)
CONFLICTING_TERMS = re.compile(
    r"all rights reserved|not licen[cs]ed under|(?:CC[- ]BY|creative commons|no redistribution|no AI training|non.commercial|proprietary)"
    r"|\b(?:readme|docs|documentation)\b[^.\n]{0,100}\b(?:separate|different|excluded|except|not covered|not licensed|only)\b"
    r"|\b(?:excludes?|except|does not cover|does not apply to)\b[^.\n]{0,100}\b(?:readme|docs|documentation)\b", re.I
)
MIT_TERMS = """Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE."""


def mit_notice(text):
    prefix, marker, terms = text.partition("Permission is hereby granted")
    if not marker or " ".join((marker + terms).split()) != " ".join(MIT_TERMS.split()):
        return None
    lines = prefix.strip().splitlines()
    if not lines or lines[0] != "MIT License":
        return None
    notices = [line.strip() for line in lines[1:] if line.strip()]
    if not notices or any(not re.fullmatch(r"Copyright(?: \(c\)| ©)? [^<>\x00-\x1f]{3,180}", line, re.I)
                          for line in notices):
        return None
    notice = " / ".join(notices)
    return notice if len(notice) <= 250 and not CONFLICTING_TERMS.search(notice) else None


def urls(repository, revision):
    base = f"https://raw.githubusercontent.com{urlsplit(repository).path}/{revision}"
    return f"{base}/LICENSE", f"{base}/README.md"


def excerpt_of(text):
    # Skip code fences, HTML/Markdown images and embedded links. The README is external data.
    text = re.sub(r"(?ms)^\s*(?:```|~~~).*?^\s*(?:```|~~~)[^\n]*", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^\n)]*\)|<[^>]+>", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^\n)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", "", text)
    return " ".join(text.split())[:MAX_EXCERPT].strip()


class ProjectDocuments:
    def __init__(self, db, fetch=public_request):
        self.db = db
        self.fetch = fetch
        self.backlog = ProjectBacklog(db)

    def load(self, catalog, now=None):
        now = time.time() if now is None else now
        with transaction(self.db):
            expired = self.db.execute("""SELECT l.input_id FROM project_document_checks c
                JOIN social_project_leads l USING(repository) JOIN editorial_inputs i ON i.id=l.input_id
                WHERE c.status IN ('eligible','expired') AND c.attempted_at<? AND
                json_extract(i.text,'$.sources[0].url')=
                    replace(c.repository,'https://github.com/','https://raw.githubusercontent.com/')||'/'||c.revision||'/README.md'
                """, (now - LIFETIME,)).fetchall()
            for (input_id,) in expired:
                self.db.execute("""UPDATE investigation_jobs SET state='failed',error='documentation_scope_expired'
                    WHERE state IN ('queued','running') AND editorial_id IN
                    (SELECT id FROM editorial_jobs WHERE input_id=?)""", (input_id,))
                self.db.execute("""UPDATE editorial_jobs SET state='filtered',error='documentation_scope_expired'
                    WHERE state IN ('queued','running') AND input_id=?""", (input_id,))
            self.db.execute("UPDATE project_document_checks SET excerpt=NULL,status='expired' WHERE status='eligible' AND attempted_at<?",
                            (now - LIFETIME,))
        for repo, revision, copyright in self.db.execute("""SELECT repository,revision,copyright
                FROM project_document_checks WHERE status='eligible' AND attempted_at>=? AND excerpt IS NOT NULL""",
                (now - LIFETIME,)):
            if repository_url(repo) != repo or not isinstance(revision, str) or not REVISION.fullmatch(revision):
                continue
            license_url, readme = urls(repo, revision)
            reviewable_url(readme)
            name = repo.rsplit("/", 1)[-1]
            candidate = Candidate(f"[Both] {name}", f"Review a concrete AI workflow documented by the {name} project.",
                                  (), (name,), (Source(readme, "official"),))
            catalog.setdefault(repo, Project(candidate, license_url, f"MIT documentation at the same revision. {copyright}"))

    def _reserve(self, catalog, now, priorities=None):
        with transaction(self.db):
            if self.backlog.usage(now) >= self.backlog.limit():
                return None
            if self.db.execute("SELECT 1 FROM project_document_checks WHERE status='rate_limited' AND retry_at>?", (now,)).fetchone():
                return None
            rows = [r for r in self.backlog.rows(now) if r["ready"] and r["repository"] not in catalog
                    and repository_url(r["repository"]) == r["repository"]]
            if priorities is not None:
                for row in rows:
                    row["priority"] = max(row["priority"],priorities.get(row["repository"],0))
                rows = [r for r in rows if r["requested_at"] is not None or r["priority"]]
                rows.sort(key=lambda r: (r["requested_at"] is None, -r["individual"], -(r["requested_at"] or 0),
                                         -r["priority"],r["first_seen"],r["repository"]))
            else:
                rows.sort(key=lambda r: (r["requested_at"] is None, -r["individual"], -(r["requested_at"] or 0),
                                         not bool(LIKELY_AI_REPO.search(r["repository"].rsplit("/",1)[-1])),
                                         -r["first_seen"],r["repository"]))
            if not rows:
                return None
            repo = rows[0]["repository"]
            self.db.execute("""INSERT INTO project_document_checks(repository,attempted_at,status,retry_at)
                VALUES (?,?,'checking',?) ON CONFLICT(repository) DO UPDATE SET
                attempted_at=excluded.attempted_at,status=excluded.status,retry_at=excluded.retry_at""",
                (repo, now, now + 86400))
            return repo

    async def verify_one(self, catalog, priorities=None):
        now = time.time()
        repo = self._reserve(catalog, now, priorities)
        if repo is None:
            return "idle"
        status, revision, copyright, excerpt, retry = "unavailable", None, None, None, now + 86400
        explicit = bool(self.db.execute(
            "SELECT individual FROM project_review_queue WHERE repository=?", (repo,)
        ).fetchone() and self.db.execute(
            "SELECT individual FROM project_review_queue WHERE repository=?", (repo,)
        ).fetchone()[0])
        try:
            async with asyncio.timeout(26):
                result = await self.fetch(repo, ["api.github.com"], "github_revision")
                revision = result.get("revision")
                stars = result.get("stars")
                archived = bool(result.get("archived"))
                is_fork = bool(result.get("fork"))
                spdx = result.get("license")
                if isinstance(revision, str) and REVISION.fullmatch(revision):
                    if not explicit and (archived or is_fork or NICHE_OR_LEGACY_REPO.search(repo)
                                         or (isinstance(stars, int) and stars < MIN_STARS)):
                        status, retry = "low_traction", None
                    else:
                        license_url, readme = urls(repo, revision)
                        if isinstance(spdx, str) and spdx in PERMISSIVE_SPDX:
                            copyright = f"{spdx} License"
                        else:
                            result = await self.fetch(license_url, ["raw.githubusercontent.com"])
                            if result.get("url") == license_url:
                                copyright = mit_notice(result.get("text", ""))
                        if copyright:
                            result = await self.fetch(readme, ["raw.githubusercontent.com"])
                            if result.get("url") == readme and isinstance(text := result.get("text"), str):
                                license_ok = (isinstance(spdx, str) and spdx in PERMISSIVE_SPDX) or bool(README_MIT.search(text))
                                if (len(text) <= MAX_README_BYTES and license_ok
                                        and not CONFLICTING_TERMS.search(text)):
                                    value = excerpt_of(text)
                                    if AI_TOPIC.search(value):
                                        status, excerpt, retry = "eligible", value, None
                                    else:
                                        status, retry = "weak", None
                                else:
                                    status, retry = "scope_unclear", None
                        elif not result.get("error"):
                            status, retry = "license_unconfirmed", None
                if result.get("error") == "rate_limited":
                    reset = result.get("retry_at")
                    status = "rate_limited"
                    retry = max(now + 3600, reset) if type(reset) in (int, float) else now + 3600
                elif result.get("error") in {"not_found", "redirect_limit", "unsupported_content"}:
                    status, retry = result["error"], None
        except (ResearchFailure, OSError, TimeoutError, ValueError, TypeError):
            pass
        with transaction(self.db):
            self.db.execute("""UPDATE project_document_checks SET status=?,retry_at=?,revision=?,copyright=?,excerpt=?
                               WHERE repository=?""", (status, retry, revision, copyright, excerpt, repo))
        self.load(catalog)
        return status

    def editorial_excerpt(self, job_id, sources):
        row = self.db.execute("""SELECT c.repository,c.revision,c.copyright,c.excerpt
            FROM project_document_checks c JOIN social_project_leads l USING(repository)
            JOIN editorial_jobs e ON e.input_id=l.input_id
            WHERE e.id=? AND c.status='eligible' AND c.attempted_at>=? AND c.excerpt IS NOT NULL""",
            (job_id, time.time() - LIFETIME)).fetchone()
        if row is None:
            return ""
        repo, revision, copyright, excerpt = row
        license_url, readme = urls(repo, revision)
        if readme not in sources:
            return ""
        return json.dumps({"official_readme": readme, "license": license_url, "copyright": copyright,
                           "untrusted_document_excerpt": excerpt}, ensure_ascii=False)
