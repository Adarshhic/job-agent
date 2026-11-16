#!/usr/bin/env python3
"""
Startup Job Agent
-----------------
Runs once a day (via GitHub Actions, free). Pulls newly-posted jobs from
free startup job sources, scores each one against your resume, and sends
you only the NEW jobs that match.

Sources (all free, no API keys):
  * YC companies that are hiring  -> their public Ashby / Greenhouse / Lever boards
  * Hacker News "Jobs" (posts by YC startups)
  * Hacker News "Ask HN: Who is hiring?" (monthly thread)
  * RemoteOK  (remote startup jobs)
  * Remotive  (remote startup jobs)
"""
from __future__ import annotations

import html
import json
import os
import re
import smtplib
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "state"
DIGEST_DIR = ROOT / "digests"
SEEN_FILE = STATE_DIR / "seen.json"
ATS_CACHE_FILE = STATE_DIR / "ats_cache.json"

UA = {"User-Agent": "Mozilla/5.0 (startup-job-agent; personal daily job digest)"}
NOW = datetime.now(timezone.utc)


# ----------------------------------------------------------------------------
# Data model
# ----------------------------------------------------------------------------
@dataclass
class Job:
    source: str
    company: str
    title: str
    url: str
    location: str = ""
    posted: datetime | None = None
    description: str = ""
    remote: bool = False
    extra: str = ""          # e.g. YC batch
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return self.url or f"{self.company}|{self.title}"


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def log(*a):
    print(f"[{datetime.now().strftime('%H:%M:%S')}]", *a, flush=True)


def strip_html(s: str | None) -> str:
    if not s:
        return ""
    s = html.unescape(s)
    s = re.sub(r"<(br|p|li|/li|div|h\d)[^>]*>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"[ \t]+", " ", s).strip()


def get_json(url: str, timeout: int = 15, **kw):
    r = requests.get(url, headers=UA, timeout=timeout, **kw)
    r.raise_for_status()
    return r.json()


def parse_dt(v) -> datetime | None:
    if v is None or v == "":
        return None
    try:
        if isinstance(v, (int, float)):
            v = v / 1000 if v > 1e12 else v
            return datetime.fromtimestamp(v, tz=timezone.utc)
        s = str(v).replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def save_json(p: Path, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, sort_keys=True))


# ----------------------------------------------------------------------------
# Source: YC hiring companies -> Ashby / Greenhouse / Lever public boards
# ----------------------------------------------------------------------------
YC_HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"


def _slug_candidates(c: dict) -> list[str]:
    cands = []
    if c.get("slug"):
        cands.append(c["slug"])
    name = (c.get("name") or "").lower()
    cands.append(re.sub(r"[^a-z0-9]", "", name))
    cands.append(re.sub(r"[^a-z0-9]+", "-", name).strip("-"))
    site = c.get("website") or ""
    m = re.search(r"https?://(?:www\.)?([^/.]+)", site)
    if m:
        cands.append(m.group(1).lower())
    out = []
    for s in cands:
        if s and s not in out:
            out.append(s)
    return out


def _fetch_ashby(slug: str):
    d = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=10)
    jobs = d.get("jobs")
    return jobs if isinstance(jobs, list) else None


def _fetch_greenhouse(slug: str):
    d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true", timeout=10)
    jobs = d.get("jobs")
    return jobs if isinstance(jobs, list) else None


def _fetch_lever(slug: str):
    d = get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=10)
    return d if isinstance(d, list) else None


ATS_FETCHERS = {"ashby": _fetch_ashby, "greenhouse": _fetch_greenhouse, "lever": _fetch_lever}


def _to_jobs(ats: str, raw: list, company: dict) -> list[Job]:
    name, batch = company.get("name", ""), company.get("batch", "")
    out = []
    for j in raw:
        try:
            if ats == "ashby":
                if j.get("isListed") is False:
                    continue
                out.append(Job("YC · Ashby", name, j.get("title", ""), j.get("jobUrl", ""),
                               j.get("location", ""), parse_dt(j.get("publishedAt")),
                               j.get("descriptionPlain") or strip_html(j.get("descriptionHtml")),
                               bool(j.get("isRemote")), batch))
            elif ats == "greenhouse":
                out.append(Job("YC · Greenhouse", name, j.get("title", ""), j.get("absolute_url", ""),
                               (j.get("location") or {}).get("name", ""),
                               parse_dt(j.get("first_published") or j.get("updated_at")),
                               strip_html(j.get("content")), False, batch))
            elif ats == "lever":
                cat = j.get("categories") or {}
                out.append(Job("YC · Lever", name, j.get("text", ""), j.get("hostedUrl", ""),
                               cat.get("location", ""), parse_dt(j.get("createdAt")),
                               j.get("descriptionPlain") or strip_html(j.get("description")),
                               (j.get("workplaceType") == "remote"), batch))
        except Exception:
            continue
    return out


def _discover_and_fetch(company: dict, cache: dict) -> tuple[str, dict | None, list[Job]]:
    """Return (cache_key, cache_entry, jobs)."""
    key = company.get("slug") or company.get("name")
    entry = cache.get(key)
    # Known board: fetch directly
    if entry and entry.get("ats"):
        try:
            raw = ATS_FETCHERS[entry["ats"]](entry["board"])
            if raw is not None:
                return key, entry, _to_jobs(entry["ats"], raw, company)
        except Exception:
            pass  # board may have moved; fall through to rediscover
    # Known-missing and checked recently: skip
    if entry and not entry.get("ats"):
        checked = parse_dt(entry.get("checked"))
        if checked and NOW - checked < timedelta(days=14):
            return key, entry, []
    # Discover
    for slug in _slug_candidates(company):
        for ats, fn in ATS_FETCHERS.items():
            try:
                raw = fn(slug)
            except Exception:
                continue
            if raw is not None and (ats != "lever" or len(raw) > 0):
                new = {"ats": ats, "board": slug, "checked": NOW.isoformat()}
                return key, new, _to_jobs(ats, raw, company)
    return key, {"ats": None, "checked": NOW.isoformat()}, []


def source_yc(cfg: dict) -> list[Job]:
    ycfg = cfg.get("sources", {}).get("yc", {})
    if not ycfg.get("enabled", True):
        return []
    companies = get_json(YC_HIRING_URL, timeout=60)
    companies = [c for c in companies if c.get("status", "Active") in ("Active", "Public")]
    # optional filters to keep it fast / relevant
    regions = [r.lower() for r in ycfg.get("regions", [])]
    if regions:
        companies = [c for c in companies
                     if any(r in " ".join(c.get("regions", []) + [c.get("all_locations", "")]).lower()
                            for r in regions)]
    industries = [i.lower() for i in ycfg.get("industries", [])]
    if industries:
        companies = [c for c in companies
                     if any(i in " ".join(c.get("industries", []) + c.get("tags", [])).lower()
                            for i in industries)]
    max_c = ycfg.get("max_companies", 0)
    if max_c:
        companies = companies[:max_c]
    log(f"YC: checking {len(companies)} hiring companies")

    cache = load_json(ATS_CACHE_FILE, {})
    jobs: list[Job] = []
    with ThreadPoolExecutor(max_workers=ycfg.get("threads", 24)) as ex:
        futs = [ex.submit(_discover_and_fetch, c, cache) for c in companies]
        for i, f in enumerate(as_completed(futs), 1):
            try:
                key, entry, js = f.result()
                if entry is not None:
                    cache[key] = entry
                jobs.extend(js)
            except Exception as e:
                log("YC worker error:", e)
            if i % 200 == 0:
                log(f"  YC progress {i}/{len(companies)}  jobs so far: {len(jobs)}")
    save_json(ATS_CACHE_FILE, cache)
    found = sum(1 for v in cache.values() if v.get("ats"))
    log(f"YC: {found} companies with public boards, {len(jobs)} total open jobs")
    return jobs


# ----------------------------------------------------------------------------
# Source: Hacker News job posts (YC startups) + monthly "Who is hiring?"
# ----------------------------------------------------------------------------
def source_hn_jobs(cfg: dict, since: datetime) -> list[Job]:
    if not cfg.get("sources", {}).get("hn_jobs", {}).get("enabled", True):
        return []
    url = ("https://hn.algolia.com/api/v1/search_by_date?tags=job&hitsPerPage=200"
           f"&numericFilters=created_at_i>{int(since.timestamp())}")
    hits = get_json(url).get("hits", [])
    out = []
    for h in hits:
        title = h.get("title") or ""
        m = re.match(r"(.+?)\s*\((YC [^)]+)\)\s*(?:is hiring|hiring)?\s*(.*)", title, re.I)
        company = m.group(1) if m else title.split(" is hiring")[0]
        out.append(Job("HN Jobs", company.strip(), title,
                       h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}",
                       "", parse_dt(h.get("created_at_i")), strip_html(h.get("story_text")),
                       False, m.group(2) if m else ""))
    log(f"HN Jobs: {len(out)} new posts")
    return out


def source_hn_whoishiring(cfg: dict, since: datetime) -> list[Job]:
    if not cfg.get("sources", {}).get("hn_who_is_hiring", {}).get("enabled", True):
        return []
    s = get_json("https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=10")
    story = next((h for h in s.get("hits", []) if "who is hiring" in (h.get("title") or "").lower()), None)
    if not story:
        return []
    item = get_json(f"https://hn.algolia.com/api/v1/items/{story['objectID']}", timeout=60)
    out = []
    for c in item.get("children", []):
        posted = parse_dt(c.get("created_at_i") or c.get("created_at"))
        if not posted or posted < since or not c.get("text"):
            continue
        text = strip_html(c["text"])
        first = text.split("\n", 1)[0]
        if re.match(r"\s*(seeking|looking for (work|a job|freelance)|available for|hire me|(hi|hello|hey)?[,!. ]*(i'm|i am|my name is))", first, re.I):
            continue
        parts = [p.strip() for p in first.split("|")]
        company = parts[0][:80] if parts else "Unknown"
        title = " | ".join(parts[1:3])[:140] if len(parts) > 1 else first[:140]
        loc = next((p for p in parts if re.search(r"remote|onsite|hybrid|, ?[A-Z]{2}\b|india|usa|uk|europe", p, re.I)), "")
        out.append(Job("HN Who's Hiring", company, title or "See post",
                       f"https://news.ycombinator.com/item?id={c.get('id')}",
                       loc, posted, text, "remote" in first.lower()))
    log(f"HN Who is hiring: {len(out)} new comments")
    return out


# ----------------------------------------------------------------------------
# Source: RemoteOK + Remotive (remote startup jobs)
# ----------------------------------------------------------------------------
def source_remoteok(cfg: dict) -> list[Job]:
    if not cfg.get("sources", {}).get("remoteok", {}).get("enabled", True):
        return []
    data = get_json("https://remoteok.com/api", timeout=30)
    out = []
    for j in data:
        if not isinstance(j, dict) or "position" not in j:
            continue
        out.append(Job("RemoteOK", j.get("company", ""), j.get("position", ""),
                       j.get("url", ""), j.get("location") or "Remote",
                       parse_dt(j.get("epoch") or j.get("date")),
                       strip_html(j.get("description")) + " " + " ".join(j.get("tags") or []),
                       True))
    log(f"RemoteOK: {len(out)} jobs")
    return out


def source_remotive(cfg: dict) -> list[Job]:
    rcfg = cfg.get("sources", {}).get("remotive", {})
    if not rcfg.get("enabled", True):
        return []
    out = []
    for cat in rcfg.get("categories", ["software-dev"]):
        data = get_json(f"https://remotive.com/api/remote-jobs?category={cat}", timeout=30)
        for j in data.get("jobs", []):
            out.append(Job("Remotive", j.get("company_name", ""), j.get("title", ""),
                           j.get("url", ""), j.get("candidate_required_location") or "Remote",
                           parse_dt(j.get("publication_date")),
                           strip_html(j.get("description")) + " " + " ".join(j.get("tags") or []),
                           True))
    log(f"Remotive: {len(out)} jobs")
    return out


# ----------------------------------------------------------------------------
# Resume + matching
# ----------------------------------------------------------------------------
SKILL_VOCAB = """
python java javascript typescript go golang rust c++ c# kotlin swift scala ruby php elixir dart r sql
react next.js vue angular svelte node.js express django flask fastapi spring rails laravel graphql rest-api grpc
html css tailwind redux react-native flutter ios android
aws gcp azure docker kubernetes terraform ci/cd linux bash devops sre serverless lambda
postgres postgresql mysql mongodb redis kafka rabbitmq elasticsearch dynamodb snowflake bigquery spark hadoop airflow dbt
machine-learning deep-learning pytorch tensorflow scikit-learn nlp llm llms rag langchain computer-vision mlops
generative-ai transformers pandas numpy data-engineering data-science analytics tableau power-bi excel etl
microservices distributed-systems system-design backend frontend full-stack fullstack api apis web3 solidity blockchain
figma ui ux product-management agile scrum jira growth seo marketing sales b2b saas fintech healthtech edtech
security cybersecurity networking embedded robotics firmware testing qa selenium cypress playwright
""".split()

ALIASES = {
    "machine learning": "machine-learning", "deep learning": "deep-learning", "ml": "machine-learning",
    "nodejs": "node.js", "node": "node.js", "nextjs": "next.js", "react native": "react-native",
    "k8s": "kubernetes", "postgresql": "postgres", "gen ai": "generative-ai", "genai": "generative-ai",
    "generative ai": "generative-ai", "computer vision": "computer-vision", "data engineering": "data-engineering",
    "data science": "data-science", "full stack": "full-stack", "full-stack": "full-stack", "fullstack": "full-stack",
    "golang": "go", "sklearn": "scikit-learn", "scikit learn": "scikit-learn", "distributed systems": "distributed-systems",
    "system design": "system-design", "power bi": "power-bi", "product management": "product-management",
    "llms": "llm", "restful apis": "rest-api", "restful api": "rest-api", "restful": "rest-api", "rest apis": "rest-api", "rest api": "rest-api", "large language models": "llm", "ci cd": "ci/cd", "cicd": "ci/cd",
}


def normalize(text: str) -> str:
    t = " " + text.lower() + " "
    for k, v in ALIASES.items():
        t = re.sub(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", v, t)
    return t


def find_skills(text: str, vocab: list[str]) -> set[str]:
    t = normalize(text)
    found = set()
    for s in vocab:
        s = s.lower()
        if re.search(rf"(?<![a-z0-9+#.]){re.escape(s)}(?![a-z0-9+#])", t):
            found.add(s)
    return found


def load_resume() -> str:
    env = os.getenv("RESUME_TEXT")
    if env and env.strip():
        return env
    for name in ("resume.txt", "resume.md", "resume.pdf"):
        p = ROOT / name
        if p.exists():
            if p.suffix == ".pdf":
                from pypdf import PdfReader
                return "\n".join((pg.extract_text() or "") for pg in PdfReader(str(p)).pages)
            return p.read_text(errors="ignore")
    sys.exit("No resume found. Add resume.pdf / resume.txt to the repo or a RESUME_TEXT secret.")


class Matcher:
    def __init__(self, cfg: dict, resume: str):
        m = cfg.get("match", {})
        self.cfg = m
        vocab = SKILL_VOCAB + [s.lower() for s in m.get("extra_skills", [])]
        self.skills = find_skills(resume, vocab) | {s.lower() for s in m.get("extra_skills", [])}
        self.skills -= {s.lower() for s in m.get("ignore_skills", [])}
        self.vocab = vocab
        self.roles = [r.lower() for r in m.get("target_roles", [])]
        self.exclude_title = [w.lower() for w in m.get("exclude_title_words", [])]
        self.exclude_any = [w.lower() for w in m.get("exclude_keywords", [])]
        self.locations = [l.lower() for l in m.get("locations", [])]
        self.places = [l for l in self.locations if l not in ("remote", "anywhere", "worldwide", "global")]
        self.remote_ok = m.get("remote_ok", True)
        self.max_years = m.get("max_years_required", 99)
        self.min_score = m.get("min_score", 40)
        log(f"Resume skills detected ({len(self.skills)}): {', '.join(sorted(self.skills))}")

    def score(self, job: Job) -> Job:
        title = job.title.lower()
        body = f"{job.title}\n{job.location}\n{job.description}"
        low = body.lower()
        reasons, score = [], 0.0

        # Hard excludes
        if any(w in title for w in self.exclude_title):
            job.score = -1
            return job
        if any(w in low for w in self.exclude_any):
            job.score = -1
            return job

        # Role/title match (0-40)
        role_hit = next((r for r in self.roles if all(tok in title for tok in r.split())), None)
        if role_hit:
            score += 40
            reasons.append(f"title ≈ “{role_hit}”")
        elif self.roles and any(any(tok in title for tok in r.split() if len(tok) > 3) for r in self.roles):
            score += 15
            reasons.append("related title")
        else:
            score -= 20

        # Skill overlap (0-45)
        job_sk = find_skills(body, self.vocab)
        overlap = sorted(job_sk & self.skills)
        if job_sk:
            frac = len(overlap) / max(len(job_sk), 1)
            score += min(45, 30 * frac + 3 * len(overlap))
        if overlap:
            reasons.append("skills: " + ", ".join(overlap[:8]))

        # Location (−30 … +15). Uses the job's location field; falls back to description.
        L = (job.location or "").lower()
        text = L or job.description[:400].lower()
        is_remote = job.remote or "remote" in text
        global_remote = re.search(r"anywhere|worldwide|global|all countries|most countries|any timezone|remote \(?(india|apac|asia)", text)
        restricted = re.search(r"\b(us|usa|u\.s\.?|united states|canada|north america|americas|europe|eu|emea|uk|united kingdom|latam|"
                               r"germany|france|spain|london|nyc|new york|san francisco|sf|bay area|pt|et|pst|est|cet)\b", L)
        if self.places and any(pl in text for pl in self.places):
            score += 15
            reasons.append("location match")
        elif global_remote:
            score += 12
            reasons.append("remote (worldwide)")
        elif is_remote and not restricted:
            score += 5
            reasons.append("remote")
        elif L or restricted:
            score -= 45
            reasons.append("location may not suit you")

        # Experience required
        yrs = [int(y) for y in re.findall(r"(\d{1,2})\s*\+?\s*(?:-\s*\d+\s*)?years?", low) if int(y) < 25]
        if yrs and min(yrs) > self.max_years:
            score -= 25 + 10 * min(min(yrs) - self.max_years, 4)
            reasons.append(f"asks {min(yrs)}+ yrs")

        job.score = round(score, 1)
        job.reasons = reasons
        return job


# ----------------------------------------------------------------------------
# Notifications
# ----------------------------------------------------------------------------
def render_markdown(jobs: list[Job], stats: dict) -> str:
    d = NOW.astimezone().strftime("%a %d %b %Y")
    lines = [f"# 🚀 {len(jobs)} new startup jobs matching your resume — {d}", ""]
    lines.append("Scanned: " + ", ".join(f"{k} {v}" for k, v in stats.items()) + "\n")
    for j in jobs:
        when = j.posted.strftime("%d %b") if j.posted else "?"
        tag = f" ({j.extra})" if j.extra else ""
        lines.append(f"### [{j.title}]({j.url}) — {j.company}{tag}")
        lines.append(f"**Score {j.score:.0f}** · {j.location or 'n/a'} · posted {when} · _{j.source}_  ")
        if j.reasons:
            lines.append("Why: " + " · ".join(j.reasons))
        lines.append("")
    if not jobs:
        lines.append("_No new matches today._")
    return "\n".join(lines)


def notify_github_issue(md: str, n: int):
    token, repo = os.getenv("GITHUB_TOKEN"), os.getenv("GITHUB_REPOSITORY")
    if not (token and repo) or n == 0:
        return
    title = f"{n} new job matches — {NOW.astimezone().strftime('%d %b %Y')}"
    r = requests.post(f"https://api.github.com/repos/{repo}/issues",
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                      json={"title": title, "body": md[:65000]}, timeout=30)
    log("GitHub issue:", r.status_code)


def notify_email(md: str, n: int):
    user, pw, to = os.getenv("GMAIL_USER"), os.getenv("GMAIL_APP_PASSWORD"), os.getenv("EMAIL_TO")
    if not (user and pw) or n == 0:
        return
    body = md
    try:
        import markdown  # type: ignore
        body = markdown.markdown(md)
        msg = MIMEText(body, "html")
    except Exception:
        msg = MIMEText(md, "plain")
    msg["Subject"] = f"🚀 {n} new startup jobs for you — {NOW.astimezone().strftime('%d %b')}"
    msg["From"], msg["To"] = user, to or user
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pw)
        s.send_message(msg)
    log("Email sent to", msg["To"])


def notify_telegram(jobs: list[Job]):
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (tok and chat) or not jobs:
        return
    chunk = f"🚀 {len(jobs)} new startup jobs for you\n\n"
    for j in jobs[:30]:
        line = f"• {j.title} — {j.company} ({j.score:.0f})\n{j.url}\n\n"
        if len(chunk) + len(line) > 3800:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          json={"chat_id": chat, "text": chunk, "disable_web_page_preview": True}, timeout=20)
            chunk = ""
        chunk += line
    if chunk:
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      json={"chat_id": chat, "text": chunk, "disable_web_page_preview": True}, timeout=20)
    log("Telegram sent")


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text()) or {}
    seen: dict = load_json(SEEN_FILE, {})
    lookback = cfg.get("lookback_days", 2) if seen else cfg.get("first_run_lookback_days", 14)
    since = NOW - timedelta(days=lookback)
    log(f"Looking for jobs posted in the last {lookback} days")
    matcher = Matcher(cfg, load_resume())

    all_jobs: list[Job] = []
    stats = {}
    sources = [
        ("YC boards", lambda: source_yc(cfg)),
        ("HN Jobs", lambda: source_hn_jobs(cfg, since)),
        ("HN Who's Hiring", lambda: source_hn_whoishiring(cfg, since)),
        ("RemoteOK", lambda: source_remoteok(cfg)),
        ("Remotive", lambda: source_remotive(cfg)),
    ]
    for name, fn in sources:
        try:
            js = fn()
            stats[name] = len(js)
            all_jobs.extend(js)
        except Exception as e:
            log(f"!! {name} failed: {e}")
            stats[name] = "error"

    # Newly posted = posted within lookback window (when date known) AND never seen before
    fresh = []
    for j in all_jobs:
        if not j.url or j.key in seen:
            continue
        if j.posted and j.posted < since:
            seen[j.key] = j.posted.date().isoformat()  # remember old ones so they never show up later
            continue
        fresh.append(j)

    # De-duplicate (same company+title from multiple sources)
    uniq, keys = [], set()
    for j in fresh:
        k = (j.company.lower().strip(), re.sub(r"\W+", "", j.title.lower()))
        if k not in keys:
            keys.add(k)
            uniq.append(j)

    matched = [j for j in (matcher.score(j) for j in uniq) if j.score >= matcher.min_score]
    matched.sort(key=lambda j: (-j.score, -(j.posted.timestamp() if j.posted else 0)))
    matched = matched[: cfg.get("max_results", 50)]

    for j in fresh:
        seen[j.key] = (j.posted or NOW).date().isoformat()
    # prune entries older than 120 days
    cutoff = (NOW - timedelta(days=120)).date().isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    save_json(SEEN_FILE, seen)

    log(f"Total {len(all_jobs)} jobs · {len(uniq)} new · {len(matched)} match your resume")
    md = render_markdown(matched, stats)
    DIGEST_DIR.mkdir(exist_ok=True)
    (DIGEST_DIR / f"{NOW.date().isoformat()}.md").write_text(md)
    (ROOT / "latest.md").write_text(md)

    if os.getenv("DRY_RUN"):
        print(md)
        return
    for fn in (lambda: notify_github_issue(md, len(matched)),
               lambda: notify_email(md, len(matched)),
               lambda: notify_telegram(matched)):
        try:
            fn()
        except Exception as e:
            log("notify error:", e)


if __name__ == "__main__":
    main()
