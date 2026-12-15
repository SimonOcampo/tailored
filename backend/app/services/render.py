"""Rendering: ResumeDoc -> standalone HTML (Jinja) -> PDF (Playwright), plus plain-text cover letters.

Templates live in backend/templates/: a shared structural base.css plus one
directory per template (template.html + style.css). CSS is inlined into a
<style> tag so every rendered HTML document is fully standalone.
"""
from __future__ import annotations

import base64
import functools
import html
import json
import re
import unicodedata
from io import BytesIO
from dataclasses import dataclass
from pathlib import Path

import markdown as markdown_lib
from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..schemas import Contact, ResumeDoc
from .resume_guidance import format_resume_date, contact_links, display_url, safe_web_url

TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "templates"
FONTS_DIR = TEMPLATES_DIR / "fonts"

STRUCTURES = ("experience-first", "projects-forward", "education-first")
_REQUIRED_KEYS = frozenset(
    {"name", "label", "description", "best_for", "structure", "order", "fonts"}
)


class TemplateManifestError(Exception):
    """A template.json is missing, malformed, or internally inconsistent."""


@dataclass(frozen=True)
class FontFace:
    """One @font-face declaration.

    `weight` is a string, not an int, because a variable font covers a range and
    declares it as "400 700". A single-weight static font declares "400".
    """

    family: str
    file: str
    weight: str
    style: str


@dataclass(frozen=True)
class TemplateManifest:
    name: str
    label: str
    description: str
    best_for: str
    structure: str
    order: int
    fonts: tuple[FontFace, ...]


def _parse_manifest(path: Path, directory_name: str) -> TemplateManifest:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TemplateManifestError(f"{path}: cannot read manifest: {exc}") from exc
    if not isinstance(raw, dict):
        raise TemplateManifestError(f"{path}: manifest must be a JSON object")
    missing = _REQUIRED_KEYS - set(raw)
    if missing:
        raise TemplateManifestError(
            f"{path}: manifest missing required key(s): {', '.join(sorted(missing))}"
        )
    if raw["name"] != directory_name:
        raise TemplateManifestError(
            f"{path}: manifest name {raw['name']!r} does not match its "
            f"directory {directory_name!r}"
        )
    if raw["structure"] not in STRUCTURES:
        raise TemplateManifestError(
            f"{path}: unknown structure {raw['structure']!r}; "
            f"expected one of {STRUCTURES}"
        )
    if not isinstance(raw["order"], int):
        raise TemplateManifestError(f"{path}: order must be an integer")
    if not isinstance(raw["fonts"], list):
        raise TemplateManifestError(
            f"{path}: fonts must be an array of font entries, "
            f"got {type(raw['fonts']).__name__}"
        )
    faces: list[FontFace] = []
    for entry in raw["fonts"]:
        try:
            faces.append(
                FontFace(
                    family=entry["family"],
                    file=entry["file"],
                    weight=str(entry["weight"]),
                    style=entry["style"],
                )
            )
        except (TypeError, KeyError) as exc:
            raise TemplateManifestError(
                f"{path}: font entry {entry!r} missing key {exc}"
            ) from exc
    return TemplateManifest(
        name=raw["name"],
        label=raw["label"],
        description=raw["description"],
        best_for=raw["best_for"],
        structure=raw["structure"],
        order=raw["order"],
        fonts=tuple(faces),
    )


def load_registry(templates_dir: Path) -> dict[str, TemplateManifest]:
    """Scan a templates directory and return manifests keyed by name, order-sorted.

    Directories whose name starts with "_" or "." are partials, not templates,
    and "fonts" holds the vendored binaries. Everything else must carry a
    manifest: a directory without one is a template that would silently vanish
    from the UI, which is worse than a loud failure at import.
    """
    manifests: list[TemplateManifest] = []
    for entry in sorted(Path(templates_dir).iterdir()):
        if not entry.is_dir():
            continue
        if entry.name.startswith(("_", ".")) or entry.name == "fonts":
            continue
        manifest_path = entry / "template.json"
        if not manifest_path.is_file():
            raise TemplateManifestError(
                f"{entry}: template directory has no template.json"
            )
        manifests.append(_parse_manifest(manifest_path, entry.name))
    manifests.sort(key=lambda m: m.order)
    return {m.name: m for m in manifests}


TEMPLATE_REGISTRY: dict[str, TemplateManifest] = load_registry(TEMPLATES_DIR)
TEMPLATES: tuple[str, ...] = tuple(TEMPLATE_REGISTRY)

_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(),
)


_env.filters["resume_date"] = format_resume_date


@functools.lru_cache(maxsize=None)
def _font_css(template: str) -> str:
    """@font-face declarations with base64-inlined woff2 for one template.

    Cached per process, so a font is base64-encoded once per template per run.
    Inlining matters: render_pdf calls page.set_content(html) with no base URL,
    so an externally referenced font would be silently dropped and the PDF would
    render in a fallback face without any error.
    """
    manifest = TEMPLATE_REGISTRY.get(template)
    if manifest is None:
        raise ValueError(f"Unknown template {template!r}; expected one of {TEMPLATES}")
    blocks: list[str] = []
    for face in manifest.fonts:
        path = FONTS_DIR / face.file
        payload = base64.b64encode(path.read_bytes()).decode("ascii")
        blocks.append(
            "@font-face {\n"
            f"  font-family: '{face.family}';\n"
            f"  font-style: {face.style};\n"
            f"  font-weight: {face.weight};\n"
            "  font-display: block;\n"
            f"  src: url(data:font/woff2;base64,{payload}) format('woff2');\n"
            "}"
        )
    return "\n".join(blocks)


def _load_css(template: str) -> tuple[str, str]:
    """Return (base_css, style_css) for a template; raise on unknown template.

    style_css carries the template's @font-face declarations ahead of its own
    rules, so the single {{ style_css }} slot in template.html stays sufficient.
    """
    if template not in TEMPLATE_REGISTRY:
        raise ValueError(f"Unknown template {template!r}; expected one of {TEMPLATES}")
    base_css = (TEMPLATES_DIR / "base.css").read_text(encoding="utf-8")
    style_css = (TEMPLATES_DIR / template / "style.css").read_text(encoding="utf-8")
    font_css = _font_css(template)
    if font_css:
        style_css = f"{font_css}\n\n{style_css}"
    return base_css, style_css


@functools.lru_cache(maxsize=1)
def _edit_css() -> str:
    """Affordances for the editable preview. Never reaches an exported file."""
    return (TEMPLATES_DIR / "edit_mode.css").read_text(encoding="utf-8")


def render_resume_html(
    resume: ResumeDoc, template: str, *, edit_mode: bool = False
) -> str:
    """Render a ResumeDoc into a fully standalone HTML document.

    edit_mode is the on-screen preview only: it adds the data-edit-path /
    data-node-path / data-delete-path vocabulary the frontend harvest reads,
    marks Master Profile facts locked, and appends edit_mode.css. Every export
    path leaves it off. The Headless layout keeps the same JSON edit paths;
    the legacy partials remain available for compatibility checks.
    """
    base_css, _legacy_style_css = _load_css(template)
    # The supplied template is authoritative for resumes. Retain bundled font
    # declarations for standalone compatibility, but not legacy identity rules.
    style_css = _font_css(template) + "\n\n" + (TEMPLATES_DIR / "resume_guide.css").read_text(encoding="utf-8")
    if edit_mode:
        style_css = f"{style_css}\n\n{_edit_css()}"
    tpl = _env.get_template("headless_resume.html")
    order = {kind: index for index, kind in enumerate(
        ("education", "certifications", "skills", "experience", "projects", "extras")
    )}
    # Stable sort preserves the selected evidence order and original editor paths.
    order["projects"] = order["experience"]
    section_order = sorted(range(len(resume.sections)), key=lambda i: order[resume.sections[i].type])
    return tpl.render(
        resume=resume,
        base_css=base_css,
        style_css=style_css,
        json_ld=_json_ld_payload(resume),
        edit_mode=edit_mode,
        section_order=section_order,
        has_education=any(s.type == "education" and s.items for s in resume.sections),
        has_certifications=any(s.type == "certifications" and s.items for s in resume.sections),
        contact_links=contact_links(resume.contact),
        display_url=display_url,
        safe_web_url=safe_web_url,
    )


def render_cover_letter_html(cover_md: str, contact: Contact, template: str) -> str:
    """Markdown cover letter -> standalone HTML in the chosen template's style."""
    base_css, style_css = _load_css(template)
    body_html = markdown_lib.markdown(html.escape(cover_md))
    tpl = _env.get_template("cover_letter.html")
    return tpl.render(
        body_html=body_html, contact=contact, base_css=base_css, style_css=style_css
    )


def render_ats_text(resume: ResumeDoc) -> str:
    """Deterministic ATS-safe plain text. No tabs, no wrapping.

    Layout:
      NAME (upper)
      email | phone | location   (present fields only, " | "-joined)
      label: url                 (one line per link)
      <blank>
      HEADLINE (upper)
      summary
      <blank before each section>
      TITLE (upper)
      '=' * len(title)
      items (per-type formats; see per-branch code below)
    Ends with exactly one trailing newline.
    """
    lines: list[str] = []
    c = resume.contact
    lines.append(c.name.upper())
    if c.authorization_note:
        lines.append(c.authorization_note)
    contact_bits = [b for b in (c.email, c.phone, c.location) if b]
    if contact_bits:
        lines.append(" | ".join(contact_bits))
    for link in c.links:
        lines.append(f"{link.label}: {link.url}")
    lines.append("")
    lines.append(resume.headline.upper())
    lines.append(resume.summary)

    for section in resume.sections:
        lines.append("")
        title = section.title
        if section.type == "education":
            title = "Education & Certificates" if any(s.type == "certifications" and s.items for s in resume.sections) else "Education"
        lines.append(title.upper())
        lines.append("=" * len(title))
        if section.type == "experience":
            for item in section.items:
                head = (
                    f"{item.role.upper()} — {item.company} "
                    f"({item.start}–{item.end or 'present'})"
                )
                if item.location:
                    head += f" [{item.location}]"
                lines.append(head)
                for bullet in item.bullets:
                    lines.append(f"- {bullet}")
        elif section.type == "projects":
            for item in section.items:
                head = item.name
                lines.append(head)
                for bullet in item.bullets:
                    lines.append(f"- {bullet}")
                if item.url:
                    lines.append(item.url)
        elif section.type == "skills":
            for group in section.groups:
                lines.append(f"{group.label}: {', '.join(group.items)}")
        elif section.type == "education":
            for item in section.items:
                line = f"{item.credential}, {item.institution}"
                if item.year:
                    line += f" ({item.year})"
                if item.detail:
                    line += f" — {item.detail}"
                lines.append(line)
        elif section.type == "certifications":
            for item in section.items:
                line = item.name
                if item.issuer:
                    line += f" — {item.issuer}"
                if item.year:
                    line += f" ({item.year})"
                lines.append(line)
        elif section.type == "extras":
            for item in section.items:
                lines.append(f"- {item}")
    return "\n".join(lines) + "\n"


def _dated_role(role_type: str, item, **linked: dict) -> dict:
    """One schema.org Role wrapping `linked`, qualified by the item's dates.

    `linked` is the single repeated property, e.g. `worksFor={...Organization}`
    for an OrganizationRole. `endDate` is omitted when the item has no end date,
    which is how schema.org expresses an ongoing role - emitting a placeholder
    such as "Present" would be a string where a Date is expected.

    Dates are passed through verbatim. The resume schema types them as free text
    and the tailoring contract requires them to be copied from the master
    profile unchanged, so this is deliberately not the place that reformats or
    validates them.
    """
    role: dict = {"@type": role_type, "roleName": item.role, "startDate": item.start}
    if item.end:
        role["endDate"] = item.end
    role.update(linked)
    return role


def resume_json_ld(resume: ResumeDoc) -> dict:
    """A schema.org Person describing this resume.

    Additive machine readability for the HTML export. Keys with no value are
    omitted rather than emitted empty, because an empty schema.org property is
    worse than an absent one: it asserts the absence of a fact.

    Employment history goes through the schema.org **Role pattern**: the Role is
    inserted between the Person and the value, and the property is repeated on
    the Role, which carries `startDate`/`endDate`. schema.org requires this -
    `worksFor` is defined as "Organizations that the person works for", present
    tense, and `hasOccupation` says outright "For past professions, use Role for
    expressing dates". A bare `{"@type": "Organization", "name": ...}` per
    employer would assert that every job on the resume is held right now, and
    that is the false fact the paragraph above forbids. The Role also carries
    `roleName`, which is what lets a consumer join an occupation to the employer
    it was held at - as parallel undated arrays, the graph could not say who did
    what, where, or when.
    """
    contact = resume.contact
    data: dict = {
        "@context": "https://schema.org",
        "@type": "Person",
        "name": contact.name,
    }
    if contact.email:
        data["email"] = contact.email
    if contact.phone:
        data["telephone"] = contact.phone
    if contact.location:
        data["address"] = {
            "@type": "PostalAddress",
            "addressLocality": contact.location,
        }
    urls = [link.url for link in contact.links if link.url]
    if urls:
        data["url"] = urls[0]
        data["sameAs"] = urls
    if resume.headline:
        data["jobTitle"] = resume.headline
    if resume.summary:
        data["description"] = resume.summary

    occupations: list[dict] = []
    organizations: list[dict] = []
    alumni: list[dict] = []
    credentials: list[dict] = []
    skills: list[str] = []

    for section in resume.sections:
        if section.type == "experience":
            for item in section.items:
                occupation: dict = {"@type": "Occupation", "name": item.role}
                if item.location:
                    occupation["occupationLocation"] = {
                        "@type": "Place",
                        "name": item.location,
                    }
                occupations.append(
                    _dated_role("Role", item, hasOccupation=occupation)
                )
                organizations.append(
                    _dated_role(
                        "OrganizationRole",
                        item,
                        worksFor={"@type": "Organization", "name": item.company},
                    )
                )
        elif section.type == "education":
            for item in section.items:
                alumni.append(
                    {"@type": "EducationalOrganization", "name": item.institution}
                )
                credentials.append(
                    {
                        "@type": "EducationalOccupationalCredential",
                        "name": item.credential,
                        "recognizedBy": {
                            "@type": "EducationalOrganization",
                            "name": item.institution,
                        },
                    }
                )
        elif section.type == "certifications":
            for item in section.items:
                credential: dict = {
                    "@type": "EducationalOccupationalCredential",
                    "name": item.name,
                }
                if item.issuer:
                    credential["recognizedBy"] = {
                        "@type": "Organization",
                        "name": item.issuer,
                    }
                credentials.append(credential)
        elif section.type == "skills":
            for group in section.groups:
                skills.extend(group.items)

    if occupations:
        data["hasOccupation"] = occupations
    if organizations:
        data["worksFor"] = organizations
    if alumni:
        data["alumniOf"] = alumni
    if credentials:
        data["hasCredential"] = credentials
    if skills:
        data["knowsAbout"] = skills
    return data


def _json_ld_payload(resume: ResumeDoc) -> str:
    """resume_json_ld serialized for safe embedding inside a <script> element.

    Every "<" becomes the JSON escape \\u003c. That is exhaustive: it neutralises
    "</script>" and "<!--" alike, and the result is still valid JSON. This is the
    one place Jinja autoescaping is bypassed, so it does the escaping itself.
    """
    return json.dumps(resume_json_ld(resume), ensure_ascii=False).replace(
        "<", "\\u003c"
    )


def render_pdf(html: str, out_path: Path, page_size: str = "Letter") -> None:
    """Print HTML to PDF via headless Chromium (Playwright sync API)."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(_render_pdf_bytes(html, page_size))


def _render_pdf_bytes(html: str, page_size: str) -> bytes:
    from playwright.sync_api import sync_playwright  # lazy: fast tests never need it

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html, wait_until="load")
            return _print_pdf(page, page_size)
        finally:
            browser.close()


def _print_pdf(page, page_size: str) -> bytes:
    return page.pdf(format=page_size, print_background=True,
                    margin={side: "0.5in" for side in ("top", "right", "bottom", "left")})


def cited_bullets(resume: ResumeDoc, notes: str) -> tuple[str, ...]:
    """Resolve the writer's Evidence line against actual bullets before fitting."""
    bullets = [bullet for section in resume.sections
               if section.type in {"experience", "projects"}
               for item in section.items for bullet in item.bullets]
    protected = {}
    for line in re.findall(r"(?im)^[ \t]*(?:[-*] )?(?:\*\*)?Evidence:(.*)$", notes):
        for excerpt in re.findall(r'"([^"]+)"', line):
            matches = [bullet for bullet in bullets if excerpt in bullet]
            if len(matches) != 1:
                raise ValueError(f'Quote a unique, exact work or project bullet excerpt instead of "{excerpt}".')
            protected[matches[0]] = None
    return tuple(protected)


@dataclass(frozen=True)
class EvidencePlacement:
    early: tuple[str, ...] = ()
    late: tuple[str, ...] = ()
    unmeasurable: tuple[str, ...] = ()

    def add_to_notes(self, notes: str) -> str:
        messages = []
        if self.late:
            messages.append("Priority evidence below the top half of page one: " + " / ".join(self.late))
        if self.unmeasurable:
            messages.append("PDF placement could not be verified for: " + " / ".join(self.unmeasurable))
        return "\n\n".join([notes.rstrip(), *messages]) if messages else notes


def _measure_evidence(pdf: bytes, evidence: tuple[str, ...]) -> EvidencePlacement:
    """Locate complete cited bullets in the Chromium PDF's text coordinates."""
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    def normalized(value: str) -> str:
        return " ".join(unicodedata.normalize("NFKC", value).split())

    chunks = []
    try:
        reader = PdfReader(BytesIO(pdf))
        first = reader.pages[0]
        midpoint = (float(first.mediabox.top) + float(first.mediabox.bottom)) / 2

        def collect(text, cm, tm, font, size):
            text = normalized(text)
            if not text:
                return
            baseline = cm[1] * tm[4] + cm[3] * tm[5] + cm[5]
            vertical_scale = abs(cm[1] * tm[2] + cm[3] * tm[3])
            # Allow for descenders below the text baseline.
            bottom = baseline - size * vertical_scale / 4 if font and vertical_scale else None
            chunks.append((text, bottom))

        first.extract_text(visitor_text=collect)
        later_pages = [normalized(page.extract_text()) for page in reader.pages[1:]]
    except (PyPdfError, OSError, ValueError, IndexError, KeyError, TypeError):
        return EvidencePlacement(unmeasurable=evidence)

    first_page = " ".join(text for text, _ in chunks)
    pages = " ".join([first_page, *later_pages])
    spans = []
    offset = 0
    for text, bottom in chunks:
        spans.append((offset, offset + len(text), bottom))
        offset += len(text) + 1

    early, late, unmeasurable = [], [], []
    for bullet in evidence:
        pattern = r"(?<!\w)" + re.escape(normalized(bullet)) + r"(?!\w)"
        matches = list(re.finditer(pattern, pages))
        if len(matches) != 1:
            unmeasurable.append(bullet)
            continue
        match = matches[0]
        if match.end() > len(first_page):
            late.append(bullet)
            continue
        bottoms = [bottom for start, end, bottom in spans
                   if start < match.end() and end > match.start()]
        if not bottoms or any(bottom is None for bottom in bottoms):
            unmeasurable.append(bullet)
        elif all(bottom >= midpoint for bottom in bottoms):
            early.append(bullet)
        else:
            late.append(bullet)
    return EvidencePlacement(tuple(early), tuple(late), tuple(unmeasurable))


def _page_fit_candidates(resume: ResumeDoc, protected: set[str]):
    """Remove optional/lower-priority selections, never rewrite source facts."""
    def trim_items(section, minimum):
        for index in reversed(range(len(section.items))):
            if len(section.items) <= minimum:
                break
            if protected.isdisjoint(section.items[index].bullets):
                section.items.pop(index)
                yield

    def trim_bullets(section, minimum):
        for item in reversed(section.items):
            for index in reversed(range(len(item.bullets))):
                if len(item.bullets) <= minimum:
                    break
                if item.bullets[index] not in protected:
                    item.bullets.pop(index)
                    yield

    for section in list(resume.sections):
        if section.type in {"skills", "extras"}:
            resume.sections.remove(section)
            yield
    projects = [s for s in resume.sections if s.type == "projects"]
    work = [s for s in resume.sections if s.type == "experience"]
    for section in projects:
        yield from trim_items(section, 2)
    for section in projects + work:
        yield from trim_bullets(section, 2)
    for section in work:
        yield from trim_items(section, 2)
    for section in projects:
        yield from trim_items(section, 1)
    for section in projects + work:
        yield from trim_bullets(section, 1)
    for section in work:
        yield from trim_items(section, 1)
    for section in projects:
        if work and section.items and all(protected.isdisjoint(item.bullets) for item in section.items):
            resume.sections.remove(section)
            yield


def prepare_resume(resume: ResumeDoc, template: str, page_size: str = "Letter",
                   *, one_page: bool = False, tailoring_notes: str = "") -> ResumeDoc:
    """Return the actual document to save/preview/export, measured before save.

    Optional skills give way to work and projects. Model ordering determines
    project priority; work keeps its chronology. A hard limit fails explicitly
    if even minimal evidence cannot fit, rather than clipping text or shrinking
    body type. The bank and supplied ResumeDoc are never mutated.
    """
    return prepare_tailored_resume(
        resume, template, page_size, one_page=one_page, tailoring_notes=tailoring_notes,
    ).resume


@dataclass(frozen=True)
class PreparedResume:
    resume: ResumeDoc
    pdf: bytes | None = None
    placement: EvidencePlacement | None = None


def prepare_tailored_resume(resume: ResumeDoc, template: str, page_size: str = "Letter",
                            *, one_page: bool = False, tailoring_notes: str = "") -> PreparedResume:
    """Keep the measured PDF with the fitted document so exports use those bytes."""
    evidence = cited_bullets(resume, tailoring_notes)
    if not one_page and not evidence:
        return PreparedResume(resume)
    if not one_page:
        pdf = _render_pdf_bytes(render_resume_html(resume, template), page_size)
        return PreparedResume(resume, pdf, _measure_evidence(pdf, evidence))

    from playwright.sync_api import sync_playwright
    from pypdf import PdfReader

    fitted = resume.model_copy(deep=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            def print_resume():
                page.set_content(render_resume_html(fitted, template), wait_until="load")
                return _print_pdf(page, page_size)

            pdf = print_resume()
            if len(PdfReader(BytesIO(pdf)).pages) != 1:
                for _ in _page_fit_candidates(fitted, set(evidence)):
                    pdf = print_resume()
                    if len(PdfReader(BytesIO(pdf)).pages) == 1:
                        break
                else:
                    raise ValueError("The resume cannot fit one page at the template's body size. Shorten the longest entries before saving.")
        finally:
            browser.close()
    placement = _measure_evidence(pdf, evidence) if evidence else None
    return PreparedResume(fitted, pdf, placement)


def resume_page_count(export_dir: str | Path | None) -> int | None:
    """Measure the exported resume for agents checking a candidate's page limit."""
    if not export_dir:
        return None
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        return len(PdfReader(Path(export_dir) / "resume.pdf").pages)
    except (OSError, PdfReadError):
        return None


EXPORT_FILES = ("resume.pdf", "cover_letter.txt")


def exported_files(directory):
    """Ignore obsolete formats that may remain from earlier generations."""
    return [name for name in EXPORT_FILES if (Path(directory) / name).is_file()]


def plain_cover(text: str) -> str:
    """Keep plain input verbatim and flatten Markdown from earlier writers."""
    from xml.etree import ElementTree

    if not re.search(r"(?m)^ {0,3}(?:#{1,6} |[-*+] |> |\d+\. )|[*_`]|\]\(", text):
        return text
    body = markdown_lib.markdown(html.escape(text, quote=False), output_format="xhtml")
    try:
        root = ElementTree.fromstring(f"<body>{body}</body>")
    except ElementTree.ParseError:
        return text
    for link in root.iter("a"):
        url = link.get("href", "")
        if url and url != "".join(link.itertext()):
            link.tail = f" ({url})" + (link.tail or "")
    for br in root.iter("br"):
        br.tail = "\n"
    return "\n\n".join("".join(block.itertext()).strip() for block in root)


def export_application(
    application_id: int,
    resume: ResumeDoc,
    cover_md: str,
    contact: Contact,
    template: str,
    data_dir: Path,
    page_size: str = "Letter",
    *,
    resume_pdf: bytes | None = None,
) -> Path:
    """Export the resume PDF and, when present, a UTF-8 plain-text letter."""
    export_dir = Path(data_dir) / "exports" / str(application_id)
    export_dir.mkdir(parents=True, exist_ok=True)
    path = export_dir / "resume.pdf"
    if resume_pdf is None:
        render_pdf(render_resume_html(resume, template), path, page_size=page_size)
    else:
        path.write_bytes(resume_pdf)
    export_cover(export_dir, cover_md)
    return export_dir


def export_cover(export_dir: Path, cover_md: str) -> None:
    path = export_dir / "cover_letter.txt"
    if cover_md.strip():
        path.write_text(plain_cover(cover_md), encoding="utf-8")
    else:
        path.unlink(missing_ok=True)
