import json
from pathlib import Path

import pytest
from sqlmodel import select
from backend.app.models import (Application, ApplicationVersion, Job, LibraryResume, Profile,
    get_master_profile, set_contact, set_master_profile)
from backend.app.schemas import ResumeDoc
from backend.app.services import guide_review, library, local_match, pipeline, render
from backend.app.services.intake import IntakeResult

POSTING = """Backend Engineer
Responsibilities:
Build Python services
Requirements:
Python
PostgreSQL
Preferred Qualifications:
Kubernetes
Benefits:
Paid vacation"""


@pytest.fixture
def saved(session, deepseek_fake):
    intake, _ = deepseek_fake.structured(task="intake", system="", user_content="", schema_model=IntakeResult)
    profile = Profile(name=intake.contact.name)
    set_contact(profile, intake.contact)
    set_master_profile(profile, intake.master_profile)
    job = Job(url="example", raw_text=POSTING)
    session.add_all([profile, job])
    session.flush()
    doc = ResumeDoc.model_validate(json.loads(Path("backend/app/fixtures/tailor.json").read_text())["resume"])
    source = Application(profile_id=profile.id, job_id=job.id, resume_json=doc.model_dump_json(),
                         status="ready", cover_letter_md="Never copy this", outreach_json="{}")
    session.add(source)
    session.commit()
    deepseek_fake.calls.clear()
    return profile, source, doc


def test_guide_and_ranking(saved):
    profile, _, doc = saved
    master = get_master_profile(profile)
    bank = local_match.evidence(master)
    post, weak = local_match.extract(POSTING)
    assert post.nice_to_haves == ["Kubernetes"]
    assert not weak
    result = local_match.compare(post, weak, bank, doc, "Backend Engineer")
    assert result["score"] >= 85 and result["advice"] == "Reuse existing resume"
    sparse = doc.model_copy(deep=True)
    sparse.sections = []
    sparse.summary = sparse.headline = ""
    result = local_match.compare(post, weak, bank, sparse, "Backend Engineer")
    assert "Consider generating" in result["advice"]
    post.must_haves = ["Salesforce"]
    assert "gaps" in local_match.compare(post, weak, bank, doc, "Backend Engineer")["advice"]
    post.must_haves = ["10 years Python"]
    assert local_match.compare(post, weak, bank, doc, "Backend Engineer")["rows"][0]["status"] == "Review"
    assert local_match.extract("Title only")[1]
    doc.sections[0].items[0].bullets = ["Built a service. Added tests."] * 9
    with pytest.raises(ValueError, match="at most 8"):
        guide_review.enforce(doc)
    assert "single sentence" in str(guide_review.inspect_resume(doc)["errors"])


def test_free_reuse_and_materials(saved, client, engine, session, deepseek_fake, fake_settings, monkeypatch):
    profile, source, doc = saved
    path = f"/api/profiles/{profile.id}/library"
    assert client.get(path).json()["suggestions"][0]["source_id"] == source.id
    body = dict(name="Backend Engineer", source_id=source.id)
    approved = client.post(path, json=body)
    assert approved.status_code == 200, approved.text
    entry = approved.json()
    assert not entry["stale"]
    assert entry["guide"]["version"] == guide_review.VERSION
    created = client.post("/api/applications/batch", json={"profile_id":profile.id,
        "jobs":[{"posting_text": POSTING, "depth":"quick"}]}).json()[0]
    assert created["status"] == "not_started"
    aid = created["id"]
    url = f"/api/applications/{aid}"
    ranked = client.post(url+"/recommendations", json={"text":""}).json()
    assert ranked["matches"][0]["id"] == entry["id"]
    response = client.post(url+f"/reuse/{entry['id']}")
    assert response.status_code == 200, response.text
    detail = client.get(url).json()
    assert detail["guide"]["placement"]["supported"]
    assert detail["resume"] == entry["resume"]
    assert not detail["cover_letter_md"] and not detail["outreach"]
    assert not deepseek_fake.calls and detail["cost_usd"] == 0
    path_out = Path(response.json()["export_dir"])
    assert {p.name for p in path_out.iterdir()} == {"resume.pdf"}
    assert client.get(url+"/exports/cover_letter.pdf").status_code == 404
    original = (path_out/"resume.pdf").read_bytes()
    assert client.post(url+f"/reuse/{entry['id']}").status_code == 422
    monkeypatch.setattr(pipeline, "get_settings", lambda: fake_settings)
    result = pipeline.generate_materials(aid, engine, deepseek_fake)
    assert not result["error_message"], result
    assert "cover" in [call["task"] for call in deepseek_fake.calls]
    assert "tailor" not in [call["task"] for call in deepseek_fake.calls]
    assert original == (path_out/"resume.pdf").read_bytes()
    assert {p.name for p in path_out.iterdir()} == {"resume.pdf", "cover_letter.txt"}
    assert client.get(url).json()["cover_letter_md"] != "Never copy this"
    assert len(session.exec(select(ApplicationVersion).where(ApplicationVersion.application_id==aid)).all()) == 2


def test_profile_boundary_versions_and_retirement(saved, session, tmp_path, monkeypatch):
    profile, source, doc = saved
    monkeypatch.setattr(render, "_render_pdf_bytes", lambda *args: b"")
    approval = library.Approval(name="Backend", source_id=source.id)
    entry = library.approve(session, profile.id, approval, tmp_path)
    other = Profile(name="Other")
    session.add(other)
    session.flush()
    with pytest.raises(ValueError):
        library.approve(session, other.id, approval, tmp_path)
    assert not library.catalog(session,other.id)["entries"]
    profile.voice_notes = "Changed"
    session.add(profile)
    session.commit()
    assert library.catalog(session,profile.id)["entries"][0]["stale"]
    approval.previous_id = entry["id"]
    approval.name = "Renamed"
    session.delete(source)
    session.commit()
    newer = library.approve(session,profile.id,approval,tmp_path)
    assert newer["version"] == 2 and newer["resume"] == entry["resume"]
    assert session.get(LibraryResume,entry["id"]).retired
    library.retire(session,profile.id,newer["id"])
    assert not library.entries(session,profile)


def test_title_does_not_override_duties(saved):
    profile, _, doc = saved
    bank = local_match.evidence(get_master_profile(profile))
    sparse = doc.model_copy(deep=True)
    sparse.sections = []
    sparse.summary = sparse.headline = ""
    for title in ("Backend Engineer", "Customer Solutions Specialist"):
        post, weak = local_match.extract(title+"\nResponsibilities:\nBuild Python services\nPostgres")
        assert local_match.compare(post, weak, bank, doc, "Other")["score"] > local_match.compare(post, weak, bank, sparse, title)["score"]


def test_preview_proposes_one_page_without_overwriting_source(saved, client, session):
    profile, source, doc = saved
    profile.one_page_resume = True
    session.add(profile)
    session.commit()
    original = source.resume_json
    doc.sections[0].items[0].bullets = ["Built a Python API for inbound records " * 3] * 8
    path = f"/api/profiles/{profile.id}/library"
    preview = client.post(path+"/preview", json=doc.model_dump())
    assert preview.status_code == 200, preview.text
    result = preview.json()
    assert result["removed"] and result["fitted"]
    assert client.post(path, json=dict(name="Backend",source_id=source.id,resume=doc.model_dump())).status_code == 422
    assert not library.entries(session,profile)
    session.refresh(source)
    assert source.resume_json == original


def test_url_and_paste_recovery_stay_free(saved, client, monkeypatch):
    from backend.app.services import fetcher
    profile, _, _ = saved
    aid = client.post("/api/applications/batch",json={"profile_id":profile.id,
        "jobs":[{"url":"https://example.com/job"}]}).json()[0]["id"]
    url = f"/api/applications/{aid}"
    monkeypatch.setattr(fetcher, "resolve_posting", lambda url:fetcher.FetchResult(status="needs_paste",reason="Blocked"))
    assert client.post(url+"/recommendations",json={"text":""}).json()["needs_paste"] == "Blocked"
    assert client.post(url+"/recommendations",json={"text":POSTING}).json()["matches"] == []
    detail = client.get(url).json()
    assert detail["status"] == "not_started" and detail["cost_usd"] == 0 and detail["raw_text_present"]


def test_bullet_only_selection_and_context(saved, session):
    from backend.app.services.resume_guidance import contains_keyword
    from backend.app.models import set_parsed
    profile, source, doc = saved
    master = get_master_profile(profile)
    post, _ = local_match.extract(POSTING)
    for pid, extra in [(profile.id, ""), (profile.id, "SQL"), (profile.id, "SQL")]:
        job = Job(url="example")
        other = post.model_copy(deep=True)
        if extra:
            other.must_haves.append(extra)
        set_parsed(job, other)
        session.add(job)
        session.flush()
        session.add(Application(profile_id=pid, job_id=job.id))
    examples = guide_review.comparable_posts(session, profile.id, post)
    assert len(examples) == 2
    post.must_haves.append("ImaginaryProduct")
    guide_review.prepare_generation(doc)
    assert not any(s.type == "skills" for s in doc.sections)
    assert "Technical skills" not in render.render_resume_html(doc, "classic")
    assert not contains_keyword("pytest regression checks", "regression")
    assert not contains_keyword("Azure AI Foundry", "Azure")
    assert contains_keyword("logistic regression", "regression")
    assert not contains_keyword("JavaScript", "Java")
    assert contains_keyword("Built with C++", "C++")


@pytest.mark.pdf
def test_only_rendered_bullet_text_counts_for_placement(saved):
    profile, _, doc = saved
    master = get_master_profile(profile)
    post, _ = local_match.extract(POSTING)
    post.keywords = ["Python", "FastAPI"]
    doc.headline = "Python"
    doc.summary = ""
    work = next(s for s in doc.sections if s.type == "experience")
    work.items = work.items[:1]
    work.items[0].bullets = ["Built a FastAPI service for event ingestion."]
    doc.sections = [s for s in doc.sections if s.type in ("experience", "skills")]
    pdf = render._render_pdf_bytes(render.render_resume_html(doc, "classic"), "Letter")
    report = json.loads(guide_review.measure(doc, master, post, pdf))
    assert report["placement"]["early"] == ["FastAPI"]
    assert report["placement"]["demonstrated"] == ["FastAPI"]
    assert "Python" in report["placement"]["supported"]
    assert report["errors"]
    guide_review.prepare_generation(doc)
    assert not guide_review.inspect_resume(doc)["errors"]


def test_section_order_and_duplicate_evidence(saved):
    _, _, doc = saved
    guide_review.prepare_generation(doc)
    work = next(s for s in doc.sections if s.type == "experience")
    projects = next(s for s in doc.sections if s.type == "projects")
    for first, second in [(work, projects), (projects, work)]:
        doc.sections = [first, second]
        html = render.render_resume_html(doc, "classic")
        assert html.index("section-" + first.type + '"') < html.index("section-" + second.type + '"')
    work.items[0].bullets.append(projects.items[0].bullets[0])
    with pytest.raises(ValueError, match="repeats"):
        guide_review.enforce(doc)
    doc.sections = [projects]
    guide_review.enforce(doc)

def test_audit_flags_unverified_technology(saved):
    profile, _, doc = saved
    guide_review.prepare_generation(doc)
    doc.sections[0].items[0].bullets = ["Built a reporting pipeline with Snowflake."]
    report = json.loads(guide_review.measure(doc, get_master_profile(profile), None, None))
    assert any("snowflake" in warning for warning in report["warnings"])


def test_automatic_matching_approval_and_duplicates(saved, client, session, tmp_path, monkeypatch, deepseek_fake):
    profile, source, doc = saved
    monkeypatch.setattr(render, "_render_pdf_bytes", lambda *args: b"")
    draft = library.approve(session, profile.id, library.Approval(
        name="Backend Engineer", source_id=source.id), tmp_path, pending_review=True)
    jobs = [{"url": "https://acme.example/" + suffix, "posting_text": POSTING}
            for suffix in ("1", "2", "1?utm_source=other")]
    response = client.post("/api/applications/batch", json={"profile_id":profile.id,"jobs":jobs}).json()
    assert response[2]["duplicate"] and response[2]["id"] == response[0]["id"]
    for item in response[:2]:
        job = client.get("/api/applications/" + str(item["id"])).json()
        assert job["recommendation"]["pending_review"] and job["recommendation"]["name"] == "Backend Engineer"
    path = "/api/applications/" + str(response[0]["id"])
    assert client.post(path+"/reuse/"+str(draft["id"])).status_code == 422
    library.approve(session,profile.id,library.Approval(name="Backend Engineer",source_id=source.id,
                    previous_id=draft["id"]),tmp_path)
    listed = client.get("/api/applications").json()
    assert not next(a for a in listed if a["id"] == response[0]["id"])["recommendation"]["pending_review"]
    assert not deepseek_fake.calls


def test_email_drafts_history_public_and_hunter(saved, client, session, monkeypatch):
    from backend.app.services import email_contacts
    import httpx
    profile, app, doc = saved
    app.outreach_json = None
    session.add(app)
    other = Application(profile_id=profile.id, job_id=app.job_id, status="ready", resume_json=app.resume_json)
    session.add(other)
    session.commit()
    url = f"/api/applications/{app.id}/emails"
    monkeypatch.delenv("HUNTER_API_KEY",raising=False)
    assert client.post(url,json=dict(kind="hunter",domain="acme.example")).status_code == 422
    monkeypatch.setattr(email_contacts,"public_page",lambda *a:"<p>For accommodations contact jobs@acme.example</p><p>Recruiting: apply@acme.example</p>")
    result=client.post(url,json=dict(kind="public",domain="acme.example")).json()
    assert [c["email"] for c in result["contacts"]]==["apply@acme.example"]
    mail="pat@acme.example"
    result=client.post(url,json=dict(kind="manual",email=mail,name="Pat Smith",role="Engineer")).json()
    assert "Hi Pat" in result["contacts"][1]["body"]
    edited=dict(email=mail,subject="A question",body="Hello Pat")
    assert client.post(url,json=dict(kind="save",**edited)).is_success
    assert client.get(url).json()["contacts"][1]["body"]=="Hello Pat"
    assert client.post(url,json=dict(kind="sent",**edited)).is_success
    history = client.get(f"/api/applications/{other.id}/emails").json()["history"]
    assert history[mail]["id"]==app.id
    monkeypatch.setenv("HUNTER_API_KEY","never-return-this")
    calls=[]
    def lookup(url, **kw):
        calls.append(kw)
        return httpx.Response(200,request=httpx.Request("GET",url),headers={"X-Credits-Used":"1"},
            json={"data":{"emails":[dict(value="lee@acme.example",position="Recruiter",first_name="Lee",
            sources=[{"uri":"https://acme.example/team"}],verification={"status":"valid"})]}})
    monkeypatch.setattr(email_contacts.httpx,"get",lookup)
    response=client.post(url,json=dict(kind="hunter",domain="acme.example"))
    assert len(calls)==1 and response.json()["credits"]==1 and "never-return-this" not in response.text
    assert response.json()["contacts"][1]["origin"]=="Hunter verified"
    assert client.post(url,json=dict(kind="hunter",domain="acme.example")).status_code==422 and len(calls)==1

def test_spending_verdict_requires_a_specific_accomplishment(saved):
    profile, _, doc = saved
    bank = local_match.evidence(get_master_profile(profile))
    post, _ = local_match.extract(POSTING)
    post.must_haves = ["Salesforce"]
    assert local_match.compare(post, False, bank, doc, "Backend")["verdict"] == "Review qualifications"
    post.must_haves = ["FastAPI"]
    doc.sections = []
    doc.headline = doc.summary = ""
    report = local_match.compare(post, False, bank, doc, "Backend")
    assert report["verdict"] == "Tailoring could help"
    assert report["improvements"][0]["source"] in report["reason"]
    assert local_match.compare(post, True, bank, doc, "Backend")["verdict"] == "Insufficient information"
