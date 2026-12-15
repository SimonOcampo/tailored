"""Application routes: batch create, list/detail, paste, regenerate, content edit,
HTML preview, and export downloads."""
from __future__ import annotations

import json
import shutil
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit
from threading import Lock

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, ConfigDict, ValidationError, Field
from sqlalchemy import func, update
from sqlmodel import Session, select

from ..db import get_session
from ..models import (
    Application,
    ApplicationEvent,
    EVENT_KINDS,
    Job,
    Profile,
    ResearchBrief,
    STAGES,
    _utcnow,
    get_contact,
    get_findings,
    get_parsed,
    get_resume,
    set_resume,
)
from ..schemas import ResumeDoc, OutreachPlan
from ..services import pipeline, render, guide_review, library, email_contacts
from ..models import get_master_profile
from ..services.person_settings import settings_for
from ..services.removal import delete_application_rows
from ..services.render import TEMPLATES
from ..services.style import clean_mechanical, style_report

router = APIRouter()

PROCESSING_STATUSES = ("fetching", "researching", "tailoring", "rendering")

DEPTHS = ("quick", "standard", "deep")
EXPORT_KINDS = render.EXPORT_FILES

# --- Serializers -----------------------------------------------------------


def application_summary(
    app_row: Application, job: Job, last_activity_at: datetime | None = None
) -> dict[str, Any]:
    parsed = get_parsed(job)
    summary = json.loads(app_row.recommendation_json or "null") if not app_row.resume_json else None
    return {
        "recommendation": summary,
        "id": app_row.id,
        "profile_id": app_row.profile_id,
        "status": app_row.status,
        "stage": app_row.stage,
        "applied_at": app_row.applied_at.replace(tzinfo=timezone.utc).isoformat()
            if app_row.applied_at else None,
        "archived_at": app_row.archived_at.replace(tzinfo=timezone.utc).isoformat()
            if app_row.archived_at else None,
        "version": app_row.version,
        "template": app_row.template,
        "depth": job.depth,
        "url": job.url,
        "company": parsed.company if parsed is not None else (summary or {}).get("company"),
        "title": parsed.title if parsed is not None else (summary or {}).get("title"),
        "cost_usd": app_row.cost_usd,
        "library_id": app_row.library_id,
        "has_resume": bool(app_row.resume_json),
        "created_at": app_row.created_at.replace(tzinfo=timezone.utc).isoformat(),
        "last_activity_at": (last_activity_at or app_row.created_at)
            .replace(tzinfo=timezone.utc).isoformat(),
        "error_message": app_row.error_message,
    }


def application_detail(
    session: Session, app_row: Application, job: Job
) -> dict[str, Any]:
    events = _events_for(session, app_row.id)
    detail = application_summary(
        app_row, job, events[0].occurred_at if events else None
    )
    resume = get_resume(app_row)
    parsed = get_parsed(job)
    brief = session.exec(
        select(ResearchBrief)
        .where(ResearchBrief.job_id == job.id)
        .order_by(ResearchBrief.id.desc())
    ).first()
    detail.update(
        {
            "resume": resume.model_dump() if resume is not None else None,
            "guide": json.loads(app_row.guide_json) if app_row.guide_json else None,
            "cover_letter_md": app_row.cover_letter_md,
            "tailoring_notes": app_row.tailoring_notes,
            "outreach": OutreachPlan.model_validate_json(app_row.outreach_json).model_dump() if app_row.outreach_json else None,
            "research": get_findings(brief).model_dump() if brief is not None else None,
            "parsed": parsed.model_dump() if parsed is not None else None,
            "match_report": json.loads(app_row.match_json) if app_row.match_json else None,
            "posting_text": job.raw_text if app_row.match_json else None,
            "raw_text_present": bool(job.raw_text),
            "events": [event_payload(e) for e in events],
        }
    )
    return detail


def _get_app_and_job(session: Session, application_id: int) -> tuple[Application, Job]:
    app_row = session.get(Application, application_id)
    if app_row is None:
        raise HTTPException(status_code=404, detail="application not found")
    job = session.get(Job, app_row.job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found for application")
    return app_row, job


def _remove_export_dir(data_dir: Path, application_id: int) -> None:
    """Delete data/exports/<application_id>/ recursively.

    The path is rebuilt from data_dir and the integer id -- never from the
    stored Application.export_dir string, which is user-visible state that
    could be stale or wrong. The containment check is defence in depth: it is
    unreachable through the route because application_id is typed int, but it
    protects any future caller. Both sides of the comparison are resolved, so
    a symlinked or junctioned data/exports still compares correctly. The
    check rejects "" and ".", which collapse back to the exports directory
    itself. It does NOT reject traversal like "5/../6" -- resolve() silently
    normalizes that to "exports/6", which is inside exports and gets deleted
    like any ordinary id. Containment still holds (nothing outside
    data_dir/exports is ever reachable), but this function is not a defence
    against an id string smuggling a different id's number.

    A missing directory is not an error: there is nothing to remove, so this
    returns normally. This function must run, and must fully succeed or
    raise, BEFORE any row is deleted or anything committed -- both the
    containment refusal and a removal failure (e.g. a file held open by
    another process on Windows) raise, so the caller aborts the whole delete
    with the database untouched rather than committing row deletions the
    files never actually backed out of.
    """
    data_dir = Path(data_dir).resolve()
    exports_dir = (data_dir / "exports").resolve()
    target = (exports_dir / str(application_id)).resolve()
    if not target.is_dir():
        return
    if target.parent != exports_dir:
        raise HTTPException(
            status_code=500, detail="refusing to delete outside the data directory"
        )
    try:
        shutil.rmtree(target)
    except OSError as exc:
        raise HTTPException(
            status_code=409,
            detail="could not delete exported files: a file appears to be "
                   "open elsewhere (e.g. a PDF viewer); close it and try "
                   "again",
        ) from exc


def _naive_utc(dt: datetime) -> datetime:
    """Project convention: datetimes are stored naive, in UTC."""
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def event_payload(ev: ApplicationEvent) -> dict[str, Any]:
    return {
        "id": ev.id,
        "application_id": ev.application_id,
        "kind": ev.kind,
        "body": ev.body,
        "occurred_at": ev.occurred_at.replace(tzinfo=timezone.utc).isoformat(),
        "created_at": ev.created_at.replace(tzinfo=timezone.utc).isoformat(),
    }


def _events_for(session: Session, application_id: int) -> list[ApplicationEvent]:
    return list(session.exec(
        select(ApplicationEvent)
        .where(ApplicationEvent.application_id == application_id)
        .order_by(ApplicationEvent.occurred_at.desc(), ApplicationEvent.id.desc())
    ).all())


# --- Request bodies --------------------------------------------------------


class BatchJobIn(BaseModel):
    url: str = ""
    posting_text: Optional[str] = None
    depth: Optional[str] = None
    template: Optional[str] = None


class BatchRequest(BaseModel):
    profile_id: int
    jobs: list[BatchJobIn]
    default_depth: Optional[str] = None
    default_template: Optional[str] = None
    generate: bool = False


class PasteRequest(BaseModel):
    text: str


class RegenerateRequest(BaseModel):
    feedback: str = ""


class ContentUpdate(BaseModel):
    resume: Optional[dict] = None
    cover_letter_md: Optional[str] = None
    # Apply the style gate's mechanical fixes to whatever is being saved. The
    # inline editor's "Clean these" button sends this on its own, with no
    # content, to fix what the previous save reported.
    clean: bool = False


class ApplicationPatch(BaseModel):
    # Unknown keys are rejected rather than dropped: a 200 on a field the API
    # does not support is indistinguishable from a successful write.
    model_config = ConfigDict(extra="forbid")

    stage: Optional[str] = None
    applied_at: Optional[datetime] = None


class TemplateChange(BaseModel):
    template: str


class EventIn(BaseModel):
    kind: str
    body: str = ""
    occurred_at: Optional[datetime] = None


# --- Routes ----------------------------------------------------------------


def posting_key(url):
    try:
        parts = urlsplit(url)
        if not parts.hostname:
            return None
        query = sorted((k, v) for k, v in parse_qsl(parts.query)
                       if not k.lower().startswith("utm_") and k not in {"gh_src", "source", "ref", "trk"})
        return parts.hostname.lower(), parts.path.rstrip("/"), urlencode(query), parts.fragment if "/" in parts.fragment else ""
    except ValueError:
        return None


@router.post("/applications/batch")
def create_batch(
    body: BatchRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    session: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    profile = session.get(Profile, body.profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="profile not found")
    if not body.jobs:
        raise HTTPException(status_code=422, detail="jobs must not be empty")

    # The person's own defaults, over the app-wide ones (spec 5.2).
    user_settings = settings_for(request.app.state.settings.data_dir, profile)
    fallback_depth = body.default_depth or user_settings.get("default_depth", "standard")
    fallback_template = body.default_template or user_settings.get(
        "default_template", "slate"
    )

    # Validate everything before creating anything (all-or-nothing).
    resolved: list[tuple[str, str, str, str | None]] = []
    for j in body.jobs:
        depth = j.depth or fallback_depth
        template = j.template or fallback_template
        if depth not in DEPTHS:
            raise HTTPException(
                status_code=422,
                detail=f"invalid depth {depth!r}; must be one of {list(DEPTHS)}",
            )
        if template not in TEMPLATES:
            raise HTTPException(
                status_code=422,
                detail=f"invalid template {template!r}; must be one of {list(TEMPLATES)}",
            )
        posting_text = (j.posting_text or "").strip() or None
        url = j.url.strip()
        if not url and not posting_text:
            raise HTTPException(status_code=422, detail="Supply a job URL or pasted job description")
        if posting_text and len(posting_text) > 200_000:
            raise HTTPException(status_code=422, detail="Job description exceeds 200,000 characters")
        resolved.append((url or "Pasted job description", depth, template, posting_text))

    results = []
    existing = {}
    if not body.generate:
        # Serialize duplicate detection with inserts, including across browser tabs.
        session.execute(update(Profile).where(Profile.id == profile.id).values(name=Profile.name))
        for prior, previous_job in session.exec(select(Application, Job).join(Job, Application.job_id == Job.id)
                                               .where(Application.profile_id == profile.id).order_by(Application.id)):
            key = posting_key(previous_job.url)
            if key:
                existing[key] = (prior, previous_job)
    for url, depth, template, posting_text in resolved:
        key = posting_key(url)
        if key and key in existing:
            prior, previous_job = existing[key]
            results.append(dict(application_detail(session, prior, previous_job), duplicate=True))
            continue
        job = Job(url=url, depth=depth, raw_text=posting_text,
                  fetch_status="pasted" if posting_text else "pending")
        session.add(job)
        session.flush()
        app_row = Application(profile_id=profile.id, job_id=job.id, template=template,
                              status="queued" if body.generate else "not_started",
                              recommendation_json=None if body.generate else library.MATCHING)
        session.add(app_row)
        session.flush()
        if key and not body.generate:
            existing[key] = app_row, job
        results.append(application_detail(session, app_row, job))
    session.commit()
    if not body.generate:
        for created in results:
            if not created.get("duplicate"):
                pipeline.schedule_run(background_tasks, library.match_saved, created["id"], request.app.state.engine)
    if body.generate:
        # Scheduled last (see pipeline.schedule_run), through the module
        # attribute so tests can monkeypatch pipeline.
        for created in results:
            pipeline.schedule_run(
                background_tasks, pipeline.process_application, created["id"])
    return results


@router.get("/applications")
def list_applications(
    profile_id: Optional[int] = None,
    stage: Optional[str] = None,
    archived: bool = False,
    session: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    if stage is not None and stage not in STAGES:
        raise HTTPException(
            status_code=422,
            detail=f"invalid stage {stage!r}; must be one of {list(STAGES)}",
        )
    stmt = select(Application)
    if profile_id is not None:
        stmt = stmt.where(Application.profile_id == profile_id)
    if stage is not None:
        stmt = stmt.where(Application.stage == stage)
    if archived:
        stmt = stmt.where(Application.archived_at.is_not(None))
    else:
        stmt = stmt.where(Application.archived_at.is_(None))
    rows = session.exec(stmt.order_by(Application.id.desc())).all()
    latest = dict(session.exec(
        select(ApplicationEvent.application_id,
               func.max(ApplicationEvent.occurred_at))
        .group_by(ApplicationEvent.application_id)
    ).all())
    out: list[dict[str, Any]] = []
    revisions = {}
    for app_row in rows:
        job = session.get(Job, app_row.job_id)
        if job is not None:
            if app_row.status == "not_started" and job.raw_text and not app_row.resume_json:
                if app_row.profile_id not in revisions:
                    profile = session.get(Profile, app_row.profile_id)
                    revisions[app_row.profile_id] = library.active_library(session, profile)[1]
                cached = json.loads(app_row.recommendation_json or "{}")
                if not cached.get("matching") and cached.get("revision") != revisions[app_row.profile_id]:
                    library.recommendations(session, app_row.id)
            out.append(application_summary(app_row, job, latest.get(app_row.id)))
    return out


@router.get("/applications/{application_id}")
def get_application(
    application_id: int, session: Session = Depends(get_session)
) -> dict[str, Any]:
    app_row, job = _get_app_and_job(session, application_id)
    return application_detail(session, app_row, job)


@router.patch("/applications/{application_id}")
def patch_application(
    application_id: int,
    body: ApplicationPatch,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Update tracker fields. `stage` is the job-hunt funnel and is deliberately
    independent of `status`, which is the generation pipeline."""
    app_row, job = _get_app_and_job(session, application_id)
    changed = False

    if body.stage is not None:
        if body.stage not in STAGES:
            raise HTTPException(
                status_code=422,
                detail=f"invalid stage {body.stage!r}; must be one of {list(STAGES)}",
            )
        if body.stage == "saved" and app_row.status == "ready":
            raise HTTPException(
                status_code=422,
                detail="cannot move a generated application back to 'saved'; "
                       "its documents already exist",
            )
        app_row.stage = body.stage
        if body.stage == "applied" and app_row.applied_at is None:
            app_row.applied_at = _utcnow()
        changed = True

    # An application is often logged days after it was sent, so the auto-stamp
    # above records the wrong day. An explicit date overrides it, and applies
    # regardless of stage: a row already at `interview` still has a submission
    # date worth correcting. Explicit null clears a date that was never earned.
    if "applied_at" in body.model_fields_set:
        app_row.applied_at = _naive_utc(body.applied_at) if body.applied_at else None
        changed = True

    if changed:
        app_row.updated_at = _utcnow()
        session.add(app_row)
        session.commit()
        session.refresh(app_row)
    return application_detail(session, app_row, job)


@router.post("/applications/{application_id}/archive")
def archive_application(
    application_id: int, session: Session = Depends(get_session)
) -> dict[str, Any]:
    """Reversible removal: drops off the dashboard, keeps rows and exports."""
    app_row, job = _get_app_and_job(session, application_id)
    app_row.archived_at = _utcnow()
    app_row.updated_at = _utcnow()
    session.add(app_row)
    session.commit()
    session.refresh(app_row)
    return application_detail(session, app_row, job)


@router.post("/applications/{application_id}/restore")
def restore_application(
    application_id: int, session: Session = Depends(get_session)
) -> dict[str, Any]:
    app_row, job = _get_app_and_job(session, application_id)
    app_row.archived_at = None
    app_row.updated_at = _utcnow()
    session.add(app_row)
    session.commit()
    session.refresh(app_row)
    return application_detail(session, app_row, job)


@router.post("/applications/{application_id}/paste")
def paste_text(
    application_id: int,
    body: PasteRequest,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    app_row, job = _get_app_and_job(session, application_id)
    if app_row.status in PROCESSING_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"application is currently {app_row.status}; wait for it to finish",
        )
    if not body.text.strip():
        raise HTTPException(status_code=422, detail="text must not be empty")
    detail = application_detail(session, app_row, job)
    pipeline.schedule_run(
        background_tasks, pipeline.resume_after_paste, app_row.id, body.text)
    return detail


@router.post("/applications/{application_id}/regenerate")
def regenerate(
    application_id: int,
    body: RegenerateRequest,
    background_tasks: BackgroundTasks,
    resume_only: bool = False,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    app_row, job = _get_app_and_job(session, application_id)
    if app_row.status in PROCESSING_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"application is currently {app_row.status}; wait for it to finish",
        )
    if not body.feedback.strip():
        raise HTTPException(status_code=422, detail="feedback must not be empty")
    if resume_only:
        if pipeline.is_live(application_id) or app_row.status != "ready":
            raise HTTPException(409, "Please wait until the resume is ready.")
        app_row.resume_only = True
        app_row.status = "queued"
        session.add(app_row)
        session.commit()
    detail = application_detail(session, app_row, job)
    pipeline.schedule_run(
        background_tasks, pipeline.regenerate_application, app_row.id, body.feedback)
    return detail


@router.patch("/applications/{application_id}/template")
def set_template(
    application_id: int,
    body: TemplateChange,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Re-render an existing application in a different template.

    No Claude call, no cost, no version bump: the stored resume and cover letter
    are unchanged and only their presentation differs.

    Known limitation, by design: section ORDER was chosen at tailoring time from
    the original template's structural hint, so switching between a
    projects-forward and an experience-first template does not reorder sections.
    Reordering would require re-running the LLM, which is exactly what this
    endpoint exists to avoid. Use regenerate for that.
    """
    app_row, job = _get_app_and_job(session, application_id)
    if app_row.status in PROCESSING_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"application is currently {app_row.status}; wait for it to finish",
        )
    if body.template not in TEMPLATES:
        raise HTTPException(
            status_code=422,
            detail=f"unknown template {body.template!r}; expected one of {list(TEMPLATES)}",
        )
    resume_now = get_resume(app_row)
    if resume_now is None:
        raise HTTPException(
            status_code=422,
            detail="this application has no tailored resume yet; nothing to re-render",
        )

    profile = session.get(Profile, app_row.profile_id)
    settings = request.app.state.settings
    # The owner's page size, never another person's (spec 5.2).
    user_settings = settings_for(settings.data_dir, profile)
    # Render before committing anything: a row claiming a template its exports
    # were never rendered in would serve the old PDF under the new label.
    resume_now.contact.authorization_note = get_contact(profile).authorization_note
    try:
        resume_now = render.prepare_resume(resume_now, body.template,
            user_settings.get("page_size", "Letter"), one_page=profile.one_page_resume)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    export_dir = render.export_application(
        app_row.id,
        resume_now,
        app_row.cover_letter_md or "",
        get_contact(profile),
        body.template,
        settings.data_dir,
        page_size=user_settings.get("page_size", "Letter"),
    )
    app_row.template = body.template
    set_resume(app_row, resume_now)
    app_row.export_dir = str(export_dir)
    app_row.updated_at = _utcnow()
    session.add(app_row)
    session.commit()
    session.refresh(app_row)
    return application_detail(session, app_row, job)


@router.post("/applications/{application_id}/retry")
def retry(
    application_id: int,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Re-run the full pipeline for a failed (or stuck) application.

    Unlike /regenerate this works even before the posting has been parsed, so
    every error state has a working retry action (spec section 8).
    """
    app_row, job = _get_app_and_job(session, application_id)
    if app_row.status in PROCESSING_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"application is currently {app_row.status}; wait for it to finish",
        )
    app_row.status = "queued"
    app_row.error_message = None
    app_row.updated_at = _utcnow()
    session.add(app_row)
    session.commit()
    session.refresh(app_row)
    detail = application_detail(session, app_row, job)
    pipeline.schedule_run(background_tasks, pipeline.process_application, app_row.id)
    return detail


@router.post("/applications/{application_id}/generate")
def generate(
    application_id: int,
    background_tasks: BackgroundTasks,
    resume_only: bool = False,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Start the pipeline for a saved job. /retry covers every other state."""
    app_row, job = _get_app_and_job(session, application_id)
    if app_row.recommendation_json == library.MATCHING or pipeline.is_live(application_id):
        raise HTTPException(409, "Wait for matching to finish.")
    if resume_only and (not job.raw_text or json.loads(app_row.recommendation_json or "{}").get("needs_paste")):
        raise HTTPException(409, "Paste the posting before generating a resume.")
    if app_row.status != "not_started" and not (app_row.library_id and app_row.status == "ready"):
        raise HTTPException(
            status_code=409,
            detail=f"application is {app_row.status!r}, not 'not_started'; "
                   "use /retry to re-run it",
        )
    claim = session.execute(update(Application).where(
        Application.id == app_row.id, Application.status == app_row.status,
        Application.updated_at == app_row.updated_at
    ).values(status="queued", resume_only=resume_only, error_message=None, updated_at=_utcnow()))
    if not claim.rowcount:
        raise HTTPException(409, "Application changed. Refresh before starting generation.")
    session.commit()
    session.refresh(app_row)
    detail = application_detail(session, app_row, job)
    pipeline.schedule_run(background_tasks, pipeline.process_application, app_row.id)
    return detail


@router.put("/applications/{application_id}/content")
def update_content(
    application_id: int,
    body: ContentUpdate,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    app_row, job = _get_app_and_job(session, application_id)
    if app_row.status in PROCESSING_STATUSES or pipeline.is_live(application_id):
        raise HTTPException(409, "Wait for the current operation to finish.")
    if body.resume is not None:
        try:
            resume_doc = ResumeDoc.model_validate(body.resume)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422, detail=f"invalid resume document: {exc}"
            ) from exc
        set_resume(app_row, resume_doc)
    if body.cover_letter_md is not None:
        app_row.cover_letter_md = body.cover_letter_md
    if body.clean:
        # Runs over the content as it is about to be saved, so a save and a
        # clean can arrive in the same request. Each document is cleaned on its
        # own: an application can hold a cover letter before it has a resume,
        # and that cover letter still gets fixed.
        cleaned, cleaned_cover = clean_mechanical(
            get_resume(app_row), app_row.cover_letter_md or ""
        )
        if cleaned is not None:
            set_resume(app_row, cleaned)
        if app_row.cover_letter_md is not None:
            app_row.cover_letter_md = cleaned_cover
    app_row.updated_at = _utcnow()
    session.add(app_row)

    resume_now = get_resume(app_row)
    if resume_now is not None:
        # Re-export synchronously. No Claude call. Called through the render
        # module attribute so tests can monkeypatch export_application.
        profile = session.get(Profile, app_row.profile_id)
        settings = request.app.state.settings
        # The owner's page size, never another person's (spec 5.2).
        user_settings = settings_for(settings.data_dir, profile)
        resume_now.contact.authorization_note = get_contact(profile).authorization_note
        try:
            resume_now = render.prepare_resume(resume_now, app_row.template,
                user_settings.get("page_size", "Letter"), one_page=profile.one_page_resume)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        export_dir = render.export_application(
            app_row.id,
            resume_now,
            app_row.cover_letter_md or "",
            get_contact(profile),
            app_row.template,
            settings.data_dir,
            page_size=user_settings.get("page_size", "Letter"),
        )
        app_row.export_dir = str(export_dir)
        set_resume(app_row, resume_now)
        guide_review.record(session, app_row, None, resume_now, get_master_profile(profile), get_parsed(job), export_dir)
        if body.resume is not None or body.clean:
            app_row.match_json = None

    session.add(app_row)
    session.commit()
    session.refresh(app_row)

    detail = application_detail(session, app_row, job)
    # Reported, never enforced. A hand edit is the user's own writing, so the
    # style gate advises here instead of refusing the write the way it does on
    # the generated path.
    detail["style_violations"] = [
        asdict(violation)
        for violation in style_report(resume_now, app_row.cover_letter_md or "")
    ]
    return detail


@router.get("/applications/{application_id}/preview")
def preview(
    application_id: int,
    edit: bool = False,
    session: Session = Depends(get_session),
) -> HTMLResponse:
    """The rendered resume. `edit=1` returns the same document with the inline
    editing vocabulary added; it is never what gets exported."""
    app_row, _job = _get_app_and_job(session, application_id)
    resume = get_resume(app_row)
    if resume is None:
        raise HTTPException(status_code=404, detail="no resume generated yet")
    return HTMLResponse(
        render.render_resume_html(resume, app_row.template, edit_mode=edit)
    )


@router.get("/applications/{application_id}/exports/{kind}")
def download_export(
    application_id: int,
    kind: str,
    request: Request,
    session: Session = Depends(get_session),
) -> FileResponse:
    app_row, _job = _get_app_and_job(session, application_id)
    if kind not in EXPORT_KINDS or (kind.startswith("cover_letter") and not app_row.cover_letter_md):
        raise HTTPException(status_code=404, detail=f"unknown export kind {kind!r}")
    if app_row.export_dir:
        base = Path(app_row.export_dir)
    else:
        base = Path(request.app.state.settings.data_dir) / "exports" / str(app_row.id)
    path = base / kind
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"export {kind!r} not generated yet")
    return FileResponse(path, filename=kind)


@router.get("/applications/{application_id}/events")
def list_events(
    application_id: int, session: Session = Depends(get_session)
) -> list[dict[str, Any]]:
    _get_app_and_job(session, application_id)
    return [event_payload(e) for e in _events_for(session, application_id)]


@router.post("/applications/{application_id}/events")
def add_event(
    application_id: int, body: EventIn, session: Session = Depends(get_session)
) -> dict[str, Any]:
    _get_app_and_job(session, application_id)
    if body.kind not in EVENT_KINDS:
        raise HTTPException(
            status_code=422,
            detail=f"invalid kind {body.kind!r}; must be one of {list(EVENT_KINDS)}",
        )
    event = ApplicationEvent(
        application_id=application_id,
        kind=body.kind,
        body=body.body,
        occurred_at=_naive_utc(body.occurred_at) if body.occurred_at else _utcnow(),
    )
    session.add(event)
    session.commit()
    session.refresh(event)
    return event_payload(event)


@router.delete("/applications/{application_id}/events/{event_id}")
def delete_event(
    application_id: int, event_id: int, session: Session = Depends(get_session)
) -> dict[str, Any]:
    event = session.get(ApplicationEvent, event_id)
    if event is None or event.application_id != application_id:
        raise HTTPException(status_code=404, detail="event not found")
    session.delete(event)
    session.commit()
    return {"deleted": event_id}


@router.delete("/applications/{application_id}")
def delete_application(
    application_id: int,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Permanent, unrecoverable delete: the application, its job and research
    briefs, versions, timeline, and the exported files on disk. The
    reversible path is /archive."""
    app_row, _job = _get_app_and_job(session, application_id)
    if app_row.status in PROCESSING_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"application is currently {app_row.status}; wait for it to finish",
        )
    # A scheduled or running pipeline run holds the id whatever the row's
    # status says (regenerate and paste leave it unchanged). SQLite reissues a
    # deleted row's id, so that run's later writes would land on whichever
    # application is created next.
    if pipeline.is_live(application_id):
        raise HTTPException(
            status_code=409,
            detail="application is currently being processed; wait for it to finish",
        )

    # Files first: if this raises, nothing below runs and nothing is
    # committed. See _remove_export_dir's docstring for why the order
    # matters -- ids are recycled, so leaving the directory behind while the
    # rows vanish lets a future application inherit a deleted one's exports.
    _remove_export_dir(request.app.state.settings.data_dir, application_id)

    delete_application_rows(session, app_row)
    session.commit()

    return {"deleted": application_id}


def library_call(fn, *args):
    try:
        return fn(*args)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/profiles/{profile_id}/library")
def list_library(profile_id: int, session: Session = Depends(get_session)):
    return library_call(library.catalog, session, profile_id)


@router.post("/profiles/{profile_id}/library/preview")
def library_preview(profile_id: int, doc: ResumeDoc, request: Request, session: Session = Depends(get_session)):
    profile = library_call(library.owner, session, profile_id)
    return library_call(library.preview, profile, doc, request.app.state.settings.data_dir)


@router.post("/profiles/{profile_id}/library")
def approve_resume(profile_id: int, body: library.Approval, request: Request, session: Session = Depends(get_session)):
    return library_call(library.approve, session, profile_id, body, request.app.state.settings.data_dir)


@router.delete("/profiles/{profile_id}/library/{entry_id}")
def retire_resume(profile_id: int, entry_id: int, session: Session = Depends(get_session)):
    library_call(library.retire, session, profile_id, entry_id)
    session.commit()
    return {"retired": True}


@router.post("/applications/{application_id}/recommendations")
def recommendations(application_id: int, body: PasteRequest, session: Session = Depends(get_session)):
    with pipeline.live_run(application_id):
        if not body.text.strip():
            app, job = _get_app_and_job(session, application_id)
            cached = json.loads(app.recommendation_json or "{}")
            if cached.get("needs_paste") and not job.raw_text and cached.get("reason_code") == "rate_limit":
                return dict(needs_paste=cached["needs_paste"], matches=[])
        return library_call(library.recommendations, session, application_id, body.text)


@router.post("/applications/{application_id}/reuse/{entry_id}")
def reuse_resume(application_id: int, entry_id: int, request: Request, session: Session = Depends(get_session)):
    with pipeline.live_run(application_id):
        return library_call(library.reuse, session, application_id, entry_id, request.app.state.settings.data_dir)


@router.post("/applications/{application_id}/materials")
def materials(application_id: int, background_tasks: BackgroundTasks, request: Request, session: Session = Depends(get_session)):
    app, _ = _get_app_and_job(session, application_id)
    if not app.library_id or app.status != "ready" or app.cover_letter_md or pipeline.is_live(application_id):
        raise HTTPException(409, "Choose a ready reused resume without a cover letter.")
    library_call(pipeline.claim_materials, session, application_id)
    pipeline.schedule_run(background_tasks, pipeline.generate_materials, application_id,
                          request.app.state.engine, request.app.state.deepseek, True)
    return {"status": "researching"}


@router.post("/applications/{application_id}/guide")
def review_guide(application_id: int, request: Request, session: Session = Depends(get_session)):
    app, job = _get_app_and_job(session, application_id)
    if not app.resume_json or app.status != "ready":
        raise HTTPException(409, "Select a completed resume.")
    profile = session.get(Profile, app.profile_id)
    doc = get_resume(app)
    size = settings_for(request.app.state.settings.data_dir, profile).get("page_size", "Letter")
    pdf = render._render_pdf_bytes(render.render_resume_html(doc, app.template), size)
    parsed = get_parsed(job)
    app.guide_json = guide_review.measure(doc, get_master_profile(profile), parsed, pdf,
                                          guide_review.comparable_posts(session, profile.id, parsed))
    session.add(app)
    session.commit()
    return json.loads(app.guide_json)

@router.post("/applications/{application_id}/match-again")
def match_again(application_id: int, session: Session = Depends(get_session)):
    with pipeline.live_run(application_id):
        try:
            return library.recommendations(session, application_id, retry=True)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.post("/applications/{application_id}/cover")
def cover(application_id: int, request: Request, background_tasks: BackgroundTasks,
          session: Session = Depends(get_session)):
    app, job = _get_app_and_job(session, application_id)
    if not app.resume_json or not app.export_dir or not job.raw_text or pipeline.is_live(application_id):
        raise HTTPException(409, "A resume and posting are required.")
    claim = session.execute(update(Application).where(
        Application.id == application_id, Application.status == "ready",
        Application.version == app.version, Application.cover_letter_md.is_(None)
    ).values(status="researching"))
    if not claim.rowcount:
        raise HTTPException(409, "Select a ready resume without a cover letter.")
    session.commit()
    pipeline.schedule_run(background_tasks, pipeline.cover_only, application_id,
                          request.app.state.engine, request.app.state.deepseek)
    return {"status": "researching"}


class EmailAction(BaseModel):
    kind: Literal["public", "hunter", "manual", "save", "sent", "remove"]
    email: str = Field(default="", max_length=254)
    name: str = Field(default="", max_length=150)
    role: str = Field(default="", max_length=200)
    domain: str = Field(default="", max_length=253)
    subject: str = Field(default="", max_length=200)
    body: str = Field(default="", max_length=4000)


@router.get("/applications/{application_id}/emails")
def email_panel(application_id: int, session: Session = Depends(get_session)):
    app, job = _get_app_and_job(session, application_id)
    return email_contacts.present(session, app, email_contacts.panel(session, app, job))


_email_lock = Lock()
_searching = set()


@router.post("/applications/{application_id}/emails")
def email_action(application_id: int, body: EmailAction, session: Session = Depends(get_session)):
    with _email_lock:
        if application_id in _searching:
            raise HTTPException(409, "An outreach action is already running.")
        _searching.add(application_id)
    try:
        with pipeline.live_run(application_id):
            app, job = _get_app_and_job(session, application_id)
            if app.status != "ready" or not app.resume_json:
                raise HTTPException(409, "Choose a ready resume first.")
            return library_call(email_contacts.change, session, app, job, body)
    finally:
        with _email_lock:
            _searching.discard(application_id)
