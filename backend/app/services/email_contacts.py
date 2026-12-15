"""Local email drafts, public recruiting sources and explicit Hunter lookups."""
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import html
from sqlalchemy import update
from sqlmodel import select

from ..models import Application, Profile, get_contact, get_parsed, get_resume
from . import local_match
from .fetcher import _html_to_text
from .public_sources import public_page

ADDRESS = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}")
EXCLUDE = re.compile(r"accommodat|accessib|disabilit|fraud|ethics|hotline|abuse|privacy|vendor|agency|agencies|support|helpdesk|assistance|noreply|no-reply|security@|press@", re.I)
RECRUITING = re.compile(r"recruit|talent acquisition|hiring|careers?|jobs@|apply@|applications@|send (?:your )?(?:resume|cv)", re.I)
TECHNICAL = re.compile(r"engineering|engineer|developer|data scien|machine learning|technical lead", re.I)
SHARED = ("myworkdayjobs.com", "greenhouse.io", "lever.co", "ashbyhq.com", "linkedin.com",
          "gmail.com", "outlook.com", "yahoo.com", "icloud.com", "hotmail.com", "indeed.com")


def domain_name(value):
    host = (value or "").strip().lower().removeprefix("www.")
    if DOMAIN.fullmatch(host) and not any(host == d or host.endswith("." + d) for d in SHARED):
        return host
    return ""


def resolve_domain(job, post):
    domain = domain_name(post.company_domain)
    if domain:
        return domain
    # A posting hosted by a third party is never itself proof of the employer's domain.
    company = re.sub("[^a-z0-9]", "", post.company.lower())
    for address in ADDRESS.findall(job.raw_text or ""):
        host = domain_name(address.split("@")[1])
        if company and host and company in host.split(".")[:-1]:
            return host
    for link in [job.url, *re.findall(r"https://[a-zA-Z0-9.-]+", job.raw_text or "")]:
        try:
            host = domain_name(urlsplit(link).hostname)
        except ValueError:
            continue
        if company and host and company in host.split(".")[:-1]:
            return host.removeprefix("careers.").removeprefix("jobs.")
    return ""


def rank(contact):
    role = contact["role"]
    if RECRUITING.search(role):
        return 0
    return 1 if re.search("lead|manager|director|head", role, re.I) else 2


def public_contacts(text, url, domain):
    for line in text.splitlines():
        for match in ADDRESS.finditer(line):
            email = match.group().lower()
            context = line[max(0, match.start()-220):match.end()+110]
            host = domain_name(email.split("@")[1])
            if not host or (domain and host != domain and not host.endswith("." + domain)):
                continue
            if EXCLUDE.search(context) or not RECRUITING.search(context):
                continue
            yield dict(name="", role="Recruiting team", email=email, origin="Published",
                       url=url if url.startswith("https://") else "", evidence=context.strip())


def state(app):
    return json.loads(app.email_json or '{"contacts":[],"credits":0}')


def merge(data, candidates):
    known = {c["email"] for c in data["contacts"]}
    for contact in sorted(candidates, key=rank):
        if contact["email"] not in known and len(data["contacts"]) < 3:
            data["contacts"].append(contact)
            known.add(contact["email"])
    data["contacts"].sort(key=rank)


def inspect_posting(app, job, post):
    data = state(app)
    domain = resolve_domain(job, post)
    data["domain"] = domain
    data["contacts"] = [c for c in data["contacts"] if c.get("origin") != "Posting" or c.get("body") or c.get("sent")]
    contacts = public_contacts(job.raw_text or "", job.url, domain)
    merge(data, [dict(c, origin="Posting") for c in contacts
                 if domain or re.match(r"(?i)^(careers?|jobs|recruiting|talent|hiring|applications)@", c["email"])])
    app.email_json = json.dumps(data)


def discover(domain):
    """Bound the crawl to the employer's HTTPS pages and their recruiting links."""
    home = "https://" + domain
    queue = [home, home + "/careers", home + "/team"]
    seen, found = set(), []
    readable = 0
    while queue and len(seen) < 5 and len(found) < 3:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            raw = public_page(url, [domain])
            root = html.fromstring(raw)
            readable += 1
            for node in root.xpath("//a[@href]"):
                href = node.get("href")
                if href.lower().startswith("mailto:"):
                    node.text = (node.text or "") + " " + href[7:].split("?")[0]
                elif re.search(r"recruit|careers|team|people|engineering|join.us", href, re.I):
                    target = urljoin(url, href).split("#")[0]
                    if target.startswith("https://") and target not in seen:
                        queue.append(target)
            for node in root.xpath("//a[starts-with(@href,'mailto:')]"):
                email = node.get("href")[7:].split("?")[0].lower()
                if not ADDRESS.fullmatch(email) or email.split("@")[1] != domain:
                    continue
                for block in node.iterancestors():
                    excerpt = " ".join(block.text_content().split())
                    if len(excerpt) > 400 or excerpt.count("@") > 1 or EXCLUDE.search(excerpt):
                        break
                    if TECHNICAL.search(excerpt) or RECRUITING.search(excerpt):
                        heading = block.xpath(".//h2|.//h3|.//h4|.//strong")
                        name = heading[0].text_content().strip() if heading else ""
                        if not re.fullmatch(r"[A-Z][a-z'-]+ [A-Z][a-z'-]+", name) or RECRUITING.search(name) or TECHNICAL.search(name):
                            name = ""
                        if name or RECRUITING.search(excerpt):
                            role = "Recruiting team" if RECRUITING.search(excerpt) else "Engineering team"
                            found.append(dict(email=email, name=name, origin="Published",
                                              role=role, evidence=excerpt, url=url))
                        break
            found.extend(public_contacts(_html_to_text(html.tostring(root, encoding="unicode")), url, domain))
        except (ValueError, OSError, httpx.HTTPError, html.etree.ParserError):
            continue
    return found, readable


def hunter(domain):
    key = os.getenv("HUNTER_API_KEY")
    if not key:
        raise ValueError("Set HUNTER_API_KEY on the server and restart Tailored.")
    try:
        response = httpx.get("https://api.hunter.io/v2/domain-search",
            params=dict(domain=domain, limit=10, department="hr,it,product,research",
                        required_field="full_name,position", verification_status="valid", provenance="found"),
            headers={"X-API-KEY": key}, timeout=15, follow_redirects=False)
        response.raise_for_status()
        result = []
        for row in response.json()["data"]["emails"]:
            role = row.get("position") or ""
            email = (row.get("value") or "").lower()
            if not ADDRESS.fullmatch(email) or email.split("@")[1] != domain:
                continue
            if not (RECRUITING.search(role) or TECHNICAL.search(role)) or EXCLUDE.search(role + " " + email):
                continue
            if (row.get("verification") or {}).get("status") != "valid" or row.get("provenance") == "inferred":
                continue
            url = next((s["uri"] for s in row.get("sources", []) if (s.get("uri") or "").startswith("https://")), "")
            if not url:
                continue
            name = " ".join(filter(None, [row.get("first_name"), row.get("last_name")]))
            result.append(dict(name=name, role=role, email=email, origin="Hunter verified", url=url))
        usage = response.headers.get("X-Credits-Used")
        return result, float(usage) if usage else None
    except httpx.HTTPStatusError as error:
        raise ValueError(f"Hunter returned HTTP {error.response.status_code}. Check the key and credit balance.") from None
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        raise ValueError("Hunter lookup unavailable. Check usage before retrying.") from None


def compose(app, post, resume, sender, contact):
    role = post.title.strip() or "open engineering position"
    first = contact["name"].split()[0] if contact["name"].strip() else "there"
    opening = "I recently applied for" if app.applied_at else "I'm interested in"
    company = " at " + post.company if post.company and post.company != "Unknown" else ""
    bullets = [b for s in resume.sections if s.type in ("experience", "projects") for item in s.items for b in item.bullets]
    focus = local_match.terms(" ".join([role, *post.responsibilities, *post.must_haves]))
    eligible = [b for b in bullets if re.match(r"^(?:[A-Z]\w+ed|Built|Led|Wrote|Made|Ran|Taught|Gave) ", b)]
    proof = max(eligible, key=lambda b: len(local_match.terms(b) & focus), default="")
    example = " I " + proof[0].lower() + proof[1:].rstrip(".") + "." if proof else ""
    question = ("What experience does the team most value when reviewing applications for this role?"
                if rank(contact) == 0 else "What would you want someone joining the team to tackle first?")
    contact["subject"] = f"Question about the {role} role"
    contact["body"] = f"Hi {first},\n\n{opening} the {role} role{company}.{example}\n\n{question}\n\nThanks,\n{sender}"


def panel(session, app, job):
    data = state(app)
    post = get_parsed(job) or local_match.extract(job.raw_text or "")[0]
    data["domain"] = data.get("domain") or resolve_domain(job, post)
    if app.outreach_json and not data.get("imported"):
        data["imported"] = True
        old = json.loads(app.outreach_json).get("contacts", [])
        merge(data, [dict(name=c["name"], role=c["role"], origin="Published", email=c["email"].lower(),
                          url=c.get("email_source_url") or "", evidence=c.get("email_evidence_quote"),
                          subject=c["email_subject"], body=c["email_body"]) for c in old if c.get("email")])
    if data["domain"] and not app.email_json:
        merge(data, [dict(c, origin="Posting") for c in public_contacts(job.raw_text or "", job.url, data["domain"])])
    resume = get_resume(app)
    if resume:
        sender = get_contact(session.get(Profile, app.profile_id)).name
        for contact in data["contacts"]:
            if not contact.get("body"):
                compose(app, post, resume, sender, contact)
    return data


def present(session, app, data):
    history = {}
    for other_id, raw in session.exec(select(Application.id, Application.email_json).where(
            Application.profile_id == app.profile_id, Application.email_json.is_not(None), Application.id != app.id)):
        for c in json.loads(raw)["contacts"]:
            if c.get("sent") and c["sent"] > history.get(c["email"], {}).get("date", ""):
                history[c["email"]] = dict(date=c["sent"], id=other_id)
    return dict(**data, history=history, hunter=bool(os.getenv("HUNTER_API_KEY")))


def change(session, app, job, action):
    data = panel(session, app, job)
    email = action.email.strip().lower()
    if action.kind in ("public", "hunter"):
        domain = domain_name(action.domain or data.get("domain"))
        if not domain:
            raise ValueError("Enter the employer's official website domain first.")
        data["domain"] = domain
        if len(data["contacts"]) >= 3:
            raise ValueError("Review your three saved contacts before looking up more.")
        if action.kind == "public":
            found, count = discover(domain)
            data["message"] = f"Read {count} employer pages. Found {len(set(c['email'] for c in found))} recruiting addresses."
        else:
            found, credits = hunter(domain)
            data["credits"] += credits or 0
            data["message"] = f"Hunter returned {len(found)} eligible contacts. Credits used: {credits if credits is not None else 'unknown'}."
        merge(data, found)
    elif action.kind == "manual":
        if not ADDRESS.fullmatch(email) or not domain_name(email.split("@")[1]) or EXCLUDE.search(email):
            raise ValueError("Enter a professional recruiting or team email.")
        if len(data["contacts"]) >= 3 or any(c["email"] == email for c in data["contacts"]):
            raise ValueError("Already saved or all three slots are in use.")
        merge(data, [dict(name=action.name.strip(), role=action.role.strip() or "Team member",
                          email=email, origin="Manual", url="")])
    else:
        contact = next((c for c in data["contacts"] if c["email"] == email), None)
        if not contact:
            raise ValueError("Contact no longer available.")
        if action.kind == "remove":
            if contact.get("sent"):
                raise ValueError("Sent contacts are kept for outreach history.")
            data["contacts"].remove(contact)
        else:
            if not action.subject.strip() or not action.body.strip():
                raise ValueError("Provide a subject and message.")
            contact.update(subject=action.subject.strip(), body=action.body.strip())
            if action.kind == "sent" and not contact.get("sent"):
                contact["sent"] = datetime.now(timezone.utc).isoformat()
    sender = get_contact(session.get(Profile, app.profile_id)).name
    post = get_parsed(job) or local_match.extract(job.raw_text or "")[0]
    for contact in data["contacts"]:
        if not contact.get("body"):
            compose(app, post, get_resume(app), sender, contact)
    result = session.execute(update(Application).where(
        Application.id == app.id, Application.email_json == app.email_json,
        Application.version == app.version
    ).values(email_json=json.dumps(data)))
    if not result.rowcount:
        raise ValueError("Outreach changed. Refresh before editing.")
    session.commit()
    return present(session, app, data)
