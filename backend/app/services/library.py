"""Profile-scoped approval, offline comparison and snapshot reuse."""
import json
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, Field
from sqlalchemy import update
from sqlmodel import Session, select

from ..models import (Application, ApplicationVersion, Job, LibraryResume, Profile, _utcnow,
                      get_contact, get_master_profile, get_parsed, get_resume, set_parsed)
from ..schemas import ResumeDoc
from . import fetcher, guide_review, local_match, render
from .person_settings import settings_for
from .style import check_style
from .tailor import verify_truthfulness, order_work_history


def owner(session, profile_id):
    profile = session.get(Profile, profile_id)
    if not profile:
        raise ValueError("Profile not found.")
    return profile


def fingerprint(profile):
    return sha256(json.dumps([profile.master_profile_json, profile.contact_json, profile.name,
                              profile.one_page_resume, profile.voice_notes, profile.settings_json,
                              guide_review.VERSION]).encode()).hexdigest()


def entries(session, profile):
    return session.exec(select(LibraryResume).where(
        LibraryResume.profile_id == profile.id, LibraryResume.retired == False
    ).order_by(LibraryResume.id.desc())).all()


def describe(entry, profile):
    return dict(id=entry.id, pending_review=entry.pending_review, name=entry.name, version=entry.version, source_id=entry.source_id,
                stale=entry.fingerprint != fingerprint(profile), guide=json.loads(entry.guide_json),
                resume=json.loads(entry.resume_json))


def catalog(session, profile_id):
    profile = owner(session, profile_id)
    master = get_master_profile(profile)
    bank = local_match.evidence(master)
    approved = entries(session, profile)
    groups = defaultdict(dict)
    candidates = []
    sources = []
    for app, job in session.exec(select(Application, Job).join(Job, Application.job_id == Job.id)
                                .where(Application.profile_id == profile_id)
                                .order_by(Application.id.desc())):
        post, weak = local_match.extract(job.raw_text or "", get_parsed(job))
        if not weak:
            key = tuple(" ".join(s.casefold().split()) for s in post.must_haves + post.responsibilities)
            groups[local_match.family(post)].setdefault(key, post)
        if app.resume_json and app.status == "ready" and not app.library_id:
            doc = get_resume(app)
            guide_review.prepare_generation(doc)
            report = guide_review.inspect_resume(doc)
            report["errors"] += verify_truthfulness(doc, master) + check_style(doc, "")
            sources.append(dict(id=app.id, label=f"{post.title} · {post.company} (#{app.id})",
                                guide=report, resume=doc.model_dump()))
            candidates.append((app.id, doc, report, local_match.family(post)))
    suggestions = []
    chosen_ids = set()
    for name, group in sorted(groups.items(), key=lambda pair: -len(pair[1])):
        posts = list(group.values())[:15]
        if not candidates or any(e.name.casefold() == name.casefold() for e in approved):
            continue
        # Weight repeated needs across different jobs, not repeated wording within one job.
        priorities = Counter()
        for post in posts:
            priorities.update(local_match.terms(" ".join(post.must_haves)))
            priorities.update(local_match.terms(" ".join(post.responsibilities)))
        priorities = {word: n * (3 if word in local_match.TECH else 1)
                      for word,n in priorities.items() if word in bank}
        def rank(candidate):
            source_id, doc, report, origin = candidate
            shown = local_match.evidence(doc)
            score = sum(n for word,n in priorities.items() if word in shown)
            specific = local_match.terms(local_match.FAMILIES.get(name, name))
            score += sum(priorities.get(w, 0) for w in specific if w in shown)
            return (not report["errors"], origin == name, source_id not in chosen_ids,
                    score - .5 * len(report["warnings"]))
        chosen = max(candidates, key=rank)
        chosen_ids.add(chosen[0])
        suggestions.append(dict(name=name, source_id=chosen[0], sample=len(posts),
                                recurring=local_match.recurring(posts)))
    return dict(entries=[describe(e, profile) for e in approved], suggestions=suggestions, sources=sources)


class Approval(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    source_id: int
    previous_id: int | None = None
    resume: ResumeDoc | None = None


def retire(session, profile_id, entry_id):
    result = session.execute(update(LibraryResume).where(
        LibraryResume.id == entry_id, LibraryResume.profile_id == profile_id,
        LibraryResume.retired == False).values(retired=True))
    if not result.rowcount:
        raise ValueError("Entry no longer available. Refresh the library.")


def preview(profile, doc, data_dir):
    """Propose a fit without changing the source or approving a shorter document."""
    doc.contact = get_contact(profile)
    order_work_history(doc)
    master = get_master_profile(profile)
    size = settings_for(Path(data_dir), profile).get("page_size", "Letter")
    candidate = doc.model_copy(deep=True)
    guide_review.prepare_generation(candidate)
    prepared = render.prepare_tailored_resume(candidate, "slate", size, one_page=profile.one_page_resume)
    fitted = prepared.resume
    html = render.render_resume_html(fitted, "slate")
    pdf = prepared.pdf or render._render_pdf_bytes(html, size)
    report = json.loads(guide_review.measure(fitted, master, None, pdf))
    report["errors"] += verify_truthfulness(fitted, master) + check_style(fitted, "")
    removed = []
    if fitted != doc:
        shown = set(render.render_ats_text(fitted).splitlines())
        removed = [s for s in render.render_ats_text(doc).splitlines()
                   if s.strip(" =") and s not in shown]
    return dict(guide=report, html=html, fitted=fitted.model_dump() if fitted != doc else None,
                removed=removed)


def approve(session, profile_id, data, data_dir, *, pending_review=False, commit=True):
    profile = owner(session, profile_id)
    previous = next((e for e in entries(session, profile) if e.id == data.previous_id), None)
    if data.previous_id is not None and not previous:
        raise ValueError("Previous version unavailable.")
    if previous and previous.source_id == data.source_id:
        doc = ResumeDoc.model_validate_json(previous.resume_json)
    else:
        source = session.get(Application, data.source_id)
        if not source or source.profile_id != profile_id or source.status != "ready" or not source.resume_json:
            raise ValueError("Choose a completed application for this person.")
        doc = get_resume(source)
        guide_review.prepare_generation(doc)
    doc = data.resume or doc
    if any(not item.bullets for _, item in guide_review.bullets(doc)):
        raise ValueError("Add a supported bullet or remove empty work and project entries before approval.")
    if not data.name.strip() or not any(s.type in ("experience", "projects") and s.items for s in doc.sections):
        raise ValueError("Supply a library name and work or project evidence.")
    result = preview(profile, doc, data_dir)
    if result["fitted"]:
        raise ValueError("Choose Preview and check edits to review the one-page version, or shorten the resume.")
    if result["guide"]["errors"]:
        raise ValueError(" ".join(result["guide"]["errors"]))
    report = json.dumps(result["guide"])
    if previous:
        retire(session, profile_id, previous.id)
    entry = LibraryResume(pending_review=pending_review, profile_id=profile.id, name=data.name.strip(), source_id=data.source_id,
                          previous_id=data.previous_id, version=previous.version + 1 if previous else 1,
                          resume_json=doc.model_dump_json(), guide_json=report, fingerprint=fingerprint(profile))
    session.add(entry)
    session.flush()
    if commit:
        session.commit()
    return describe(entry, profile)


def pending(session, app_id):
    app = session.get(Application, app_id)
    if not app or app.resume_json or app.status not in ("not_started", "needs_paste"):
        raise ValueError("Select a saved job without a resume.")
    return app, session.get(Job, app.job_id), owner(session, app.profile_id)


def rank(profile, candidates, post, weak):
    bank = local_match.evidence(get_master_profile(profile))
    matches = []
    for entry in candidates:
        doc = ResumeDoc.model_validate_json(entry.resume_json)
        matches.append(dict(id=entry.id, name=entry.name, version=entry.version,
                            pending_review=entry.pending_review,
                            **local_match.compare(post, weak, bank, doc, entry.name)))
    family = local_match.family(post)
    # Within a close range, prefer a resume dedicated to the work being done.
    matches.sort(key=lambda m: (m["score"] or 0, not m["pending_review"]), reverse=True)
    if matches:
        best_score = matches[0]["score"] or 0
        for i, match in enumerate(matches):
            if match["name"] == family and best_score - (match["score"] or 0) <= 8:
                matches.insert(0, matches.pop(i))
                break
    return matches


def active_library(session, profile):
    revision = fingerprint(profile)
    active = [e for e in entries(session, profile) if e.fingerprint == revision]
    return active, revision + ":" + ",".join(str(e.id) for e in active)


def recommendations(session, app_id, text="", *, retry=False):
    from .email_contacts import inspect_posting
    app, job, profile = pending(session, app_id)
    original = app.updated_at
    raw = text.strip()
    if len(raw) > 200000:
        raise ValueError("Posting exceeds 200,000 characters.")
    reason = ""
    if not raw and (retry or not job.raw_text):
        fetched = fetcher.resolve_posting(job.url)
        raw = fetched.text if fetched.status == "fetched" else ""
        reason = fetched.reason if not raw else ""
    elif not raw:
        raw = job.raw_text
    reason = reason or fetcher.posting_problem(raw)
    candidates, revision = active_library(session, profile)
    if reason:
        result = dict(needs_paste=reason, matches=[])
    else:
        post, weak = local_match.extract(raw, None if text.strip() or retry else get_parsed(job))
        result = dict(title=post.title, weak=weak, matches=rank(profile, candidates, post, weak))
        if not retry and not text.strip() and raw == job.raw_text:
            cached = json.loads(app.recommendation_json or "{}")
            if cached.get("revision") == revision and not cached.get("needs_paste"):
                return result
    claim = session.execute(update(Application).where(
        Application.id == app_id, Application.status == app.status,
        Application.updated_at == original, Application.resume_json.is_(None)
    ).values(status="not_started", error_message=None, updated_at=_utcnow()))
    if not claim.rowcount:
        raise ValueError("Application changed during the lookup. Refresh before continuing.")
    if not reason:
        if raw != job.raw_text:
            job.parsed_json = None
            job.raw_text, job.fetch_status = raw, "pasted" if text.strip() else "fetched"
        inspect_posting(app, job, post)
        session.add(job)
    summary = {k: v for k, v in result.items() if k != "matches"}
    if reason and "429" in reason:
        summary["reason_code"] = "rate_limit"
    if result["matches"]:
        best = result["matches"][0]
        summary.update({k: best[k] for k in ("id", "name", "pending_review", "verdict", "reason")})
    summary["revision"] = revision
    if not reason:
        summary["company"] = post.company
    app.recommendation_json = json.dumps(summary)
    session.add(app)
    session.commit()
    return result


MATCHING = '{"matching":true}'


def match_saved(app_id, engine):
    with Session(engine) as session:
        try:
            recommendations(session, app_id)
        except Exception:
            session.rollback()
            session.execute(update(Application).where(
                Application.id == app_id, Application.recommendation_json == MATCHING,
                Application.status == "not_started").values(recommendation_json=json.dumps(
                    {"needs_paste": "Could not read this posting. Retry or paste the description."})))
            session.commit()


def reuse(session, app_id, entry_id, data_dir):
    app, job, profile = pending(session, app_id)
    entry = session.get(LibraryResume, entry_id)
    if json.loads(app.recommendation_json or "{}").get("needs_paste"):
        raise ValueError("Correct the posting before reusing a resume.")
    if not job.raw_text or not entry or entry.profile_id != profile.id or entry.pending_review or entry.retired or entry.fingerprint != fingerprint(profile):
        raise ValueError("Check the posting and select a current approved resume for this person.")
    if problem := fetcher.posting_problem(job.raw_text):
        raise ValueError(problem)
    doc = ResumeDoc.model_validate_json(entry.resume_json)
    master = get_master_profile(profile)
    guide_review.enforce(doc)
    errors = verify_truthfulness(doc, master) + check_style(doc, "")
    if errors:
        raise ValueError(" ".join(errors))
    post, weak = local_match.extract(job.raw_text, get_parsed(job))
    match = local_match.compare(post, weak, local_match.evidence(master), doc, entry.name)
    size = settings_for(Path(data_dir), profile).get("page_size", "Letter")
    claim = session.execute(update(Application).where(
        Application.id == app_id, Application.status == app.status, Application.resume_json.is_(None)
    ).values(status="rendering"))
    if not claim.rowcount:
        raise ValueError("Application changed. Refresh and try again.")
    prepared = render.prepare_tailored_resume(doc, app.template, size, one_page=profile.one_page_resume)
    if prepared.resume != doc:
        raise ValueError("Page preferences changed. Review the library version before reuse.")
    path = render.export_application(app.id, doc, "", get_contact(profile), app.template, data_dir,
                                     page_size=size, resume_pdf=prepared.pdf)
    app.export_dir = str(path)
    app.resume_json, app.library_id = entry.resume_json, entry.id
    app.cover_letter_md = app.outreach_json = app.error_message = None
    app.tailoring_notes = f"Reused {entry.name} v{entry.version}. " + match["advice"]
    app.match_json = json.dumps(match["rows"])
    app.status, app.updated_at = "ready", _utcnow()
    if app.stage == "saved":
        app.stage = "drafted"
    set_parsed(job, post)
    snapshot = ApplicationVersion(application_id=app.id, version=app.version, library_id=entry.id,
                                  resume_json=app.resume_json, cover_letter_md="", match_json=app.match_json,
                                  tailoring_notes=app.tailoring_notes)
    guide_review.record(session, app, snapshot, doc, master, post, path)
    session.add(job)
    session.add(app)
    session.commit()
    return dict(application_id=app.id, status=app.status, library_id=entry.id, export_dir=str(path),
                guide=json.loads(app.guide_json))
