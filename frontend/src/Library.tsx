import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { request, jsonInit } from "./api";
import { usePerson } from "./person";
import ResumeMatch from "./ResumeMatch";
import type { Guide, ResumeDoc, MatchRow } from "./types";

type Source = { id: number; label: string; resume: ResumeDoc; guide: Guide };
type Entry = { pending_review?:boolean; id: number; source_id: number; name: string; resume: ResumeDoc; guide: Guide; stale: boolean; version: number };
type Suggestion = { name: string; source_id: number; sample: number; recurring: [string, number][] };
type Catalog = { entries: Entry[]; sources: Source[]; suggestions: Suggestion[] };
type Match = { pending_review?:boolean; verdict?:string; reason?:string; id: number; name: string; version: number; score: number | null; advice: string; rows: MatchRow[] };
type Preview = {html:string; guide:Guide; fitted:ResumeDoc|null; removed:string[]};
type Results = { needs_paste?: string; title?: string; weak?: boolean; matches: Match[] };

export function GuideReview({ guide }: { guide: Guide }) {
  const place = guide.placement;
  const priorities = place?.priorities ?? place?.supported ?? [];
  const present = place?.present ?? place?.early ?? [];
  const recurring = Object.entries(place?.counts ?? {}).filter(([,n])=>n>=2).sort((a,b)=>b[1]-a[1]);
  return <details className="card">
    <summary style={{cursor:"pointer"}}>Resume guide {guide.version.split("-")[0]} · {guide.errors.length} issues · {guide.warnings.length} review notes
      {place && ` · ${present.length}/${priorities.length} keywords in the first half of page one`}</summary>
    {guide.errors.map((e,i) => <p className="alert alert-error" key={i}>{e}</p>)}
    {guide.warnings.map((w,i) => <p key={i}>{w}</p>)}
    {place && <>
      {place.demonstrated && <>
        <p>Only work and project bullets count toward placement. The 75% target is advisory.</p>
        <p>Supported terms absent from bullets — {place.supported.filter(w=>!place.demonstrated?.includes(w)).join(", ") || "None"}</p>
      </>}
      <p>Found near the top — {present.join(", ") || "None"}</p>
      {place.priorities && <>
        <p>Target 75% · {Math.round(100*present.length/priorities.length)}% of priority keywords visible in the first half of page one.</p>
        <p className="muted">Priorities include supported posting keywords required here or repeated in similar jobs. If neither applies, all supported keywords count. The full posting check found {place.early.length} of {place.supported.length} supported keywords near the top.</p>
        <p>Compared {place.samples} distinct job descriptions with requirements. {(place.samples??0)<10?"Early estimate. The guide recommends 10–15.":""}</p>
        {recurring.length>0 && <p>Recurring requirements — {recurring.map(([word,n])=>word+" ("+n+")").join(", ")}</p>}
      </>}
    </>}
  </details>;
}

export function LibraryScreen() {
  const { person } = usePerson();
  return person ? <Library key={person.id} profile={person.id}/> : <Link to="/profiles">Select a person first</Link>;
}

function Library({profile}: {profile:number}) {
  const [query] = useSearchParams();
  const path = `/profiles/${profile}/library`;
  const [data,setData] = useState<Catalog>();
  const [error,setError] = useState("");
  const [busy,setBusy] = useState(false);
  const [draft,setDraft] = useState<{name:string; source_id:number; resume:ResumeDoc; previous_id?:number; snapshot?:boolean; guide:Guide}>();
  const [preview,setPreview] = useState<Preview & {resume:ResumeDoc}>();
  const [revision,refresh] = useState(0);
  useEffect(() => {
    let active = true;
    request<Catalog>(path).then(result => { if(active) setData(result); })
      .catch(e => { if(active) setError(String(e)); });
    return () => { active = false; };
  },[path,revision]);
  async function save(retire?:number) {
    setBusy(true); setError("");
    try {
      if(retire) await request(path+"/"+retire,{method:"DELETE"});
      else if(draft) {
        const {name,source_id,resume,previous_id}=draft;
        await request(path,jsonInit("POST",{name,source_id,resume,previous_id}));
      }
      setDraft(undefined); setData(undefined); refresh(n=>n+1);
    } catch(e) { setError(String(e)); window.scrollTo(0,0); }
    finally { setBusy(false); }
  }
  async function previewDraft(resume:ResumeDoc) {
    setBusy(true); setError("");
    try {
      const result=await request<Preview>(path+"/preview",jsonInit("POST",resume));
      setPreview({...result,resume});
    } catch(e){setError(String(e)); window.scrollTo(0,0);}
    finally {setBusy(false);}
  }
  function start(source:Source, name:string) {
    window.scrollTo(0,0); setError(""); setDraft({source_id:source.id,name,resume:source.resume,guide:source.guide});
  }
  useEffect(()=>{
    if (data && !draft) document.getElementById(window.location.hash.slice(1))?.scrollIntoView();
  },[data, draft]);
  return <div>
    <h1>Resume Library</h1>
    <p>All current masters participate in free matching. Review and approve a master to use its PDF.</p>
    {error && <p role="alert" className="alert alert-error">{error}</p>}
    {!data && !error && <p role="status">Comparing your saved applications…</p>}
    {data && (draft ? <div className="card">
      <h2>Review before approval</h2>
      <label className="field">Role family<input className="input" value={draft.name} onChange={e=>setDraft({...draft,name:e.target.value})}/></label>
      <label className="field">Resume source<select className="select" value={draft.snapshot ? "" : draft.source_id}
        onChange={e=>{
          const source=data.sources.find(s=>s.id===Number(e.target.value));
          if(source) setDraft({...draft,snapshot:false,source_id:source.id,resume:source.resume,guide:source.guide});
          else { const entry=data.entries.find(item=>item.id===draft.previous_id); if(entry) setDraft({...entry,snapshot:true,previous_id:entry.id}); }
        }}>
        {draft.previous_id && <option value="">Approved snapshot</option>}
        {data.sources.map(s=><option key={s.id} value={s.id}>{s.label}</option>)}
      </select></label>
      <p className="muted">Checks below describe the selected version. Approval checks your edits again and uses current contact details.</p>
      <GuideReview guide={draft.guide}/>
      <h3>{draft.resume.contact.name}</h3>
      {(["headline","summary"] as const).map(field=><label key={field} className="field">
        {field==="headline" ? "Headline (normally blank)" : "Summary (only for a supported exception)"}
        <textarea className="textarea" rows={field==="headline"?1:3} value={draft.resume[field]}
          onChange={e=>setDraft({...draft,resume:{...draft.resume,[field]:e.target.value}})}/>
      </label>)}
      {draft.resume.sections.map((s,i)=><section key={i}>
        <h3>{s.title}</h3>
        {s.type==="experience" || s.type==="projects" ? s.items.map((item,j)=>{
          const title="role" in item ? [item.role,item.company,item.start,item.end || "Current"].join(" · ") : item.name;
          return <label key={j} className="field">{title}
            <textarea className="textarea" rows={Math.max(3,item.bullets.length*2)} value={item.bullets.join("\n")}
              onChange={e=>{
                const resume=structuredClone(draft.resume);
                const section=resume.sections[i];
                if(section.type==="experience" || section.type==="projects") section.items[j].bullets=e.target.value.split("\n");
                setDraft({...draft,resume});
              }}/>
          </label>;
        }) : s.type==="skills" ? s.groups.map(g=><p key={g.label}>{g.label} — {g.items.join(", ")}</p>) :
          s.items.map((item,j)=><p key={j}>{typeof item==="string" ? item : Object.values(item).filter(Boolean).join(" · ")}</p>)}
      </section>)}
      <p>Use one bullet per line. Check claims, employer references and contact details before approval.</p>
      {preview?.resume===draft.resume && <>
        {preview.fitted && <section className="card">
          <h3>Suggested one-page version</h3>
          <p>The preview omits these lines to keep your type size and one-page preference. Your original stays intact.</p>
          <ul>{preview.removed.map((text,i)=><li key={i}>{text}</li>)}</ul>
          <button className="btn" onClick={()=>{
            if(!preview.fitted) return;
            setDraft({...draft,resume:preview.fitted,guide:preview.guide});
            setPreview({...preview,resume:preview.fitted,fitted:null});
          }}>Use this shorter draft</button>
        </section>}
        <GuideReview guide={preview.guide}/>
        <iframe className="library-preview" title="Library resume preview" sandbox="" srcDoc={preview.html}/>
      </>}
      <button className="btn" disabled={busy} onClick={()=>previewDraft(draft.resume)}>Preview and check edits</button>
      <div className="row" style={{marginTop:"1rem"}}><button className="btn btn-primary" disabled={busy||!draft.name.trim()||!!(preview?.resume===draft.resume && preview.fitted)} onClick={()=>save()}>{busy?"Checking…":"Approve resume"}</button>
        <button className="btn" disabled={busy} onClick={()=>{setDraft(undefined);setError("");}}>Cancel</button></div>
    </div> : <>
      {query.get("return") && /^\d+$/.test(query.get("return")!) && <Link className="btn" to={"/applications/"+query.get("return")}>Back to job</Link>}
      <h2>Master resumes · {data.entries.length}</h2>
      {!data.entries.length && <p>Approve a suggestion or choose a completed application below.</p>}
      {data.entries.map(e=><article className="card" id={"master-"+e.id} key={e.id}>
        <h3>{e.name} · v{e.version}</h3>
        <p>{e.pending_review ? "Pending review" : "Approved"}</p>
        {e.stale && <p className="alert">Profile or guide changed. Review and approve again to enable matching.</p>}
        <div className="row"><button disabled={busy} className="btn" onClick={()=>setDraft({...e,snapshot:true,previous_id:e.id})}>{e.pending_review ? "Review master" : "Review or replace"}</button>
        <button disabled={busy} className="btn" onClick={()=>{if(window.confirm("Retire "+e.name+" from matching?")) void save(e.id);}}>Retire</button></div>
      </article>)}
      <h2>Suggested role families</h2>
      <p className="muted">Based on distinct postings and your current profile. Aim for 10–15 examples per role. Merge similar suggestions by approving just one.</p>
      <div className="library-grid">{data.suggestions.map(s=>{
        const source=data.sources.find(a=>a.id===s.source_id);
        return source && <article className="card" key={s.name}>
          <h3>{s.name}</h3>
          <p className="muted">{s.sample} distinct posting{s.sample===1?"":"s"}{s.sample<10?" · Early suggestion":""}</p>
          <div>{s.recurring.slice(0,6).map(([word,n])=><span key={word} className="chip">{word} · {n}</span>)}</div>
          <p>{source.label}</p>
          <button className="btn" onClick={()=>start(source,s.name)}>Review suggestion</button>
        </article>;
      })}</div>
      <h2>Saved resumes</h2>
      {!data.sources.length && <p>Complete a first application to start your library.</p>}
      {data.sources.map(s=><div key={s.id} className="row"><Link to={"/applications/"+s.id}>{s.label}</Link>
        <button className="btn btn-small" onClick={()=>start(s,"")}>Add to library</button></div>)}
    </>)}
  </div>;
}

export function LocalMatches({id,reload}:{id:number;reload:()=>void}) {
  const [showAll,setShowAll] = useState(false);
  const [results,setResults]=useState<Results>();
  const [error,setError]=useState("");
  const [busy,setBusy]=useState(false);
  const [text,setText]=useState("");
  const path="/applications/"+id;
  useEffect(()=>{
    const controller=new AbortController();
    request<Results>(path+"/recommendations",{...jsonInit("POST",{text:""}),signal:controller.signal})
      .then(setResults).catch(e=>{if(!controller.signal.aborted)setError(String(e));});
    return ()=>controller.abort();
  },[path]);
  async function act(entry?:number, retry=false) {
    setBusy(true); setError("");
    try {
      if(entry) { await request(path+"/reuse/"+entry,{method:"POST"}); reload(); }
      else {
        setResults(await request<Results>(path+(retry?"/match-again":"/recommendations"),jsonInit("POST",{text})));
        reload();
      }
    } catch(e) { setError(String(e)); window.scrollTo(0,0); }
    finally {setBusy(false);}
  }
  return <section className="card">
    <h2>Recommended resume</h2>
    {error && <div role="alert">{error}</div>}
    {!results && !error && <p role="status">Checking posting locally…</p>}
    {results?.title && <h3>{results.title}</h3>}
    {results?.needs_paste ? <p>{results.needs_paste}</p> : results && !results.matches.length ?
      <p>No current master resumes. <Link to="/library">Review your library</Link></p> : null}
    {results?.matches.slice(0, showAll ? undefined : 1).map((m,i)=><article className="library-match" key={m.id}>
      <h3>{m.name} · v{m.version}{m.pending_review && " · Pending review"}</h3>
      <strong className="match-verdict">{m.verdict ?? m.advice}</strong>
      <p>{m.reason}</p>
      {m.pending_review ?
        <Link className="btn" to={"/library?return="+id+"#master-"+m.id}>Review master to enable reuse</Link> :
        <button className="btn btn-primary" disabled={busy} onClick={()=>act(m.id)}>Use this resume · Free</button>}
      <details open={!m.verdict && i===0}>
        <summary>View comparison · {m.score===null?"Unscored":m.score+"% of supported evidence"}</summary>
        <ResumeMatch rows={m.rows} local/>
      </details>
    </article>)}
    {results && results.matches.length>1 && <button className="btn" onClick={()=>setShowAll(!showAll)}>{showAll?"Show best match":"Compare other masters"}</button>}
    {results?.needs_paste && <button className="btn" disabled={busy} onClick={()=>act(undefined,true)}>Retry URL · Free</button>}
    <details open={!!results?.needs_paste}><summary>Paste or correct posting</summary>
      <textarea aria-label="Posting text" className="textarea" rows={8} value={text} onChange={e=>setText(e.target.value)}/>
      <button className="btn" disabled={busy||!text.trim()} onClick={()=>act()}>Compare for free</button></details>
  </section>;
}
