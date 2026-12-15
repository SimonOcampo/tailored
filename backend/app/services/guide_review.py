"""Guide 2.0 checks shared by model writers, historical review and reuse."""
import json
import re
from io import BytesIO
from pathlib import Path
from hashlib import sha256

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from sqlmodel import select
from ..models import Application, Job
from ..schemas import ParsedPosting
from . import local_match
from .tailor import order_work_history, _evidence_strings
from .resume_guidance import RESUME_GUIDE, contains_keyword

VERSION = "2.0-" + sha256(RESUME_GUIDE.encode()).hexdigest()[:8]


def comparable_posts(session, profile_id, parsed):
    """Count each distinct set of requirements once, newest first."""
    if not parsed:
        return []
    family = local_match.family(parsed)
    examples, seen = [], set()
    def include(post):
        key = tuple(sorted(" ".join(s.casefold().split()) for s in post.must_haves if s.strip()))
        if key and key not in seen and local_match.family(post) == family:
            seen.add(key)
            examples.append(" ".join(post.must_haves))
    include(parsed)
    jobs = session.exec(select(Job.parsed_json).join(Application, Application.job_id == Job.id)
                        .where(Application.profile_id == profile_id, Job.parsed_json.is_not(None))
                        .order_by(Application.id.desc()))
    for raw in jobs:
        if len(examples) >= 15:
            break
        try:
            include(ParsedPosting.model_validate_json(raw))
        except ValueError:
            continue  # A malformed historical posting must not break a generation.
    return examples


def skill_matches(text, word):
    if contains_keyword(text, word):
        return True
    aliases = {"react": ("ReactJS", "React.js"), "node.js": ("NodeJS",),
               "postgresql": ("Postgres",), "rest apis": ("REST API", "RESTful APIs")}
    return any(contains_keyword(text, alt) for alt in aliases.get(word.casefold(), ()))


def prepare_generation(doc):
    doc.sections = [s for s in doc.sections if s.type != "skills"]
    order_work_history(doc)


def bullets(doc):
    for section in doc.sections:
        if section.type in ("experience", "projects"):
            for item in section.items:
                yield section.type, item


def inspect_resume(doc):
    errors, warnings = [], []
    ordered = doc.model_copy(deep=True)
    order_work_history(ordered)
    if ordered != doc:
        errors.append("Put work history in reverse chronological order.")
    if doc.summary or doc.headline:
        warnings.append("Check that the opening is justified by a candidate preference, transition, relocation or sponsorship.")
    if any(s.type == "skills" for s in doc.sections):
        errors.append("Remove the standalone skills section and demonstrate tools in work or project bullets.")
    seen = set()
    for kind, item in bullets(doc):
        work = kind == "experience"
        name = item.role if work else item.name
        limit = 8 if work else 3
        if len(item.bullets) > limit:
            errors.append(f"{name} allows at most {limit} bullets.")
        if not item.bullets:
            errors.append(f"{name} needs a supported bullet or should be omitted.")
        if work:
            if len(item.bullets) < 3:
                warnings.append(f"{name} has fewer than three bullets. Add only distinct supported evidence.")
            if any(date and not re.fullmatch(r"\d{4}-\d\d", date) for date in (item.start, item.end)):
                warnings.append(f"{name} needs month and year where known.")
        for n, line in enumerate(item.bullets, 1):
            label = f"{name}, bullet {n}"
            if not line.strip():
                errors.append(f"{label} is empty.")
            cleaned = re.sub(r"\b(?:e\.g|i\.e|etc|Dr|Mr|Ms|Inc|vs|[A-Z](?:\.[A-Z])+)\.", "", line)
            if re.search(r"[.!?]\s+(?=[A-Z0-9])", cleaned):
                errors.append(f"{label} should be a single sentence.")
            if line.strip().casefold() in seen:
                errors.append(f"{label} repeats another bullet.")
            seen.add(line.strip().casefold())
            if not re.match(r"(?i)^(?:\w+ed|built|led|wrote|drove|ran|cut|taught|grew|made|won|oversaw|set|held|took|saw|sent|spent|brought|gave|kept|met|grew|sold|spoke|drew|chose|began|read)\b", line):
                warnings.append(f"{label} — check past tense.")
    if seen:
        warnings.append("Review each opening work bullet for a plain-language summary and subsequent bullets for method and outcome or purpose.")
    return dict(version=VERSION, errors=errors, warnings=warnings)


def enforce(doc):
    report = inspect_resume(doc)
    if report["errors"]:
        raise ValueError(" ".join(report["errors"]))


def measure(doc, master, parsed, pdf, examples=()):
    report = inspect_resume(doc)
    warnings = report["warnings"]
    known = local_match.evidence(master)
    for kind, item in bullets(doc):
        name = item.role if kind == "experience" else item.name
        for n, line in enumerate(item.bullets, 1):
            tools = local_match.terms(line) & local_match.TECH - {"go", "rust", "spring", "swift", "excel", "bachelor", "masters", "phd"}
            missing = sorted(tools - known.keys())
            if missing:
                warnings.append(f"{name}, bullet {n} — verify against the profile: " + ", ".join(missing))
    if not pdf:
        warnings.append("PDF layout not measured.")
        return json.dumps(report)
    try:
        pages = PdfReader(BytesIO(pdf)).pages
        lines, early = [], []
        for index, page in enumerate(pages):
            midpoint = (float(page.mediabox.top) + float(page.mediabox.bottom)) / 2
            def visit(text, cm, tm, font, size):
                text = " ".join(text.split())
                if not text:
                    return
                y = cm[1] * tm[4] + cm[3] * tm[5] + cm[5]
                if index == 0 and y >= midpoint:
                    early.append("".join(text.split()))
                if lines and lines[-1][:2] == (index, round(y)):
                    lines[-1][2].append(text)
                else:
                    lines.append((index, round(y), [text]))
            page.extract_text(visitor_text=visit)
        if not lines:
            raise ValueError("No PDF text")
    except (PyPdfError, IndexError, KeyError, ValueError, TypeError, OSError):
        warnings.append("PDF layout could not be measured.")
        return json.dumps(report)
    flat = ""
    starts = []
    for _, _, parts in lines:
        starts.append(len(flat))
        flat += "".join("".join(parts).split())
    cutoff = sum(map(len, early))
    opening, shown = [], []
    unknown = 0
    for kind, item in bullets(doc):
        for n, bullet in enumerate(item.bullets, 1):
            key = "".join(bullet.split())
            pos = flat.find(key)
            if not key or pos < 0 or flat.find(key, pos + 1) >= 0:
                unknown += 1
                continue
            shown.append(bullet)
            # Reconstruct only the portion above the midpoint, preserving word boundaries.
            if pos < cutoff:
                chars = list(re.finditer(r"\S", bullet))
                end = chars[min(len(key), cutoff - pos) - 1].end()
                if end < len(bullet) and not bullet[end].isspace():
                    end = max((m.start() for m in re.finditer(r"\s", bullet[:end])), default=0)
                opening.append(bullet[:end])
            if sum(pos < i < pos + len(key) for i in starts) >= 3:
                warnings.append(f"{item.role if kind == 'experience' else item.name}, bullet {n} exceeds three printed lines.")
    if unknown:
        warnings.append(f"Could not measure {unknown} bullet(s).")
    bank = "\n".join(_evidence_strings(master.model_dump(exclude={"summary_notes"})))
    words = list(dict.fromkeys(w.strip() for w in parsed.keywords if w.strip())) if parsed else []
    supported = [w for w in words if contains_keyword(bank, w)]
    gaps = [w for w in words if w not in supported]
    if gaps:
        warnings.append("No exact profile evidence for posting terms: " + ", ".join(gaps))
    if supported:
        found = [w for w in supported if any(skill_matches(b, w) for b in opening)]
        required = " ".join(parsed.must_haves)
        counts = {w: sum(skill_matches(t, w) for t in examples) for w in supported}
        priority = [w for w in supported if skill_matches(required, w) or counts[w] >= 2]
        measured = priority or supported
        present = [w for w in measured if w in found]
        report["placement"] = dict(
            demonstrated=[w for w in supported if any(skill_matches(b, w) for b in shown)],
            early=found, supported=supported, priorities=measured,
            present=present, samples=len(examples), counts=counts)
        if len(present) < .75 * len(measured):
            warnings.append("Below the 75% opening target. Review " + ", ".join(w for w in measured if w not in present))
    elif parsed:
        warnings.append("No supported posting keywords available for placement measurement.")
    return json.dumps(report)


def record(session, app, snapshot, doc, master, parsed, export_dir):
    path = Path(export_dir) / "resume.pdf"
    app.guide_json = measure(doc, master, parsed, path.read_bytes() if path.is_file() else None,
                             comparable_posts(session, app.profile_id, parsed))
    if snapshot:
        snapshot.guide_json = app.guide_json
        session.add(snapshot)
