from __future__ import annotations

import html
import json
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
import trafilatura

from ..schemas import FetchResult
from .public_sources import public_response

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# Less page text than this is almost never a posting: it is a JavaScript shell
# ("You need to enable JavaScript to run this app."), a cookie notice, or an
# error page. The MCP workflow guide gives agents the same figure for the same
# judgement.
MIN_POSTING_CHARS = 400

_JSON_LD = re.compile(
    r"<script\b[^>]*\btype\s*=\s*[\"']application/ld\+json[\"'][^>]*>(.*?)</script\s*>",
    re.IGNORECASE | re.DOTALL,
)


def posting_problem(text: str) -> str:
    body = " ".join(text.split())
    if not body or len(text) > 200_000 or body.startswith(("{", "[{")):
        return "No readable job description was found."
    if len(re.sub(r"https?://\S+", "", body, flags=re.I).split()) < 8:
        return "Paste the full job description, including the role and qualifications, instead of a link."
    if re.search(r"job (?:has expired|is no longer available|has been filled)|position (?:has been filled|is closed)|no longer accepting applications|this posting has expired", body, re.I):
        return "This position appears closed or expired."
    if re.search(r"first name.{0,80}last name.{0,160}(?:attach|resume|upload|email)|upload (?:your )?resume.{0,80}first name", body, re.I) and not _sections(body):
        return "The site returned an application form."
    if re.search(r"verify (?:that )?you are human|enable javascript (?:to|and)|sign in to (?:view|continue)|access denied|complete the captcha", body, re.I):
        return "The site returned an access check or application form."
    return ""


def _sections(text: str) -> int:
    return sum(bool(re.search(pattern, text, re.I)) for pattern in (
        r"requirements|qualifications|you bring|experience|must have|what we.look for",
        r"responsibilities|you.ll do|you will|the role|duties",
        r"preferred|nice.to.have|bonus points",
    ))


def fetch_posting(url: str, timeout: float = 20.0) -> FetchResult:
    """Fetch a job posting URL and extract readable text.

    Never raises: every failure mode collapses to
    FetchResult(status="needs_paste", reason=...), which the pipeline maps to
    the needs_paste flow (user pastes the posting text manually).
    """
    if ".myworkdayjobs.com/" in url:
        workday = _workday_posting(url, timeout)
        if workday:
            return FetchResult(status="fetched", text=workday)
    try:
        resp = public_response(url, timeout=timeout, headers=BROWSER_HEADERS)
    except httpx.HTTPStatusError as exc:
        return FetchResult(status="needs_paste", reason=f"HTTP {exc.response.status_code}")
    except Exception as exc:  # noqa: BLE001 - any transport error -> paste flow
        return FetchResult(status="needs_paste", reason=str(exc))

    if resp.status_code != 200:
        return FetchResult(status="needs_paste", reason=f"HTTP {resp.status_code}")

    content_type = resp.headers.get("content-type", "")
    if "text/html" not in content_type:
        return FetchResult(
            status="needs_paste",
            reason=f"unsupported content-type: {content_type or 'unknown'}",
        )

    result = extract_html(resp.text)
    if result.renderable and "gh_jid" in resp.url.params:
        greenhouse = _greenhouse_posting(str(resp.url), timeout)
        if greenhouse:
            return FetchResult(status="fetched", text=greenhouse)
    # iCIMS sometimes puts the entire posting inside a job-specific frame.
    if result.status == "needs_paste" and (resp.url.host or "").endswith(".icims.com"):
        frame = re.search(r'<iframe[^>]+src=["\x27]([^"\x27]+)', resp.text, re.I)
        if frame:
            try:
                target = urljoin(str(resp.url), html.unescape(frame[1]))
                return extract_html(public_response(target, allowed_domains=["icims.com"], timeout=timeout).text)
            except (httpx.HTTPError, ValueError, OSError):
                pass
    return result


def _workday_posting(url: str, timeout: float) -> str:
    """Read the public job description used by the Workday careers page."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    path = re.fullmatch(r"/(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)(/job/.+)", parts.path)
    if not path or not host.endswith(".myworkdayjobs.com"):
        return ""
    tenant = host.split(".")[0]
    endpoint = f"https://{host}/wday/cxs/{tenant}/{path[1]}{path[2]}"
    try:
        response = public_response(endpoint, allowed_domains=[host], timeout=timeout)
        info = response.json()["jobPostingInfo"]
        text = _html_to_text(info["jobDescription"])
        if len(text) >= MIN_POSTING_CHARS and not posting_problem(text):
            return f"{info['title']}\n{info.get('hiringOrganization', {}).get('name') or tenant}\n{text}"
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, OSError):
        pass
    return ""


def _greenhouse_posting(url: str, timeout: float) -> str:
    """Some employer-hosted Greenhouse pages contain only a JavaScript shell."""
    parts = urlsplit(url)
    job_id = parse_qs(parts.query).get("gh_jid", [""])[0]
    host = parts.hostname or ""
    # A host label is only a lookup hint. Require the canonical URL and ID
    # to agree before using a public board's record.
    labels = host.split(".")
    board = labels[1] if len(labels) >= 3 and labels[0] in {"careers", "jobs", "www"} else labels[0]
    if not re.fullmatch(r"[0-9]{1,16}", job_id) or not re.fullmatch(r"[a-z0-9-]+", board):
        return ""
    endpoint = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}"
    try:
        data = public_response(endpoint, allowed_domains=["boards-api.greenhouse.io"], timeout=timeout).json()
        source = urlsplit(data["absolute_url"])
        if (str(data["id"]) != job_id or source.hostname != host
                or source.path.rstrip("/") != parts.path.rstrip("/")):
            return ""
        text = _posting_text({"title": data["title"], "description": data["content"],
                              "hiringOrganization": {"name": data["company_name"]},
                              "jobLocation": {"address": data["location"]["name"]}})
        return text if not posting_problem(text) else ""
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError, httpx.HTTPError, OSError):
        return ""


def extract_html(page: str) -> FetchResult:
    try:
        extracted = (trafilatura.extract(page, include_comments=False) or "").strip()
    except Exception:  # noqa: BLE001 - extraction failure -> JSON-LD/paste fallback
        extracted = ""
    title = re.search(r"<title[^>]*>([^<]{1,300})</title>", page, re.I)
    if title and len(extracted) >= MIN_POSTING_CHARS and not posting_problem(extracted):
        heading = html.unescape(title[1]).strip()
        if heading and heading not in extracted:
            extracted = heading + "\n" + extracted
    structured = _json_ld_posting_text(page)
    candidates = [extracted, structured]
    for block in re.findall(r'<script[^>]+id=["\x27]__NEXT_DATA__["\x27][^>]*>(.*?)</script>', page, re.I | re.S):
        try:
            data = json.loads(block)["props"]["pageProps"]["job"]
            candidates.append(_posting_text(data))
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            continue
    usable = [s for s in candidates if len(s) >= MIN_POSTING_CHARS and not posting_problem(s)]
    if usable:
        return FetchResult(status="fetched", text=max(usable, key=_sections))
    problem = posting_problem(extracted)
    if len(extracted) >= MIN_POSTING_CHARS or "expired" in problem:
        return FetchResult(status="needs_paste", reason=problem,
                           renderable=extracted.lstrip().startswith(("{", "[{")))

    if not extracted:
        return FetchResult(status="needs_paste", reason="no extractable text", renderable=True)
    return FetchResult(
        status="needs_paste",
        renderable=not re.search(r"sign in to|captcha|access denied|verify you are human", extracted, re.I),
        reason=(
            f"only {len(extracted)} characters of page text; the posting "
            "probably needs JavaScript to display"
        ),
    )


def resolve_posting(url: str) -> FetchResult:
    direct = fetch_posting(url)
    if direct.status == "fetched" and _sections(direct.text):
        return direct
    if direct.status == "needs_paste" and not direct.renderable:
        return direct
    rendered = render_posting(url)
    if rendered.status == "fetched" or direct.status != "fetched":
        return rendered
    return direct


def render_posting(url: str) -> FetchResult:
    """Run a public job page in a fresh, credential-free browser context."""
    from time import monotonic
    from playwright.sync_api import sync_playwright

    deadline = monotonic() + 25
    requests_left = 65
    remaining_bytes = 15_000_000

    def intercept(route):
        nonlocal requests_left, remaining_bytes
        request = route.request
        requests_left -= 1
        if (request.method != "GET" or request.resource_type not in
                {"document", "script", "xhr", "fetch", "stylesheet"} or
                requests_left < 0 or remaining_bytes <= 0 or monotonic() >= deadline):
            return route.abort()
        try:
            response = public_response(request.url, headers=BROWSER_HEADERS, redirects=False,
                                       timeout=min(5, deadline - monotonic()))
            remaining_bytes -= len(response.content)
        except Exception:
            return route.abort()
        route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--disable-background-networking", "--proxy-server=http://127.0.0.1:0",
                                               "--proxy-bypass-list=<-loopback>", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"])
            context = browser.new_context(service_workers="block", accept_downloads=False)
            context.route("**/*", intercept)
            context.route_web_socket("**/*", lambda ws: ws.close())
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=20000)
            while monotonic() < deadline:
                for frame in page.frames:
                    if frame != page.main_frame and "icims.com/" not in frame.url:
                        continue
                    result = extract_html(frame.content())
                    if result.status == "fetched" and _sections(result.text):
                        return result
                page.wait_for_timeout(500)
    except Exception:
        return FetchResult(status="needs_paste", reason="The public browser could not load the posting.")
    return FetchResult(status="needs_paste", reason="The rendered page had no readable qualifications.")


def _json_ld_posting_text(page: str) -> str:
    """Posting text from the first usable schema.org JobPosting, or "".

    Best effort, and it must not raise: a block that is malformed, nested past
    the recursion limit, or holds markup html.parser rejects is skipped, and a
    later block can still supply the posting.
    """
    for block in _JSON_LD.findall(page):
        try:
            for posting in _job_postings(json.loads(block, strict=False)):
                text = _posting_text(posting)
                if text:
                    return text
        except Exception:  # noqa: BLE001 - see docstring
            continue
    return ""


def _job_postings(node):
    """Every JobPosting object at the top level, in a list, or in an @graph."""
    if isinstance(node, list):
        for item in node:
            yield from _job_postings(item)
    elif isinstance(node, dict):
        kind = node.get("@type")
        if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
            yield node
        yield from _job_postings(node.get("@graph"))


def _posting_text(posting: dict) -> str:
    description = posting.get("description")
    if not isinstance(description, str):
        return ""
    if "<" not in description and "&lt;" in description:
        description = html.unescape(description)  # HTML escaped inside the JSON
    body = _html_to_text(description)
    for field in ("qualifications", "skills", "responsibilities", "experienceRequirements", "educationRequirements"):
        value = posting.get(field)
        if isinstance(value, str) and value not in body:
            body += "\n" + _html_to_text(value)
    if len(body) < MIN_POSTING_CHARS:
        return ""
    header = [_plain(posting.get("title"))]
    organization = posting.get("hiringOrganization")
    if isinstance(organization, dict):
        header.append(_plain(organization.get("name")))
    location = _location(posting.get("jobLocation"))
    if location:
        header.append(f"Location: {location}")
    return "\n".join([line for line in header if line] + ["", body])


def _location(job_location) -> str:
    places = job_location if isinstance(job_location, list) else [job_location]
    found = []
    for place in places:
        address = place.get("address") if isinstance(place, dict) else None
        if isinstance(address, dict):
            parts = [
                _plain(address.get(key))
                for key in ("addressLocality", "addressRegion", "addressCountry")
            ]
            text = ", ".join(part for part in parts if part)
        else:
            text = _plain(address)
        if text and text not in found:
            found.append(text)
    return "; ".join(found)


def _plain(value) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


class _TextOnly(HTMLParser):
    """Collects the text of an HTML fragment, a line per block element."""

    _BLOCKS = {
        "p", "div", "br", "ul", "ol", "li", "tr", "section", "dl", "dt", "dd",
        "h1", "h2", "h3", "h4", "h5", "h6",
    }
    _CELLS = {"td", "th"}
    _HIDDEN = {"style", "script"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._HIDDEN:
            self._hidden += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in self._BLOCKS:
            self.parts.append("\n")
        elif tag in self._CELLS:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self._HIDDEN:
            self._hidden = max(0, self._hidden - 1)
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._hidden:
            self.parts.append(data)


def _html_to_text(fragment: str) -> str:
    parser = _TextOnly()
    parser.feed(fragment)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line and line != "-")
