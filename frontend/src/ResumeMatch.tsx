import type { MatchRow } from "./types";

export default function ResumeMatch({ rows, local }: { rows: MatchRow[]; local?: boolean }) {
  const count = (status: MatchRow["status"]) => rows.filter(row => row.status === status).length;
  const groups = (["Required", "Responsibility", "Preferred", "Keyword"] as const).map(category => {
    const items = rows.filter(row => row.category === category);
    const total = category === "Keyword" ? items.filter(row => row.profile).length : items.length;
    const covered = items.filter(row => row.status === "Covered").length;
    return { category, items, total, covered };
  });
  return <section className="card">
    <h2>Resume match</h2>
    {local ? <p>Local wording overlap only. Check excerpts for meaning, alternatives and seniority. A missing match may reflect different wording.</p> : <p>Compare the saved resume with your profile at generation time. Review partial or uncertain matches before applying.</p>}
    <div>{groups.map(({ category, covered, total }) => (
      <span className="chip" key={category}>
        {category === "Keyword" ? "Supported keywords" : category} {total ? covered + " / " + total : "—"}
      </span>
    ))}</div>
    <p>{count("Omitted")} supported but omitted · {count("Profile gap")} profile gaps · {count("Review")} to review</p>
    {!local && <p className="muted">Qualifications use model assessments with checked excerpts. Keywords use exact text, so synonyms can be missed. These counts do not predict an interview.</p>}
    {groups.map(({ category, items }) => items.length > 0 && <div key={category}>
      <h3>{category === "Keyword" ? "Keywords" : category === "Responsibility" ? "Responsibilities" : category + " qualifications"}</h3>
      {items.map((row, index) => <details key={index} style={{paddingBlock: ".45rem"}}>
        <summary style={{cursor: "pointer"}}>
          <span className={row.status === "Covered" ? "pill pill-ok" : "pill pill-warn"}>{row.status}</span>{" "}
          {row.requirement}
        </summary>
        <dl>
          <dt><strong>Profile evidence</strong></dt>
          <dd>{row.profile || "No confirmed excerpt"}</dd>
          <dt><strong>Resume evidence</strong></dt>
          <dd>{row.resume || "No confirmed excerpt"}</dd>
        </dl>
      </details>)}
    </div>)}
  </section>;
}
