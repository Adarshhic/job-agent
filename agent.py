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
        s = str(v).strip().replace("Z", "+00:00").replace(" UTC", "+00:00")
        if re.fullmatch(r"\d{10}(\.\d+)?", s):
            return datetime.fromtimestamp(float(s), tz=timezone.utc)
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
# Company job boards (Ashby, Greenhouse, Lever, Workable, Recruitee,
# SmartRecruiters, Breezy) for companies from YC, companies.txt and Product Hunt
# ----------------------------------------------------------------------------
YC_HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"
COMPANIES_FILE = ROOT / "companies.txt"


def _slug_candidates(c: dict) -> list[str]:
    cands = []
    if c.get("slug"):
        cands.append(c["slug"])
    name = (c.get("name") or "").lower()
    cands.append(re.sub(r"[^a-z0-9]", "", name))
    cands.append(re.sub(r"[^a-z0-9]+", "-", name).strip("-"))
    m = re.search(r"https?://(?:www\.)?([^/.]+)", c.get("website") or "")
    if m:
        cands.append(m.group(1).lower())
    out = []
    for s in cands:
        if s and s not in out:
            out.append(s)
    return out


# --- fetchers: return a list of raw postings, or None if the board doesn't exist
def _fetch_ashby(slug):
    d = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=10)
    return d.get("jobs") if isinstance(d.get("jobs"), list) else None


def _fetch_greenhouse(slug):
    d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true", timeout=10)
    return d.get("jobs") if isinstance(d.get("jobs"), list) else None


def _fetch_lever(slug):
    d = get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=10)
    return d if isinstance(d, list) else None


def _fetch_workable(slug):
    try:
        d = get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true", timeout=10)
        if isinstance(d.get("jobs"), list):
            return d["jobs"]
    except Exception:
        pass
    r = requests.post(f"https://apply.workable.com/api/v3/accounts/{slug}/jobs", headers=UA, timeout=10,
                      json={"query": "", "location": [], "department": [], "worktype": [], "remote": []})
    r.raise_for_status()
    d = r.json()
    return [dict(j, _v3=True) for j in d.get("results", [])] if isinstance(d.get("results"), list) else None


def _fetch_recruitee(slug):
    d = get_json(f"https://{slug}.recruitee.com/api/offers/", timeout=10)
    return d.get("offers") if isinstance(d.get("offers"), list) else None


def _fetch_smartrecruiters(slug):
    d = get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100", timeout=10)
    content = d.get("content")
    return [dict(j, _slug=slug) for j in content] if isinstance(content, list) and d.get("totalFound", 1) else None


def _fetch_breezy(slug):
    d = get_json(f"https://{slug}.breezy.hr/json", timeout=10)
    return d if isinstance(d, list) else None


ATS_FETCHERS = {
    "ashby": _fetch_ashby, "greenhouse": _fetch_greenhouse, "lever": _fetch_lever,
    "workable": _fetch_workable, "recruitee": _fetch_recruitee,
    "smartrecruiters": _fetch_smartrecruiters, "breezy": _fetch_breezy,
}
GUESSABLE = ("ashby", "greenhouse", "lever")   # cheap to guess by company name

ATS_PATTERNS = [
    ("ashby", r"jobs\.ashbyhq\.com/([A-Za-z0-9._%-]+)"),
    ("greenhouse", r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)"),
    ("lever", r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9._-]+)"),
    ("workable", r"apply\.workable\.com/([A-Za-z0-9_-]+)"),
    ("workable", r"([a-z0-9-]+)\.workable\.com"),
    ("recruitee", r"([a-z0-9-]+)\.recruitee\.com"),
    ("smartrecruiters", r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)"),
    ("breezy", r"([a-z0-9-]+)\.breezy\.hr"),
]
BAD_SLUGS = {"embed", "api", "www", "js", "jobs", "j", "v1", "apply", "careers", "app", "static", "assets", "cdn"}


def detect_ats(html_text: str) -> tuple[str, str] | None:
    for ats, pat in ATS_PATTERNS:
        for m in re.finditer(pat, html_text, re.I):
            slug = m.group(1).strip(".").split("?")[0]
            if slug.lower() not in BAD_SLUGS and len(slug) > 1:
                return ats, slug
    return None


def scan_website(url: str) -> tuple[str, str] | None:
    """Open a company's site (and its careers page) and look for a job-board link."""
    if not url:
        return None
    if not url.startswith("http"):
        url = "https://" + url
    try:
        r = requests.get(url, headers=UA, timeout=10, allow_redirects=True)
    except Exception:
        return None
    base = re.match(r"https?://[^/]+", r.url).group(0) if r.ok else re.match(r"https?://[^/]+", url).group(0)
    text = r.text[:600_000] if r.ok else ""
    hit = detect_ats(text)
    if hit:
        return hit
    # links on the homepage that look like a careers page
    links = []
    for href in re.findall(r'href=["\']([^"\'#]+)["\']', text, re.I):
        if re.search(r"career|jobs|join|hiring|work-with-us|openings", href, re.I):
            full = href if href.startswith("http") else base + "/" + href.lstrip("/")
            if full not in links:
                links.append(full)
    for path in ("/careers", "/jobs"):
        if base + path not in links:
            links.append(base + path)
    for link in links[:4]:
        try:
            rr = requests.get(link, headers=UA, timeout=10, allow_redirects=True)
        except Exception:
            continue
        hit = detect_ats(rr.url) or (detect_ats(rr.text[:600_000]) if rr.ok else None)
        if hit:
            return hit
    return None


def _to_jobs(ats: str, raw: list, company: dict) -> list[Job]:
    name, extra = company.get("name", ""), company.get("extra", "")
    label = {"ashby": "Ashby", "greenhouse": "Greenhouse", "lever": "Lever", "workable": "Workable",
             "recruitee": "Recruitee", "smartrecruiters": "SmartRecruiters", "breezy": "Breezy"}[ats]
    src = f"{company.get('origin', 'Startup')} · {label}"
    out = []
    for j in raw:
        try:
            if ats == "ashby":
                if j.get("isListed") is False:
                    continue
                out.append(Job(src, name, j.get("title", ""), j.get("jobUrl", ""), j.get("location", ""),
                               parse_dt(j.get("publishedAt")),
                               j.get("descriptionPlain") or strip_html(j.get("descriptionHtml")),
                               bool(j.get("isRemote")), extra))
            elif ats == "greenhouse":
                out.append(Job(src, name, j.get("title", ""), j.get("absolute_url", ""),
                               (j.get("location") or {}).get("name", ""),
                               parse_dt(j.get("first_published") or j.get("updated_at")),
                               strip_html(j.get("content")), False, extra))
            elif ats == "lever":
                cat = j.get("categories") or {}
                out.append(Job(src, name, j.get("text", ""), j.get("hostedUrl", ""), cat.get("location", ""),
                               parse_dt(j.get("createdAt")),
                               j.get("descriptionPlain") or strip_html(j.get("description")),
                               j.get("workplaceType") == "remote", extra))
            elif ats == "workable":
                if j.get("_v3"):
                    loc = j.get("location") or {}
                    out.append(Job(src, name, j.get("title", ""),
                                   f"https://apply.workable.com/{company.get('board')}/j/{j.get('shortcode')}/",
                                   ", ".join(x for x in (loc.get("city"), loc.get("country")) if x),
                                   parse_dt(j.get("published")), "", bool(j.get("remote")), extra))
                else:
                    out.append(Job(src, name, j.get("title", ""), j.get("url") or j.get("shortlink", ""),
                                   ", ".join(x for x in (j.get("city"), j.get("country")) if x),
                                   parse_dt(j.get("published_on") or j.get("created_at")),
                                   strip_html(j.get("description")), bool(j.get("telecommuting")), extra))
            elif ats == "recruitee":
                out.append(Job(src, name, j.get("title", ""), j.get("careers_url", ""),
                               j.get("location") or ", ".join(x for x in (j.get("city"), j.get("country")) if x),
                               parse_dt(j.get("published_at") or j.get("created_at")),
                               strip_html((j.get("description") or "") + (j.get("requirements") or "")),
                               bool(j.get("remote")), extra))
            elif ats == "smartrecruiters":
                loc = j.get("location") or {}
                out.append(Job(src, name, j.get("name", ""),
                               f"https://jobs.smartrecruiters.com/{j.get('_slug')}/{j.get('id')}",
                               loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("country")) if x),
                               parse_dt(j.get("releasedDate")), "", bool(loc.get("remote")), extra))
            elif ats == "breezy":
                loc = j.get("location") or {}
                out.append(Job(src, name, j.get("name", ""), j.get("url", ""), loc.get("name", ""),
                               parse_dt(j.get("published_date")), "", bool(loc.get("is_remote")), extra))
        except Exception:
            continue
    return out


def _try_board(ats: str, slug: str):
    try:
        return ATS_FETCHERS[ats](slug)
    except Exception:
        return None


def _discover_and_fetch(company: dict, cache: dict, stats: dict) -> tuple[str, dict, list[Job]]:
    key = company["key"]
    entry = cache.get(key) or {}
    # 1) known board
    if entry.get("ats"):
        raw = _try_board(entry["ats"], entry["board"])
        if raw:
            return key, entry, _to_jobs(entry["ats"], raw, dict(company, board=entry["board"]))
        if raw is not None and (entry.get("how") == "website" or entry.get("v") == 3):
            return key, entry, []            # real board, just no openings right now
        # old name-guess with an empty board -> probably wrong; look again below
    # 2) checked recently and nothing found
    if entry and not entry.get("ats") and entry.get("v") == 3:
        checked = parse_dt(entry.get("checked"))
        if checked and NOW - checked < timedelta(days=14):
            return key, entry, []
    # 3) guess the board from the company name (only accept boards that have openings)
    if company.get("guess", True) and not entry.get("guessed"):
        for slug in _slug_candidates(company):
            if len(slug) < 4:
                continue
            for ats in GUESSABLE:
                raw = _try_board(ats, slug)
                if raw:
                    stats["guessed"] = stats.get("guessed", 0) + 1
                    new = {"ats": ats, "board": slug, "checked": NOW.isoformat(), "how": "guess", "v": 3, "guessed": 1}
                    return key, new, _to_jobs(ats, raw, dict(company, board=slug))
    # 4) read the company's website / careers page
    hit = scan_website(company.get("website", ""))
    if hit:
        ats, slug = hit
        raw = _try_board(ats, slug)
        if raw is not None:
            stats["from_website"] = stats.get("from_website", 0) + 1
            new = {"ats": ats, "board": slug, "checked": NOW.isoformat(), "how": "website", "v": 3, "guessed": 1}
            return key, new, _to_jobs(ats, raw, dict(company, board=slug))
    return key, {"ats": None, "checked": NOW.isoformat(), "v": 3, "guessed": 1}, []


def companies_yc(cfg: dict) -> list[dict]:
    ycfg = cfg.get("sources", {}).get("yc", {})
    if not ycfg.get("enabled", True):
        return []
    cs = get_json(YC_HIRING_URL, timeout=60)
    cs = [c for c in cs if c.get("status", "Active") in ("Active", "Public")]
    regions = [r.lower() for r in ycfg.get("regions", [])]
    if regions:
        cs = [c for c in cs if any(r in " ".join(c.get("regions", []) + [c.get("all_locations", "")]).lower() for r in regions)]
    industries = [i.lower() for i in ycfg.get("industries", [])]
    if industries:
        cs = [c for c in cs if any(i in " ".join(c.get("industries", []) + c.get("tags", [])).lower() for i in industries)]
    out = [{"key": c.get("slug") or c.get("name"), "name": c.get("name", ""), "slug": c.get("slug"),
            "website": c.get("website", ""), "extra": c.get("batch", ""), "origin": "YC"} for c in cs]
    return out[: ycfg.get("max_companies") or None]


def companies_from_file(cfg: dict) -> list[dict]:
    if not cfg.get("sources", {}).get("company_list", {}).get("enabled", True) or not COMPANIES_FILE.exists():
        return []
    out = []
    for line in COMPANIES_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        name, site = parts[0], (parts[1] if len(parts) > 1 else "")
        out.append({"key": "list:" + name.lower(), "name": name, "website": site, "origin": "Startup"})
    return out


def companies_producthunt(cfg: dict) -> list[dict]:
    pcfg = cfg.get("sources", {}).get("producthunt", {})
    token = os.getenv("PRODUCTHUNT_TOKEN")
    if not pcfg.get("enabled", True) or not token:
        return []
    after = (NOW - timedelta(days=pcfg.get("days", 30))).isoformat()
    q = """query($after: DateTime, $cursor: String) {
      posts(order: NEWEST, postedAfter: $after, first: 20, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        edges { node { name website } } } }"""
    out, cursor = [], None
    for _ in range(pcfg.get("max_pages", 25)):
        r = requests.post("https://api.producthunt.com/v2/api/graphql", timeout=30,
                          headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", **UA},
                          json={"query": q, "variables": {"after": after, "cursor": cursor}})
        r.raise_for_status()
        posts = r.json()["data"]["posts"]
        for e in posts["edges"]:
            n = e["node"]
            out.append({"key": "ph3:" + n["name"].lower(), "name": n["name"], "website": n.get("website", ""),
                        "origin": "Product Hunt", "guess": True})
        if not posts["pageInfo"]["hasNextPage"]:
            break
        cursor = posts["pageInfo"]["endCursor"]

    # Product Hunt's website links are producthunt.com/r/... redirects that block bots (HTTP 403),
    # so these companies are matched to job boards by name only.
    for c in out:
        if "producthunt.com" in (c.get("website") or ""):
            c["website"] = ""
    log(f"Product Hunt: {len(out)} launches")
    return out


def source_company_boards(cfg: dict, stats_out: dict) -> list[Job]:
    companies, counts = [], {}
    for name, fn in (("YC", companies_yc), ("Startup list", companies_from_file), ("Product Hunt", companies_producthunt)):
        try:
            cs = fn(cfg)
            counts[name] = len(cs)
            companies.extend(cs)
        except Exception as e:
            log(f"!! company source {name} failed: {e}")
    log("Companies to check: " + ", ".join(f"{k} {v}" for k, v in counts.items()))

    cache = load_json(ATS_CACHE_FILE, {})
    jobs: list[Job] = []
    found: dict = {}
    threads = cfg.get("sources", {}).get("yc", {}).get("threads", 32)
    with ThreadPoolExecutor(max_workers=threads) as ex:
        futs = [ex.submit(_discover_and_fetch, c, cache, found) for c in companies]
        for i, f in enumerate(as_completed(futs), 1):
            try:
                key, entry, js = f.result()
                cache[key] = entry
                jobs.extend(js)
            except Exception as e:
                log("board worker error:", e)
            if i % 300 == 0:
                log(f"  progress {i}/{len(companies)} companies · {len(jobs)} jobs")
    save_json(ATS_CACHE_FILE, cache)
    by_ats: dict = {}
    for v in cache.values():
        if v.get("ats"):
            by_ats[v["ats"]] = by_ats.get(v["ats"], 0) + 1
    log(f"Job boards known: {sum(by_ats.values())} ({', '.join(f'{k} {v}' for k, v in sorted(by_ats.items()))}); "
        f"new this run: {found}")
    for name in counts:
        stats_out[name + " cos"] = counts[name]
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


def source_himalayas(cfg: dict, since: datetime) -> list[Job]:
    hcfg = cfg.get("sources", {}).get("himalayas", {})
    if not hcfg.get("enabled", True):
        return []
    out = []
    for page in range(hcfg.get("max_pages", 15)):
        d = get_json(f"https://himalayas.app/jobs/api?limit=20&offset={page * 20}", timeout=30)
        jobs = d.get("jobs") or []
        for j in jobs:
            locs = j.get("locationRestrictions") or []
            locs = [l if isinstance(l, str) else (l.get("name") or "") for l in locs]
            out.append(Job("Himalayas", j.get("companyName", ""), j.get("title", ""),
                           j.get("applicationLink") or j.get("guid", ""),
                           ", ".join(locs) if locs else "Remote, worldwide",
                           parse_dt(j.get("pubDate")),
                           strip_html(j.get("description") or j.get("excerpt")), True))
        if not jobs or (jobs and (parse_dt(jobs[-1].get("pubDate")) or NOW) < since):
            break
    log(f"Himalayas: {len(out)} jobs")
    return out


def source_jobicy(cfg: dict) -> list[Job]:
    if not cfg.get("sources", {}).get("jobicy", {}).get("enabled", True):
        return []
    d = get_json("https://jobicy.com/api/v2/remote-jobs?count=100", timeout=30)
    out = []
    for j in d.get("jobs", []):
        out.append(Job("Jobicy", j.get("companyName", ""), html.unescape(j.get("jobTitle", "")), j.get("url", ""),
                       j.get("jobGeo") or "Remote", parse_dt(j.get("pubDate")),
                       strip_html(j.get("jobDescription") or j.get("jobExcerpt")), True))
    log(f"Jobicy: {len(out)} jobs")
    return out


def source_arbeitnow(cfg: dict) -> list[Job]:
    if not cfg.get("sources", {}).get("arbeitnow", {}).get("enabled", True):
        return []
    out = []
    for page in (1, 2, 3):
        d = get_json(f"https://www.arbeitnow.com/api/job-board-api?page={page}", timeout=30)
        for j in d.get("data", []):
            out.append(Job("Arbeitnow", j.get("company_name", ""), j.get("title", ""), j.get("url", ""),
                           j.get("location") or ("Remote" if j.get("remote") else ""), parse_dt(j.get("created_at")),
                           strip_html(j.get("description")) + " " + " ".join(j.get("tags") or []),
                           bool(j.get("remote"))))
    log(f"Arbeitnow: {len(out)} jobs")
    return out


def source_weworkremotely(cfg: dict) -> list[Job]:
    if not cfg.get("sources", {}).get("weworkremotely", {}).get("enabled", True):
        return []
    import xml.etree.ElementTree as ET
    out = []
    for cat in ("remote-full-stack-programming-jobs", "remote-back-end-programming-jobs",
                "remote-front-end-programming-jobs"):
        r = requests.get(f"https://weworkremotely.com/categories/{cat}.rss", headers=UA, timeout=30)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        for it in root.iter("item"):
            t = (it.findtext("title") or "")
            company, _, title = t.partition(":")
            out.append(Job("WeWorkRemotely", company.strip(), (title or t).strip(), it.findtext("link") or "",
                           it.findtext("region") or "Remote", parse_dt_rss(it.findtext("pubDate")),
                           strip_html(it.findtext("description")), True))
    log(f"WeWorkRemotely: {len(out)} jobs")
    return out


def parse_dt_rss(v):
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(v)
    except Exception:
        return None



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
        t_ex = title.replace("member of technical staff", "mts")
        if any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", t_ex) for w in self.exclude_title):
            job.score = -1
            return job
        if any(w in low for w in self.exclude_any):
            job.score = -1
            return job

        # Role/title match (0-40)
        def has(tok):
            return re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", title) is not None
        role_hit = next((r for r in self.roles if all(has(tok) for tok in r.split())), None)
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
        elif is_remote and not restricted and (not L or re.fullmatch(
                r"[\W\d%]*(fully |100 ?% )?(remote|remote job|remote-first|work from home|wfh|homeoffice|home office|anywhere)[\W]*", L)):
            score += 5
            reasons.append("remote")
        elif L or restricted:
            score -= 45
            reasons.append("location may not suit you")

        # Experience required
        yrs = [int(y) for y in re.findall(r"(\d{1,2})\s*\+?\s*(?:-\s*\d+\s*)?years?", low) if int(y) < 25]
        if yrs and min(yrs) > self.max_years:
            score -= 20 + 10 * min(min(yrs) - self.max_years - 1, 3)
            reasons.append(f"asks {min(yrs)}+ yrs")

        job.score = round(score, 1)
        job.reasons = reasons
        return job


# ----------------------------------------------------------------------------
# Optional: Gemini re-ranking (free tier). Set a GEMINI_API_KEY secret to turn on.
# ----------------------------------------------------------------------------
_GEMINI_MODEL = {}


def pick_gemini_model(key: str, preferred: str) -> str | None:
    """Find a Gemini model that actually answers: the configured one, else the newest Flash models."""
    if "m" in _GEMINI_MODEL:
        return _GEMINI_MODEL["m"]
    names = []
    try:
        d = get_json(f"https://generativelanguage.googleapis.com/v1beta/models?key={key}&pageSize=200", timeout=20)
        names = [m["name"].split("/", 1)[1] for m in d.get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
    except Exception as e:
        log("Gemini: could not list models:", str(e)[:150])

    def ver(n):
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        return float(m.group(1)) if m else 0
    flash = sorted([n for n in names if "flash" in n and not re.search(r"image|tts|audio|live|embedding", n)],
                   key=lambda n: (ver(n), "lite" not in n, "latest" in n), reverse=True)
    candidates = [preferred] + [n for n in flash if n != preferred] + ["gemini-flash-latest"]
    for m in candidates[:8]:
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={key}",
                              json={"contents": [{"parts": [{"text": "Reply with OK"}]}]}, timeout=30)
            if r.ok:
                log(f"Gemini model: {m}")
                _GEMINI_MODEL["m"] = m
                return m
            log(f"Gemini model {m} not usable: {r.status_code} {r.text[:160]}")
        except Exception as e:
            log(f"Gemini model {m} error: {str(e)[:120]}")
    _GEMINI_MODEL["m"] = None
    return None


def gemini_rerank(cfg: dict, jobs: list[Job], resume: str) -> list[Job]:
    key = os.getenv("GEMINI_API_KEY")
    gcfg = cfg.get("gemini", {})
    if not key or not jobs or not gcfg.get("enabled", True):
        return jobs
    model = pick_gemini_model(key, gcfg.get("model", "gemini-2.5-flash"))
    if not model:
        return jobs
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
    profile = cfg.get("gemini", {}).get("about_me", "")
    rated = 0
    for i in range(0, len(jobs), 15):
        batch = jobs[i:i + 15]
        listing = "\n\n".join(
            f"ID {n}: {j.title} at {j.company} | location: {j.location or 'n/a'} | "
            f"{' '.join(j.description.split())[:700]}" for n, j in enumerate(batch))
        prompt = (
            "You are screening startup job listings for one candidate. Rate how well each job fits the "
            "candidate from 0 to 100. Consider: role and seniority fit (the candidate is a student / early-career), "
            "skills overlap, and whether the candidate can actually work there given location or remote "
            "restrictions. Be strict about location and seniority.\n\n"
            f"Candidate notes: {profile}\n\nResume:\n{resume[:3500]}\n\nJobs:\n{listing}\n\n"
            'Return JSON only: [{"id": <ID>, "score": <0-100>, "reason": "<max 12 words>"}]')
        try:
            r = requests.post(url, timeout=60, json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0}})
            r.raise_for_status()
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            for row in json.loads(text):
                n = int(row["id"])
                if 0 <= n < len(batch):
                    j = batch[n]
                    ai = float(row["score"])
                    j.score = round(0.4 * j.score + 0.6 * ai, 1)
                    j.reasons.insert(0, f"AI {ai:.0f}: {row.get('reason', '')}")
                    rated += 1
        except Exception as e:
            body = getattr(getattr(e, "response", None), "text", "") or ""
            log("Gemini batch failed:", str(e)[:150], body[:200])
        time.sleep(gcfg.get("pause_seconds", 5))   # stay under free-tier rate limits
    log(f"Gemini re-ranked {rated} jobs")
    return jobs



# ----------------------------------------------------------------------------
# Notifications
# ----------------------------------------------------------------------------
def _job_lines(j: Job) -> list[str]:
    when = j.posted.strftime("%d %b") if j.posted else "?"
    tag = f" ({j.extra})" if j.extra else ""
    out = [f"### [{j.title}]({j.url}) — {j.company}{tag}",
           f"**Score {j.score:.0f}** · {j.location or 'n/a'} · posted {when} · _{j.source}_  "]
    if j.reasons:
        out.append("Why: " + " · ".join(j.reasons))
    out.append("")
    return out


def render_markdown(jobs: list[Job], maybe: list[Job], stats: dict) -> str:
    d = NOW.astimezone().strftime("%a %d %b %Y")
    lines = [f"# 🚀 {len(jobs)} new startup jobs matching your resume — {d}", ""]
    lines.append("Scanned: " + ", ".join(f"{k} {v}" for k, v in stats.items()) + "\n")
    for j in jobs:
        lines += _job_lines(j)
    if not jobs:
        lines.append("_No strong matches today._\n")
    if maybe:
        lines += ["---", f"## 🤔 Maybe ({len(maybe)}) — weaker matches worth a glance", ""]
        for j in maybe:
            lines += _job_lines(j)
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
    dry = bool(os.getenv("DRY_RUN"))
    seen: dict = {} if dry else load_json(SEEN_FILE, {})   # test runs preview everything from the last 14 days
    lookback = cfg.get("lookback_days", 2) if seen else cfg.get("first_run_lookback_days", 14)
    since = NOW - timedelta(days=lookback)
    log(f"Looking for jobs posted in the last {lookback} days" + (" (DRY RUN)" if dry else ""))
    resume = load_resume()
    matcher = Matcher(cfg, resume)

    all_jobs: list[Job] = []
    stats = {}
    sources = [
        ("Startup boards", lambda: source_company_boards(cfg, stats)),
        ("HN Jobs", lambda: source_hn_jobs(cfg, since)),
        ("HN Who's Hiring", lambda: source_hn_whoishiring(cfg, since)),
        ("RemoteOK", lambda: source_remoteok(cfg)),
        ("Remotive", lambda: source_remotive(cfg)),
        ("Himalayas", lambda: source_himalayas(cfg, since)),
        ("Jobicy", lambda: source_jobicy(cfg)),
        ("Arbeitnow", lambda: source_arbeitnow(cfg)),
        ("WeWorkRemotely", lambda: source_weworkremotely(cfg)),
    ]
    for name, fn in sources:
        try:
            js = fn()
            stats[name] = len(js)
            all_jobs.extend(js)
        except Exception as e:
            log(f"!! {name} failed: {str(e)[:200]}")
            stats[name] = "error"

    # Newly posted = posted within the lookback window (when the date is known) AND never seen before
    fresh = []
    for j in all_jobs:
        if not j.url or j.key in seen:
            continue
        if j.posted and j.posted < since:
            seen[j.key] = j.posted.date().isoformat()  # remember old ones so they never show up later
            continue
        fresh.append(j)

    # De-duplicate (same company + title from several sources)
    uniq, keys = [], set()
    for j in fresh:
        k = (j.company.lower().strip(), re.sub(r"\W+", "", j.title.lower()))
        if k not in keys:
            keys.add(k)
            uniq.append(j)

    maybe_min = cfg.get("match", {}).get("maybe_min_score", 40)
    scored = [j for j in (matcher.score(j) for j in uniq) if j.score >= maybe_min]
    scored.sort(key=lambda j: -j.score)
    scored = gemini_rerank(cfg, scored[: cfg.get("gemini", {}).get("max_jobs", 90)], resume) + scored[cfg.get("gemini", {}).get("max_jobs", 90):]
    scored.sort(key=lambda j: (-j.score, -(j.posted.timestamp() if j.posted else 0)))
    matched = [j for j in scored if j.score >= matcher.min_score][: cfg.get("max_results", 50)]
    maybe = [j for j in scored if maybe_min <= j.score < matcher.min_score][: cfg.get("max_maybe", 20)]

    for j in fresh:
        seen[j.key] = (j.posted or NOW).date().isoformat()
    cutoff = (NOW - timedelta(days=120)).date().isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    if not dry:
        save_json(SEEN_FILE, seen)

    log(f"Total {len(all_jobs)} jobs · {len(uniq)} new · {len(matched)} strong matches · {len(maybe)} maybe")
    md = render_markdown(matched, maybe, stats)
    DIGEST_DIR.mkdir(exist_ok=True)
    if dry and os.getenv("GEMINI_API_KEY"):
        sample = [Job(j.source, j.company, j.title, j.url, j.location, j.posted, j.description, j.remote)
                  for j in all_jobs if re.search(r"software engineer|developer", j.title.lower())
                  and not re.search(r"senior|staff|lead|principal", j.title.lower())][:3]
        for j in gemini_rerank(cfg, [matcher.score(x) for x in sample], resume):
            log(f"Gemini self-test: {j.score:.0f} | {j.title[:50]} | {j.reasons[:1]}")
    if dry:
        print(md)
        print("\n===== DEBUG: top 60 new jobs by score =====")
        for j in sorted((matcher.score(x) for x in uniq), key=lambda x: -x.score)[:60]:
            print(f"{j.score:6.1f} | {j.title[:60]} | {j.company[:25]} | {j.location[:30]} | {j.source} | {'; '.join(j.reasons)}")
        return
    (DIGEST_DIR / f"{NOW.date().isoformat()}.md").write_text(md)
    (ROOT / "latest.md").write_text(md)
    n = len(matched) + len(maybe)
    for fn in (lambda: notify_github_issue(md, n),
               lambda: notify_email(md, n),
               lambda: notify_telegram(matched)):
        try:
            fn()
        except Exception as e:
            log("notify error:", e)


if __name__ == "__main__":
    main()
