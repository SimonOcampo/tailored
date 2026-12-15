import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { jsonInit, request } from "./api";

type Contact = {
  email: string;
  name: string;
  role: string;
  origin: string;
  url?: string;
  evidence?: string;
  body: string;
  subject: string;
  sent?: string;
};
type Panel = {
  contacts: Contact[];
  history: Record<string, {date:string; id:number}>;
  credits: number;
  domain: string;
  message?: string;
  hunter: boolean;
};

export function gmailUrl(contact: Pick<Contact, "email" | "subject" | "body">) {
  const params = new URLSearchParams({view:"cm", fs:"1", to:contact.email, su:contact.subject, body:contact.body});
  return "https://mail.google.com/mail/?" + params;
}

export default function EmailPanel({id}:{id:number}) {
  const path = "/applications/" + id + "/emails";
  const [data, setData] = useState<Panel>();
  const [domain, setDomain] = useState("");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  const [edits, setEdits] = useState<Record<string, Partial<Contact>>>({});
  useEffect(() => {
    let current = true;
    request<Panel>(path).then(result => {
      if (current) {setData(result); setDomain(result.domain);}
    }).catch(e => {if (current) setError(String(e));});
    return () => {current = false;};
  }, [path]);

  async function act(kind:string, fields:Record<string,string> = {}) {
    setBusy(true);
    setError("");
    setNote("");
    try {
      const result = await request<Panel>(path, jsonInit("POST", {kind, domain, ...fields}));
      setData(result);
      if (fields.email) setEdits(previous => {
        const next = {...previous};
        delete next[fields.email];
        return next;
      });
      setNote(kind === "save" ? "Draft saved." : kind === "sent" ? "Recorded as sent." : "");
      return true;
    } catch(e) {setError(String(e)); return false;}
    finally {setBusy(false);}
  }

  return <section className="email-panel">
    <h2>Email outreach</h2>
    {error && <p role="alert" className="alert alert-error">{error}</p>}
    {note && <p role="status">{note}</p>}
    {data && <>
      <div className="card">
        <label className="field">Employer domain
          <input className="input" value={domain} placeholder="company.com" onChange={e=>setDomain(e.target.value)}/>
        </label>
        <div className="row">
          <button className="btn btn-primary" disabled={busy || !domain || data.contacts.length>=3}
            onClick={()=>act("public")}>Find contacts · Free</button>
          <button className="btn" disabled={busy || !domain || !data.hunter || data.contacts.length>=3}
            onClick={()=>act("hunter")}>Look up with Hunter · Uses credits</button>
        </div>
        <p className="muted">{data.hunter ? "Hunter key configured" : "Hunter optional · Set HUNTER_API_KEY in .env and restart to enable" } · {data.credits} credits recorded for this job</p>
        {busy && <p role="status">Updating contacts…</p>}
        {data.message && <p>{data.message}</p>}
        <details>
          <summary>Add a contact from SignalHire or another source</summary>
          <form onSubmit={async e=>{
            e.preventDefault();
            const form=e.currentTarget;
            const input=new FormData(form);
            if (await act("manual", {email:String(input.get("email")), name:String(input.get("name")), role:String(input.get("role"))})) form.reset();
          }}>
            <label className="field">Name<input name="name" className="input"/></label>
            <label className="field">Role<input name="role" className="input" placeholder="Technical recruiter"/></label>
            <label className="field">Work email<input required name="email" type="email" className="input"/></label>
            <button disabled={busy || data.contacts.length>=3} className="btn">Add contact and draft email</button>
          </form>
        </details>
      </div>
      {data.contacts.map(saved=>{
        const c = {...saved, ...edits[saved.email]};
        const prior=data.history[c.email];
        const update=(field:string,value:string)=>setEdits(previous=>({...previous,[c.email]:{...previous[c.email],[field]:value}}));
        const draft={email:c.email,subject:c.subject,body:c.body};
        return <article className="card" key={c.email}>
          <h3>{c.name || c.role}{c.name && " · " + c.role}</h3>
          <p>{c.email} · {c.origin} {c.url && <a href={c.url} target="_blank" rel="noreferrer">Source</a>}</p>
          {c.evidence && <details><summary>Source excerpt</summary><blockquote>{c.evidence}</blockquote></details>}
          {prior && <p className="alert">Already contacted on {new Date(prior.date).toLocaleDateString()} for <Link to={"/applications/"+prior.id}>another application</Link>.</p>}
          {c.sent && <p>Marked sent on {new Date(c.sent).toLocaleDateString()}</p>}
          <label className="field">Subject<input className="input" value={c.subject} maxLength={200} readOnly={!!c.sent} onChange={e=>update("subject",e.target.value)}/></label>
          <label className="field">Message<textarea className="textarea" rows={9} maxLength={4000} value={c.body} readOnly={!!c.sent} onChange={e=>update("body",e.target.value)}/></label>
          <div className="row">
            {!c.sent && <a className="btn btn-primary" target="_blank" rel="noreferrer" href={gmailUrl(c)}>Open in Gmail</a>}
            {!c.sent && <button className="btn" disabled={busy} onClick={()=>act("save",draft)}>Save draft</button>}
            <button className="btn" onClick={async()=>{
              try {await navigator.clipboard.writeText("To: "+c.email+"\nSubject: "+c.subject+"\n\n"+c.body); setNote("Copied draft.");}
              catch {setError("Select and copy the email text above.");}
            }}>Copy email</button>
            {!c.sent && <button className="btn" disabled={busy} onClick={()=>act("sent",draft)}>Mark as sent</button>}
            {!c.sent && <button className="btn" disabled={busy} onClick={()=>act("remove",{email:c.email})}>Remove</button>}
          </div>
          {edits[c.email] && <p className="muted">Unsaved edits · Save your draft before leaving this tab.</p>}
        </article>;
      })}
    </>}
  </section>;
}
