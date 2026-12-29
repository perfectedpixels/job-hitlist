#!/usr/bin/env python3
"""Poll company career sites that have no standard ATS feed (watchlist.yaml
`sites:`) and fold tier-clearing postings into data/jobs.json.

    ./run careers.py

Adapters return {id, title, location, url, posted?, description?}; ids are
prefixed per site (it-, go-, ms-, am-, ap-, or-, sn-, wd-<tenant>-) so re-runs
update rather than duplicate. DETAIL holds the adapters whose list has no
description; it is called once per new posting. Sites run in parallel, one
thread per company, except that Workday-hosted sites take turns because they
share a rate limit.
"""
import json, pathlib, re, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import requests, yaml
from bs4 import BeautifulSoup
sys.path.insert(0, str(pathlib.Path(__file__).parent))
import collect as C

HERE = pathlib.Path(__file__).parent
S = requests.Session()
# A dropped or stalled connection is retried twice before the site is reported.
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
S.mount("https://", HTTPAdapter(pool_maxsize=16, max_retries=Retry(total=2, backoff_factor=1, status_forcelist=(500, 502, 503, 504), allowed_methods=None, raise_on_status=False)))
S.headers.update({"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36",
                  "Accept-Language": "en-US,en;q=0.9"})
def nap(s=1.5): time.sleep(s)
def clean(s): return re.sub(r"\s+", " ", s or "").strip()

# ---------------------------------------------------------------- Intuit
def intuit(site):
    seen = set()
    for q in site["queries"]:
        for p in range(1, site.get("max_pages", 3) + 1):
            r = S.get(f"https://jobs.intuit.com/search-jobs/{requests.utils.quote(q)}/27595/1", params={"p": p}, timeout=15)
            if r.status_code != 200: break
            soup = BeautifulSoup(r.text, "html.parser")
            cards = soup.select("a[data-job-id][href^='/job/']")
            if not cards: break
            for a in cards:
                jid = a["data-job-id"]
                if jid in seen: continue
                seen.add(jid)
                lines = [clean(t) for t in a.get_text("\n").splitlines() if clean(t)]
                title = a.get("data-title") or (lines[0] if lines else "")
                loc = next((l for l in lines[1:] if l not in ("Save",)), "")
                yield {"id": f"it-{jid}", "title": title, "location": loc, "url": "https://jobs.intuit.com" + a["href"]}
            nap()

def intuit_detail(url):
    """Posted date and description live in the job page's JSON-LD."""
    r = S.get(url, timeout=15)
    if r.status_code != 200: return {}
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', r.text, re.S):
        try: j = json.loads(m.group(1))
        except Exception: continue
        if j.get("@type") == "JobPosting":
            d = j.get("datePosted", "")
            m2 = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", d)
            return {"posted": f"{m2.group(1)}-{int(m2.group(2)):02d}-{int(m2.group(3)):02d}" if m2 else None,
                    "location": "; ".join(dict.fromkeys(", ".join(x for x in (a.get("addressLocality"), a.get("addressRegion"), a.get("addressCountry")) if x)
                                          for a in ((p.get("address") or {}) for p in (j.get("jobLocation") or []) if isinstance(p, dict)))),
                    "description": clean(re.sub(r"<[^>]+>", " ", j.get("description", "")))}
    return {}

# ---------------------------------------------------------------- Google
def google(site):
    seen = set()
    for q in site["queries"]:
        for p in range(1, site.get("max_pages", 3) + 1):
            r = S.get("https://www.google.com/about/careers/applications/jobs/results",
                      params={"q": q, "location": site.get("location", "United States"), "page": p}, timeout=15)
            if r.status_code != 200: break
            soup = BeautifulSoup(r.text, "html.parser")
            links = soup.select("a[href*='jobs/results/']")
            new = 0
            for a in links:
                m = re.search(r"jobs/results/(\d+)-", a["href"])
                if not m or m.group(1) in seen: continue
                seen.add(m.group(1)); new += 1
                li = a.find_parent("li") or a.parent
                lines = [clean(t) for t in li.get_text("\n").splitlines() if clean(t)]
                title = lines[0] if lines else ""
                # lines look like: title, corporate_fare, Google, place, "Mountain View, CA, USA", bar_chart, Mid
                loc = ""
                if "place" in lines:
                    i = lines.index("place"); loc = " ".join(l for l in lines[i+1:i+3] if not l.startswith(("bar_chart",))).replace(" ;", ";")
                sub = lines[lines.index("corporate_fare")+1] if "corporate_fare" in lines and lines.index("corporate_fare")+1 < len(lines) else "Google"
                yield {"id": f"go-{m.group(1)}", "title": title, "location": loc,
                       "url": "https://www.google.com/about/careers/applications/jobs/results/" + a["href"].split("jobs/results/")[1].split("?")[0],
                       "company_sub": sub}
            if new == 0: break
            nap()

# ---------------------------------------------------------------- Microsoft (Eightfold)
def microsoft(site):
    """Eightfold answers 429 to a bare API call; loading the careers page first
    sets the cookies it wants, after which the JSON API is open."""
    seen = set()
    hdr = {"Accept": "application/json, text/plain, */*", "Referer": "https://apply.careers.microsoft.com/careers", "Origin": "https://apply.careers.microsoft.com"}
    S.get("https://apply.careers.microsoft.com/careers?query=design", timeout=15); nap(2)
    for q in site["queries"]:
        for start in (0, 10, 20):
            r = S.get("https://apply.careers.microsoft.com/api/pcsx/search", headers=hdr, timeout=15,
                      params={"domain": "microsoft.com", "query": q, "location": site.get("location", "United States"),
                              "start": start, "num": 10, "sort_by": "timestamp", "hl": "en"})
            if r.status_code == 429: print("  microsoft: rate limited, backing off 60s"); time.sleep(60); r = S.get(r.url, headers=hdr, timeout=15)
            if r.status_code != 200: print(f"  microsoft: HTTP {r.status_code}"); break
            body = r.json(); ps = (body.get("data") or {}).get("positions") or body.get("positions") or []
            if not ps: break
            for p in ps:
                pid = str(p.get("id"))
                if pid in seen: continue
                seen.add(pid)
                loc = p.get("location") or "; ".join(p.get("locations") or [])
                if (p.get("workLocationOption") or "").lower() == "remote": loc = f"{loc} (Remote)".strip()
                ts = p.get("postedTs") or p.get("creationTs") or p.get("t_create")
                if ts and ts > 1e12: ts = ts / 1000                      # ms vs s
                yield {"id": f"ms-{pid}", "title": p.get("name", ""), "location": loc,
                       "url": ("https://apply.careers.microsoft.com" + p["positionUrl"]) if (p.get("positionUrl") or "").startswith("/") else (p.get("positionUrl") or p.get("canonicalPositionUrl") or f"https://apply.careers.microsoft.com/careers?pid={pid}"),
                       "posted": datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat() if ts else None,
                       "description": clean(re.sub(r"<[^>]+>", " ", p.get("job_description", "") or ""))[:6000]}
            nap(2.5)

# ---------------------------------------------------------------- shared helpers
def text_of(html): return clean(BeautifulSoup(html or "", "html.parser").get_text(" "))
def iso(s, fmt):
    try: return datetime.strptime(s or "", fmt).date().isoformat()
    except ValueError: return None

# ---------------------------------------------------------------- Amazon
def amazon(site):
    seen = set()
    for q in site["queries"]:
        for off in range(0, 100 * site.get("max_pages", 2), 100):
            r = S.get("https://www.amazon.jobs/en/search.json", timeout=15,
                      params={"base_query": q, "result_limit": 100, "offset": off, "sort": "recent", "normalized_country_code[]": "USA"})
            r.raise_for_status(); js = r.json().get("jobs") or []
            for j in js:
                if j["id_icims"] in seen: continue
                seen.add(j["id_icims"])
                yield {"id": f"am-{j['id_icims']}", "title": clean(j["title"]), "location": j.get("normalized_location") or j.get("location") or "",
                       "posted": iso(clean(j.get("posted_date")), "%B %d, %Y"), "url": "https://www.amazon.jobs" + j["job_path"],
                       "description": text_of(" ".join(j.get(k) or "" for k in ("description", "basic_qualifications", "preferred_qualifications")))}
            if len(js) < 100: break
            nap()

# ---------------------------------------------------------------- Apple
def apple(site):
    """The search page embeds its results as JSON for the browser to pick up."""
    seen = set()
    for q in site["queries"]:
        for p in range(1, site.get("max_pages", 2) + 1):
            r = S.get("https://jobs.apple.com/en-us/search", params={"search": q, "location": "united-states-USA", "page": p}, timeout=15)
            r.raise_for_status()
            m = re.search(r'__staticRouterHydrationData\s*=\s*JSON\.parse\("(.*?)"\);', r.text, re.S)
            if not m: raise ValueError("Apple page layout changed: no embedded results")
            rows = json.loads(json.loads('"' + m.group(1) + '"'))["loaderData"]["search"]["searchResults"]
            for j in rows:
                if j["positionId"] in seen: continue
                seen.add(j["positionId"])
                locs = [", ".join(x for x in (l.get("name") or l.get("city"), l.get("stateProvince"), l.get("countryName")) if x) for l in j.get("locations") or []]
                yield {"id": f"ap-{j['positionId']}", "title": clean(j["postingTitle"]), "location": "; ".join(locs) + (" (Remote)" if j.get("homeOffice") else ""),
                       "posted": (j.get("postDateInGMT") or "")[:10] or None, "description": clean(j.get("jobSummary")),
                       "url": f"https://jobs.apple.com/en-us/details/{j['positionId']}/{j['transformedPostingTitle']}"}
            if len(rows) < 20: break
            nap()

# ---------------------------------------------------------------- Oracle
ORC = "https://eeho.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/"
def oracle(site):
    seen = set()
    for q in site["queries"]:
        r = S.get(ORC + "recruitingCEJobRequisitions", timeout=15, params={"onlyData": "true", "expand": "requisitionList.secondaryLocations",
                  "finder": f'findReqs;siteNumber=CX_45001,keyword="{q}",limit=100,sortBy=POSTING_DATES_DESC'})
        r.raise_for_status()
        for j in r.json()["items"][0].get("requisitionList") or []:
            if j["Id"] in seen or j.get("PrimaryLocationCountry") not in (None, "US"): continue
            seen.add(j["Id"])
            locs = [j.get("PrimaryLocation")] + [x.get("Name") for x in j.get("secondaryLocations") or []]
            yield {"id": f"or-{j['Id']}", "title": clean(j["Title"]), "location": "; ".join(dict.fromkeys(l for l in locs if l)),
                   "posted": j.get("PostedDate"), "url": f"https://careers.oracle.com/en/sites/jobsearch/job/{j['Id']}"}
        nap()
def oracle_detail(row, site):
    r = S.get(ORC + "recruitingCEJobRequisitionDetails", timeout=15, params={"expand": "all", "onlyData": "true", "finder": f'ById;Id="{row["id"][3:]}",siteNumber=CX_45001'})
    i = r.json()["items"][0]
    return {"description": text_of(" ".join(i.get(k) or "" for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")))}

# ---------------------------------------------------------------- ServiceNow
def servicenow(site):
    seen = set()
    for q in site["queries"]:
        for p in range(1, site.get("max_pages", 3) + 1):
            r = S.get("https://careers.servicenow.com/jobs/", params={"search": q, "page": p}, timeout=15); r.raise_for_status()
            cards = BeautifulSoup(r.text, "html.parser").select("a.js-view-job[href*='/jobs/']")
            for a in cards:
                jid = a["href"].strip("/").split("/")[1]
                if jid in seen: continue
                seen.add(jid)
                body = a.find_parent("div", class_="card-body")
                loc = "; ".join(clean(x.get_text(" ")) for x in body.select("ul li")[:1]) if body else ""
                yield {"id": f"sn-{jid}", "title": clean(a.get_text(" ")), "location": loc, "url": "https://careers.servicenow.com" + a["href"]}
            if len(cards) < 20: break
            nap()
def servicenow_detail(row, site):
    """The list shows only a city; the job page has the state, date and remote flag."""
    h = S.get(row["url"], timeout=15).text
    soup = BeautifulSoup(h, "html.parser"); text = clean((soup.select_one("main") or soup.body).get_text(" "))
    f = lambda k: (re.search(rf'"{k}"\s*:\s*"([^"]+)"', h) or [None, None])[1]
    loc = ", ".join(x for x in (f("addressLocality"), f("addressRegion")) if x) or row.get("location", "")
    if re.search(r"\bRemote [A-Z][a-z]+ \d{1,2}, \d{4}", text[:400]): loc += " (Remote)"
    return {"description": text[:12000], "posted": (f("datePosted") or "")[:10] or None, "location": loc}

# ---------------------------------------------------------------- Workday-hosted sites
WD_LOCK = threading.Lock()
def wd_call(method, url, **kw):
    """Workday answers 429 when several of its sites are read at once."""
    with WD_LOCK:
        for attempt in range(4):
            r = S.request(method, url, headers={"Accept": "application/json"}, timeout=15, **kw)
            if r.status_code == 200 and "json" in r.headers.get("content-type", ""): time.sleep(1); return r.json()
            time.sleep(8 * (attempt + 1))
    raise ValueError(f"HTTP {r.status_code}")
def wd_base(site): return f"https://{site['host']}/wday/cxs/{site['host'].split('.')[0]}/{site['board']}"
def workday(site):
    seen, tenant = set(), site["host"].split(".")[0]
    for q in site["queries"]:
        for off in range(0, 20 * site.get("max_pages", 2), 20):
            ps = wd_call("POST", wd_base(site) + "/jobs", json={"appliedFacets": {}, "limit": 20, "offset": off, "searchText": q}).get("jobPostings") or []
            for p in ps:
                path = p.get("externalPath")
                if not path or path in seen: continue
                seen.add(path)
                loc = p.get("locationsText") or ""
                if re.match(r"\d+ Locations", loc): loc = ""          # the detail call lists them
                if (p.get("remoteType") or "").lower().startswith(("remote", "fully remote")): loc = f"{loc} (Remote)".strip()
                yield {"id": f"wd-{tenant}-{path.rsplit('_', 1)[-1]}", "title": clean(p.get("title")), "location": loc,
                       "url": f"https://{site['host']}/{site['board']}{path}", "wd_path": path}
            if len(ps) < 20: break
def workday_detail(row, site):
    i = wd_call("GET", wd_base(site) + row["wd_path"])["jobPostingInfo"]
    locs = [i.get("location")] + (i.get("additionalLocations") or [])
    remote = " (Remote)" if (i.get("remoteType") or "").lower().startswith(("remote", "fully remote")) else ""
    return {"location": "; ".join(l for l in locs if l) + remote, "posted": i.get("startDate"), "description": text_of(i.get("jobDescription"))}

# ---------------------------------------------------------------- LinkedIn, one company
def linkedin(site):
    """For companies whose own site refuses automated reads. Uses the
    numeric LinkedIn id, so rows merge with the ones collect.py finds."""
    seen = set()
    for q in site["queries"]:
        for c in C.parse_cards(C.get(C.SEARCH, keywords=f"{site['company']} {q}".strip(), location="United States", f_TPR="r2592000", start=0)):
            if c["id"] in seen or site["company"].lower() not in (c.get("company") or "").lower(): continue
            seen.add(c["id"]); yield {**c, "url": C.VIEW.format(id=c["id"])}
        C.nap()
def linkedin_detail(row, site):
    html = C.get(row["url"]); d = C.parse_detail(html) if html else {}
    return {k: v for k, v in d.items() if v}

def google_detail(row, site):
    soup = BeautifulSoup(S.get(row["url"], timeout=15).text, "html.parser")
    return {"description": clean((soup.select_one("main") or soup.body).get_text(" "))[:12000]}
def microsoft_detail(row, site):
    r = S.get("https://apply.careers.microsoft.com/api/pcsx/position_details", timeout=15,
              params={"position_id": row["id"][3:], "domain": "microsoft.com", "hl": "en"},
              headers={"Accept": "application/json", "Referer": "https://apply.careers.microsoft.com/careers"})
    d = r.json()["data"]
    return {"description": text_of(d.get("jobDescription")), "location": "; ".join(d.get("standardizedLocations") or []) + (" (Remote)" if d.get("workLocationOption") == "remote" else "")}

ADAPTERS = {"intuit": intuit, "google": google, "microsoft": microsoft, "amazon": amazon, "apple": apple, "oracle": oracle,
            "servicenow": servicenow, "workday": workday, "linkedin": linkedin}
DETAIL = {"google": google_detail, "microsoft": microsoft_detail, "intuit": lambda row, site: intuit_detail(row["url"]), "oracle": oracle_detail, "servicenow": servicenow_detail,
          "workday": workday_detail, "linkedin": linkedin_detail}

def read_site(site, known):
    """Everything network-bound for one company. Returns (seen, rows, error)."""
    total, rows = 0, []
    try:
        for r in ADAPTERS[site["kind"]](site):
            total += 1
            if not C.title_clears_tier(r["title"]): continue
            if r["id"] not in known and site["kind"] in DETAIL:
                try: r.update({k: v for k, v in DETAIL[site["kind"]](r, site).items() if v})
                except Exception as e: print(f"  {site['company']}: no detail for {r['title'][:40]} ({type(e).__name__})")
                nap(0.8)
            rows.append(r)
    except Exception as e:
        return total, rows, f"{type(e).__name__}: {str(e)[:80]}"
    return total, rows, None

def main():
    sites = (yaml.safe_load((HERE / "watchlist.yaml").read_text()) or {}).get("sites", [])
    jobs = json.loads(C.STORE.read_text()) if C.STORE.exists() else {}
    now = C.now(); today = datetime.now(timezone.utc).date().isoformat()
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda st: read_site(st, set(jobs)), sites))
    for site, (total, rows, err) in zip(sites, results):
        kind, new = site["kind"], 0
        # First read of a site (or the first in a while): undated postings are not
        # new, just new to us, so they get no date rather than today's.
        prev = max((j.get("last_seen", "") for j in jobs.values() if j.get("company") == site["company"] and kind in j.get("sources", [])), default="")
        first_load = prev[:10] < (datetime.now(timezone.utc) - timedelta(days=7)).date().isoformat()
        for r in rows:
            j = jobs.setdefault(r["id"], {"first_seen": now, "sources": []})
            if "last_seen" not in j: new += 1
            elif j.get("posted"): r.pop("posted", None)      # keep the first date seen
            j.update({k: v for k, v in r.items() if v and k != "wd_path"})
            if not first_load: j.setdefault("posted", today)   # no date anywhere: first sighting stands in
            else: j.setdefault("posted", None)
            j.update({"company": site["company"], "last_seen": now, "detail_fetched": now})
            if kind not in j["sources"]: j["sources"].append(kind)
        flag = f"  !! {err}" if err else "  !! nothing returned: check this site" if total == 0 else ""
        print(f"  {site['company']:<12} {total:>4} seen  {len(rows):>3} design-leadership  {new:>3} new{flag}")
    C.STORE.write_text(json.dumps(jobs, indent=1))
    print(f"store now {len(jobs)}")

if __name__ == "__main__":
    main()
