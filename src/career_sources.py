"""Job discovery and isolated Chromium access. Listing text is untrusted data."""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timezone
from functools import lru_cache
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests

import search
import web_scrape

GOVERNMENT = {
    "SWE": "arbetsformedlingen.se", "NOR": "arbeidsplassen.nav.no",
    "DEU": "arbeitsagentur.de", "DNK": "workindenmark.dk", "FIN": "tyomarkkinatori.fi",
    "FRA": "francetravail.fr", "NLD": "werk.nl", "BEL": "vdab.be",
    "GBR": "findajob.dwp.gov.uk", "IRL": "jobsireland.ie", "USA": "usajobs.gov",
    "CAN": "jobbank.gc.ca", "AUS": "workforceaustralia.gov.au", "IND": "ncs.gov.in",
}
_FINLAND = "www.workinfinland.com"
_SWEDEN = "jobs.workinsweden.com"
_DIRECT_COUNTRIES = {_FINLAND: "FIN", _SWEDEN: "SWE"}
_DIRECT_HOSTS = {
    "workinfinland.com": _FINLAND,
    _FINLAND: _FINLAND,
    "workinsweden.com": _SWEDEN,
    "www.workinsweden.com": _SWEDEN,
    _SWEDEN: _SWEDEN,
}


def public_url(raw: str, *, canonical=True) -> str:
    try:
        u = urlsplit(str(raw or "").strip())
        if (u.scheme != "https" or not u.hostname or u.username or u.password
                or u.port not in (None, 443) or not re.fullmatch(r"[a-z0-9.-]+", u.hostname)):
            return ""
        if "\\" in u.netloc or not (1 <= len(u.geturl()) <= 2000):
            return ""
        if not canonical:
            return urlunsplit(("https", u.hostname, u.path or "/", u.query, ""))
        query = urlencode(sorted(
            (k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
            if not k.startswith("utm_") and k not in {"gh_src", "source", "ref", "trackingId"}
        ))
        path = u.path.rstrip("/") or "/"
        if u.hostname in {"jobs.lever.co", "jobs.eu.lever.co"}:
            path = path.removesuffix("/apply")
        return urlunsplit(("https", u.hostname, path, query, ""))
    except ValueError:
        return ""


def url_domain(url: str) -> str:
    return urlsplit(public_url(url, canonical=False)).hostname or ""


def source_domain(raw: str) -> str:
    url = public_url(raw if "://" in raw else "https://" + raw)
    if not url:
        raise ValueError("invalid_source")
    host = urlsplit(url).hostname or ""
    if "." not in host or host.endswith((".local", ".internal")):
        raise ValueError("invalid_source")
    return host


@lru_cache(maxsize=1)
def _geography():
    import geonamescache
    from countryinfo import all_countries

    geo = geonamescache.GeonamesCache()
    countries = {row["iso3"]: row["name"] for row in geo.get_countries().values()}
    codes = {row["iso"].casefold(): row["iso3"] for row in geo.get_countries().values()}
    codes.update({name.casefold(): code for code, name in countries.items()})
    cities: dict[str, set[str]] = {}
    for row in geo.get_cities().values():
        code = codes.get(row["countrycode"].casefold())
        if code:
            cities.setdefault(row["name"].casefold(), set()).add(code)
    borders = {row.iso().get("alpha3"): row.borders() or [] for row in all_countries() if row.iso()}
    return countries, codes, cities, borders


def region(location: str) -> tuple[str | None, list[str]]:
    countries, codes, cities, borders = _geography()
    suffix = location.rsplit(",", 1)[-1].strip().casefold()
    code = codes.get(suffix)
    if code is None:
        options = cities.get(suffix, set())
        code = next(iter(options)) if len(options) == 1 else None
    return code, sorted(countries[x] for x in borders.get(code, []) if x in countries)


def expand_country_lists(locations):
    """Split legacy lists of country names, but keep City, Country together."""
    expanded = []
    for location in locations:
        parts = [part.strip() for part in location.split(",")]
        if len(parts) > 1:
            countries = {name.casefold() for name in _geography()[0].values()}
            if all(part.casefold() in countries for part in parts):
                expanded.extend(parts)
                continue
        expanded.append(location)
    return list(dict.fromkeys(expanded))


def direct_host(domain, country=None):
    """Resolve a configured domain to its known public job-board adapter, if any."""
    host = _DIRECT_HOSTS.get(domain, "")
    return host if not country or _DIRECT_COUNTRIES.get(host) == country else ""


def date(raw) -> str:
    try:
        value = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        return ""


def visible_date(text: str, pattern: str) -> str:
    hit = re.search(pattern + r"\s*:?\s*(\d{4}-\d{2}-\d{2}|[A-Za-z]+ \d{1,2},? \d{4}|\d{1,2} [A-Za-z]+ \d{4})",
                    text, re.I)
    if not hit:
        return ""
    raw = hit[1].replace(",", "")
    if date(raw):
        return date(raw)
    for fmt in ("%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            continue
    return ""


def _board_response(host, path, params):
    url = f"https://{host}{path}"
    if not web_scrape._check_url(url).get("ok"):
        raise RuntimeError(f"{host}: job board unreachable.")
    try:
        response = requests.get(url, params=params, timeout=(5, 15), allow_redirects=False)
    except requests.RequestException:
        raise RuntimeError(f"{host}: job board unreachable.") from None
    if response.status_code != 200:
        raise RuntimeError(f"{host}: direct search returned HTTP {response.status_code}.")
    return response


def _place_key(text):
    raw = unicodedata.normalize("NFKD", str(text or "").casefold())
    return " ".join(re.sub(r"[^\w]+", " ", "".join(c for c in raw if not unicodedata.combining(c))).split())


def _board_city(location, code):
    countries, codes, _, _ = _geography()
    if codes.get(location.casefold()) == code or location.casefold() == countries.get(code, "").casefold():
        return ""
    city = _place_key(location.rsplit(",", 1)[0])
    return {"gothenburg": "goteborg", "helsingfors": "helsinki", "abo": "turku"}.get(city, city)


def discover_direct(role, location, level, host, cutoff, *, check=lambda: None):
    """Search a supported board through its public UI/API, without web-search fallback."""
    if host not in _DIRECT_COUNTRIES:
        return
    country = _DIRECT_COUNTRIES[host]
    code, _ = region(location)
    if code and code != country:
        return
    city = _board_city(location, country)
    keyword = f"{role} {level}".strip()
    feed = _finland_jobs(keyword, check=check) if host == _FINLAND else _sweden_jobs(keyword, check=check)
    for row in feed:
        places = row.pop("places")
        if city and city not in places:
            continue
        if row.get("postedDate") and row["postedDate"][:10] < cutoff[:10]:
            continue
        yield {**row, "sourceDomain": host, "discoveryMethod": "direct"}


def _finland_jobs(keyword, *, check):
    seen = set()
    for page in range(1, 13):
        check()
        response = _board_response(_FINLAND, "/api/jobs/", {"query": keyword, "limit": 50, "page": page})
        try:
            body = response.json()
            rows, pages = body["jobs"], body["totalPages"]
            if not isinstance(rows, list) or type(pages) is not int or pages < 0:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise RuntimeError(f"{_FINLAND}: unrecognized job-list response.") from None
        new = 0
        for item in rows:
            if not isinstance(item, dict):
                continue
            url = public_url(item.get("externalUrl", ""))
            title = str(item.get("title") or "").strip()[:240]
            if not url or not title or url in seen:
                continue
            seen.add(url)
            new += 1
            employer = item.get("employer")
            yield {"url": url, "title": title, "id": posting_id(url), "postedDate": date(item.get("datePosted")),
                   "lastDate": date(item.get("expireDate")) or None,
                   "places": {_place_key(employer.get("city"))} if isinstance(employer, dict) else set()}
        if page >= pages and (not rows or new):
            return
        if not new:
            raise RuntimeError(f"{_FINLAND}: direct search pagination stopped advancing.")
    raise RuntimeError(f"{_FINLAND}: more direct results than this search could cover.")


class _SwedenResults(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cards = []
        self.results = False
        self.more = ""

    def handle_starttag(self, tag, attributes):
        attr = dict(attributes)
        if attr.get("id") == "job-results":
            self.results = True
        if tag != "a":
            return
        if attr.get("id") == "job-load-more":
            self.more = attr.get("href") or ""
        if "data-job-card" in attr:
            try:
                data = json.loads(attr.get("data-job") or "")
            except json.JSONDecodeError:
                return
            if isinstance(data, dict):
                self.cards.append((attr.get("href") or "", data))


def _sweden_jobs(keyword, *, check):
    seen = set()
    shown = 0
    while True:
        check()
        params = {"s": keyword}
        if shown:
            params["shown"] = shown
        response = _board_response(_SWEDEN, "/jobs/", params)
        page = _SwedenResults()
        page.feed(response.text)
        if not page.results or (not page.cards and "No jobs match your search." not in response.text):
            raise RuntimeError(f"{_SWEDEN}: unrecognized job-list response.")
        new = 0
        for href, card in page.cards:
            url = public_url(urljoin(f"https://{_SWEDEN}/jobs/", href))
            title = str(card.get("job_title") or "").strip()[:240]
            if not title or not url or url_domain(url) != _SWEDEN or url in seen:
                continue
            seen.add(url)
            new += 1
            yield {"url": url, "title": title, "id": str(card.get("job_id") or posting_id(url)),
                   "postedDate": date(card.get("job_published_date")),
                   "places": {_place_key(card.get(key)) for key in ("job_municipality", "job_region")}}
        if page.cards and not new:
            raise RuntimeError(f"{_SWEDEN}: direct search pagination stopped advancing.")
        if not page.more:
            return
        next_url = urlsplit(urljoin(f"https://{_SWEDEN}/jobs/", page.more))
        value = dict(parse_qsl(next_url.query)).get("shown", "")
        if next_url.hostname != _SWEDEN or next_url.path != "/jobs/" or not re.fullmatch(r"[0-9]{1,4}", value):
            raise RuntimeError(f"{_SWEDEN}: unrecognized job-list pagination.")
        if not shown < int(value) <= 250:
            raise RuntimeError(f"{_SWEDEN}: more direct results than this search could cover.")
        shown = int(value)


def discover(role: str, location: str, level: str, domain: str, cutoff: str, *, check=lambda: None):
    """Search one scope; a failed page never advances that scope's watermark."""
    host_query = f"site:{domain}" if domain else "company careers jobs"
    clean = lambda text: re.sub(r'[\"\\\r\n]', " ", text)
    # Role words are discovery hints. Quoting them as a phrase excludes
    # postings that describe equivalent work under a different title.
    query = f'after:{cutoff[:10]} {host_query} {clean(role)[:65]} "{clean(location)[:50]}" {clean(level)[:30]}'
    seen = set()
    start = 1
    while True:
        check()
        result = search.webSearch(query, num=10, start=start)
        if not result.get("ok"):
            raise RuntimeError("Search provider unavailable")
        rows = result.get("items") or []
        fresh = []
        for row in rows:
            url = public_url(row.get("link") or row.get("url") or "")
            title = str(row.get("title") or "").strip()[:240]
            if not url or url in seen or not title:
                continue
            seen.add(url)
            u = urlsplit(url)
            if domain and not (u.hostname == domain or u.hostname.endswith("." + domain)):
                continue
            if not domain and any(u.hostname == host or u.hostname.endswith("." + host)
                                  for host in ("linkedin.com", "indeed.com", "glassdoor.com")):
                continue
            if u.path == "/" and not u.query:
                continue
            fresh.append({
                "url": url, "title": title, "postedDate": date(row.get("date")),
                "id": posting_id(url),
            })
        yield from fresh
        if len(rows) < 10 or not fresh:
            return
        start += 10


def posting_id(url: str) -> str:
    u = urlsplit(url)
    for key, value in parse_qsl(u.query):
        if key.casefold() in {"gh_jid", "jobid", "job_id", "id"} and value:
            return value[:120]
    return u.path.rsplit("/", 1)[-1][:120] or u.hostname


class Markup(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks = []

    def handle_data(self, data):
        self.chunks.append(data.strip())


def plain(text: str, limit: int = 14000) -> str:
    parser = Markup()
    parser.feed(str(text)[:limit * 3])
    return "\n".join(filter(None, parser.chunks))[:limit]


def job_schema(scripts):
    def walk(row):
        if isinstance(row, list):
            for value in row:
                yield from walk(value)
        elif isinstance(row, dict):
            kind = row.get("@type", [])
            if kind == "JobPosting" or isinstance(kind, list) and "JobPosting" in kind:
                yield row
            yield from walk(row.get("@graph"))

    for script in scripts:
        try:
            yield from walk(json.loads(script))
        except (ValueError, RecursionError):
            continue


class Browser:
    """One browser per queue task; each posting gets a fresh, restricted context."""

    def __enter__(self):
        try:
            from playwright.sync_api import sync_playwright
            self.driver = sync_playwright().start()
        except ImportError:
            raise RuntimeError("Chromium is unavailable. Install Playwright Chromium.") from None
        try:
            self.browser = self.driver.chromium.launch(headless=True)
            self.allowed_submission = None
            self.confirmation_url = ""
        except Exception:
            self.driver.stop()
            raise RuntimeError("Chromium is unavailable. Install Playwright Chromium.") from None
        return self

    def __exit__(self, *_):
        try:
            self.browser.close()
        finally:
            self.driver.stop()

    def open(self, url, *, application=False):
        if not public_url(url) or not web_scrape._check_url(url).get("ok"):
            raise ValueError("Posting URL is not public")
        context = self.browser.new_context(service_workers="block", accept_downloads=False)
        host = urlsplit(url).hostname
        checked = {host}
        self.navigation_url = url
        self.navigation_retry_after = ""
        page = None

        def allowed(address, navigation):
            parsed = urlsplit(address)
            if not public_url(address, canonical=False):
                return False
            if application and parsed.hostname != host:
                if navigation or parsed.hostname not in {"cdn.lever.co", "assets.lever.co"}:
                    return False
            if parsed.hostname not in checked:
                if not web_scrape._check_url(address).get("ok"):
                    return False
                checked.add(parsed.hostname)
            return True

        def guard(route):
            req = route.request
            try:
                if req.resource_type in {"font", "media", "image"} or not allowed(req.url, req.is_navigation_request()):
                    return route.abort()
                posting = req.method == "POST"
                if posting:
                    if not application or req.url != self.allowed_submission:
                        return route.abort()
                    self.allowed_submission = None
                elif req.method not in {"GET", "HEAD"}:
                    return route.abort()
                response = route.fetch(max_redirects=0, max_retries=0, timeout=15000)
                address = req.url
                for _ in range(5):
                    if response.status not in {301, 302, 303, 307, 308}:
                        if posting and response.ok and address != req.url:
                            self.confirmation_url = address
                        if req.is_navigation_request() and page is not None and req.frame == page.main_frame:
                            self.navigation_url = address
                            self.navigation_retry_after = response.headers.get("retry-after", "")
                        try:
                            return route.fulfill(response=response)
                        finally:
                            response.dispose()
                    next_url = urljoin(address, response.headers.get("location") or "")
                    code = response.status
                    response.dispose()
                    if next_url == address or not allowed(next_url, req.is_navigation_request()):
                        break
                    if posting and code not in {302, 303}:
                        break  # Never replay a POST.
                    address = next_url
                    response = context.request.get(address, max_redirects=0, max_retries=0, timeout=15000)
                return route.abort()
            except Exception:
                return route.abort()

        try:
            context.route("**/*", guard)
            context.route_web_socket("**/*", lambda ws: ws.close())
            page = context.new_page()
            page.set_default_timeout(10000)
            response = page.goto(url, wait_until="domcontentloaded", timeout=25000)
            return context, page, response.status if response else 0
        except Exception:
            context.close()
            raise

    def listing(self, url: str, *, resolve_application=True) -> dict:
        context, page, status = self.open(url)
        try:
            landing = self.navigation_url
            metadata = {"sourceDomain": url_domain(url), "listingUrl": landing,
                        "applicationUrl": "", "applicationDomain": ""}
            if status in {404, 410}:
                return {**metadata, "closed": True}
            if status >= 400 or not status:
                raise RuntimeError("Posting could not be opened")
            scripts = page.locator('script[type="application/ld+json"]').all_text_contents()
            listings = list(job_schema(script for script in scripts if len(script) < 250000))
            if len(listings) > 1:
                raise ValueError("Search result is a job index, not a posting")
            schema = next(iter(listings), {})
            text = page.locator("body").inner_text()[:16000]
            if re.search(r"\b(?:this (?:job|position|posting) (?:is no longer available|has been closed|has expired)|"
                         r"this job is no longer accepting applications)\b", text, re.I):
                return {**metadata, "closed": True}
            if not schema and not re.search(
                r"\b(?:responsibilities|qualifications|job description|about the role|what you.ll do|apply now|"
                r"arbetsuppgifter|kvalifikationer|om rollen|ansök nu|työtehtävät|tehtävän kuvaus|hae nyt|"
                r"arbeidsoppgaver|om stillingen|søk nå|arbejdsopgaver|om jobbet|søg nu)\b", text, re.I,
            ):
                raise ValueError("Search result could not be verified as a job posting.")
            description = plain(schema.get("description", "")) if schema else text
            if len(description.strip()) < 100:
                raise ValueError("Posting has no readable job description")
            ident = schema.get("identifier")
            end = schema.get("validThrough")
            # HTTP redirects are followed by the guarded request context. Resolve
            # relative links against the actual response URL, not page.url.
            linked = application_links(page, landing, schema)
            direct = known_application(landing) or schema.get("directApply") is True or has_application_form(page, landing)
            result = {
                **metadata,
                "description": description,
                "postedDate": date(schema.get("datePosted")) or visible_date(text, r"(?:posted(?: on)?|date posted|published)"),
                "lastDate": date(end) or visible_date(text, r"(?:apply by|closing date|application deadline)") or None,
                "sourceId": str(ident.get("value") or "")[:120] if isinstance(ident, dict) else "",
            }
            if isinstance(schema.get("title"), str) and schema["title"].strip():
                result["title"] = schema["title"].strip()[:240]
        finally:
            context.close()
        # Keep Apply-link navigation out of screening. Only accepted postings need it.
        result.update(_applicationLink=linked, _directApplication=direct)
        return self.resolve_listing(result) if resolve_application else result

    def resolve_listing(self, listing):
        result = dict(listing)
        linked, direct = result.pop("_applicationLink"), result.pop("_directApplication")
        landing = result["listingUrl"]
        destination = ""
        if linked:
            destination = self.application_landing(linked, seen={landing})
        elif linked is None and (direct or url_domain(landing) != result["sourceDomain"]):
            destination = landing
        result.update(applicationUrl=destination, applicationDomain=url_domain(destination),
                      applicationMethod=application_method(destination) if destination else None)
        return result

    def application_landing(self, address, *, seen):
        """Resolve public Apply links through a small number of GET-only hops."""
        for _ in range(3):
            if address in seen:
                return ""
            seen.add(address)
            try:
                context, page, status = self.open(address)
                try:
                    landing = self.navigation_url
                    if status != 200:
                        return ""
                    if known_application(landing):
                        return landing
                    if (url_domain(address) == url_domain(landing) and known_application(address)
                            and re.search(r"/(?:login|signin|sign-in)(?:/|$)", urlsplit(landing).path, re.I)):
                        return address  # Preserve the job-bound URL across sign-in.
                    next_address = application_links(page, landing, {})
                finally:
                    context.close()
            except Exception:
                return ""
            if next_address == "":
                return ""
            if next_address is None or next_address == landing:
                return landing
            seen.add(landing)
            address = next_address
        return ""


_APPLY_LABEL = re.compile(
    r"^(?:apply(?: now| here| online| for (?:this )?(?:job|position|role))?|"
    r"(?:go to )?(?:the )?application(?: form| website)?|"
    r"apply on (?:the )?(?:company|employer)(?:['’]s)? (?:site|website|careers site)|"
    r"ansök(?: nu| här| via arbetsgivarens webbplats)?|søk(?: her| nå| på stillingen)?|gå til søknad|"
    r"jetzt bewerben|zur bewerbung|über die internetseite des arbeitgebers bewerben|postuler)$", re.I
)


def application_links(page, landing, schema):
    actions = schema.get("potentialAction") or []
    if isinstance(actions, dict):
        actions = [actions]
    candidates = []
    for action in actions if isinstance(actions, list) else []:
        if isinstance(action, dict) and action.get("@type") == "ApplyAction":
            target = action.get("target")
            candidates.append(target.get("urlTemplate") if isinstance(target, dict) else target)
    if not candidates:
        links = page.locator("a[href]").evaluate_all("""els => els.filter(e => e.getClientRects().length)
            .slice(0, 1000).map(e => [e.getAttribute('href'), e.innerText, e.getAttribute('aria-label')])""")
        for href, text, label in links:
            if any(_APPLY_LABEL.fullmatch(" ".join((value or "").split())) for value in (text, label)):
                candidates.append(href)
    found = {public_url(urljoin(landing, href.strip()), canonical=False) for href in candidates
             if isinstance(href, str) and href.strip() and not href.strip().startswith("#")}
    found.discard("")
    found.discard(landing)
    # Do not select between conflicting application destinations.
    if not found:
        return None
    return next(iter(found)) if len(found) == 1 else ""


def has_application_form(page, landing):
    forms = page.locator("form").evaluate_all("""forms => forms
        .filter(f => f.method === 'post' && f.querySelector('input[type=email], input[type=file]'))
        .map(f => [f.getAttribute('action'), [...f.querySelectorAll('button[type=submit], input[type=submit]')]
            .filter(b => b.getClientRects().length).map(b => b.innerText || b.value || '')])""")
    return any(url_domain(urljoin(landing, action or "")) == url_domain(landing)
               and any(re.fullmatch(r"(?:submit (?:your )?application|send application|apply now)",
                                    " ".join(button.split()), re.I) for button in buttons)
               for action, buttons in forms)


def known_application(url):
    from career_application import application_url
    from career_browser import target

    return bool(application_url(url) or target(url))


def application_method(url: str) -> str:
    host = urlsplit(url).hostname or ""
    if host in {"jobs.lever.co", "jobs.eu.lever.co"}:
        return "lever"
    if host.endswith(".teamtailor.com"):
        return "teamtailor"
    if host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")):
        return "workday"
    if host.endswith("greenhouse.io"):
        return "greenhouse"
    if host.endswith("linkedin.com"):
        return "linkedin"
    return "website"
