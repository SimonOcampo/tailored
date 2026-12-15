"""Offline lexical ranking. A matching excerpt is a lead, never a new profile fact."""
import re
from collections import Counter
from functools import lru_cache

from ..schemas import ParsedPosting
from .tailor import _evidence_strings

FAMILIES = {
    "Backend Engineer": "backend apis database microservices postgres rest fastapi distributed services",
    "Full-Stack Engineer": "fullstack frontend react typescript javascript user interface web css",
    "Applied AI Engineer": "llm generative rag ai agents agentic embeddings prompts nlp inference extraction retrieval gemini openai",
    "Forward Deployed Engineer": "forward deployed customer clients stakeholders deployment integrations consulting",
    "Data / ML Engineer": "data pipeline ml etl spark pandas training analytics warehouse models pytorch classifier features scikit numpy regression",
    "Software Engineer": "software engineer programming algorithms systems testing debugging development",
}
ALIASES = {
    r"full[ -]?stack": "fullstack", r"back[ -]?end": "backend", r"front[ -]?end": "frontend",
    r"machine learning": "ml", r"artificial intelligence": "ai", r"large language models?": "llm",
    r"amazon web services": "aws", r"google cloud platform": "gcp", r"postgresql": "postgres",
    r"llms": "llm", r"hugging face": "huggingface", r"node\.?js": "nodejs", r"react\.?js": "react", r"k8s": "kubernetes", r"restful": "rest",
    r"large language model": "llm", r"gemini": "gemini llm", r"\bscikit-learn": "sklearn",
    r"retrieval[ -]augmented generation": "rag", r"ci/cd": "cicd", r"js": "javascript",
    r"bachelor['’]?s?": "bachelor", r"bs|b\.s": "bachelor",
}
STOP = set("""a an the and or we our your you they is of in by with to as at from on for this who be have
has their that it will can are experience years year using work working required requirements qualifications
strong knowledge familiarity ability proficiency understanding preferred must skills plus including such
team teams looking into good related relevant proven minimum projects role job position new graduate grad
professional environment hands practical building build develop developing use used excellent other some
design designing high quality modern technologies technical across through about support""".split())
TECH = set("""python javascript typescript java c++ c# go ruby rust scala sql mysql postgres mongodb
aws azure gcp react nodejs kubernetes docker terraform linux git fastapi django flask spring angular
pytorch huggingface tensorflow nlp rag llm pandas spark etl kafka graphql redis cicd html css swift kotlin android
ios excel bachelor phd masters salesforce tableau powerbi snowflake databricks""".split())
HEADINGS = {
    "nice_to_haves": r"preferred(?: qualifications| skills| requirements)?|nice to haves?|bonus(?: points)?|desired|additional qualifications|ideally|a plus",
    "must_haves": r"(?:basic |minimum |required |key |eligibility |technical )?(?:qualifications|requirements|skills)|must haves?|skills required|what we require|you have|what you(?:'ll| will) bring|this might be a good fit for you if you|what you(?:'ll| will) need|what you bring|what we(?:'re| are) looking for|who you are|you might be a great fit if|we would love to meet you if",
    "responsibilities": r"(?:essential |other |key |job |your )?responsibilities(?: include)?|you will|what you'll work on|where you'll make an impact|im responsible for…|what you(?:'ll| will) do|duties|about the role|the role|your impact|day to day",
    "ignore": r"(?:our |employee )?benefits.*|(?:expected )?(?:compensation|salary|pay range|base pay|equal opportunity|apply for this job|indicates a required|this position is eligible|we are an equal|what you'll learn|about the company).*|what we offer|about us|perks|pay range|how to apply",
}


def extract(text, parsed=None):
    groups = {key: [] for key in HEADINGS}
    current = None
    title = ""
    fallback = []
    text = text[:200000].replace("’", "'")
    text = re.sub(r"(?i)(?<=[.!?]) +(?=(?:requirements|qualifications|responsibilities|preferred|role|skills|must have|bonus|nice to have):)", "\n", text)
    for raw in text.splitlines():
        line = raw.lstrip(" \t•*-#–").rstrip()
        if not line:
            continue
        for key, pattern in HEADINGS.items():
            match = re.match(rf"(?:{pattern})\s*(?:[:\-–]|$)", line, re.I)
            if match:
                current = key
                line = line[match.end():].strip()
                break
        if not line or current == "ignore" or line.startswith(("http", "{")):
            continue
        if not current and not title and len(line) < 100:
            title = line
        if current:
            groups[current].extend(part.strip()[:700] for part in re.split(r"[;•]|(?<=\.)\s+(?=[A-Z])", line) if part.strip())
        elif len(line) > 15:
            fallback.append(line[:700])
    if not title or title.casefold() in {"description", "the position", "job description"} or title.lower().startswith("about "):
        title = next((s.strip() for s in text.splitlines() if len(s) < 100 and
                      re.search(r"(?i)\b(engineer|developer|analyst|scientist|consultant|programmer)\b", s)), "")
    title = re.sub(r"(?i)^job application for ", "", title)
    company = ""
    if " at " in title:
        title, company = title.split(" at ", 1)
    if not company and title:
        header = [line.strip() for line in text.strip().splitlines() if line.strip()]
        if len(header) > 1 and header[0] == title and len(header[1]) < 60 and re.fullmatch(r"[\w&., -]+", header[1]) and not re.search(r"(?i)description|location|remote|hybrid|engineer|requirements|responsibilities|apply|posted|about|full.time", header[1]):
            company = header[1]
    result = parsed.model_copy(deep=True) if parsed else ParsedPosting(title=title, company=company)
    for key in ("must_haves", "responsibilities", "nice_to_haves"):
        if not getattr(result, key):
            setattr(result, key, list(dict.fromkeys(groups[key]))[:40])
    weak = not result.must_haves and not result.responsibilities
    if weak:
        concrete = [s for s in fallback if terms(s) & TECH or re.match(
            r"(?i)^(?:design|deliver|build|implement|collaborate|maintain|develop|lead|create|drive|own)\b", s)]
        result.responsibilities = concrete[:12]
    if not result.keywords:
        result.keywords = sorted(terms(" ".join(result.must_haves + result.responsibilities)) & TECH)
    return result, weak


@lru_cache(maxsize=4096)
def terms(text):
    text = text.casefold()
    for pattern, target in ALIASES.items():
        text = re.sub(rf"\b(?:{pattern})\b", target, text)
    words = re.findall(r"[a-z][a-z0-9]*(?:\+\+|#)?", text)
    return frozenset(w[:-1] if w.endswith("s") and not w.endswith(("ss", "js", "aws", "postgres", "css", "masters")) and len(w) > 3 else w
                     for w in words if w not in STOP and (len(w) > 1 or w == "c"))


def family(post):
    duties = terms(" ".join(post.responsibilities))
    requirements = terms(" ".join(post.must_haves))
    title = terms(post.title)
    def score(name):
        hints = terms(FAMILIES[name])
        value = 3 * len(duties & hints) + 2 * len(requirements & hints) + 5 * len((title - {"engineer"}) & hints)
        return value * .45 if name == "Software Engineer" else value
    return max(FAMILIES, key=score) if any(map(score, FAMILIES)) else "Software Engineer"


class Evidence(dict):
    """Keep the originating project or role alongside the searchable text."""
    def __init__(self):
        super().__init__()
        self.sources = {}


def evidence(model):
    data = model.model_dump(exclude={"summary_notes", "contact"})
    if "sections" in data:
        data["sections"] = [s for s in data["sections"] if s["type"] != "skills"]
    for section in data.get("sections", []):
        section.pop("title", None)
        if section["type"] == "projects":
            for item in section["items"]:
                item.pop("description", None)
    index = Evidence()
    for item in data.get("experiences", []) + data.get("projects", []):
        label = item.get("name") or item["company"]
        for bullet in item["bullets"]:
            index.sources[bullet["text"]] = label
            for tag in bullet.get("tags", []):
                for word in terms(tag):
                    index.setdefault(word, []).append(bullet["text"])
    for text in sorted(_evidence_strings(data), key=lambda line: line not in index.sources):
        for word in terms(text):
            if text not in index.setdefault(word, []):
                index[word].append(text)
    return index


def best(line, bank):
    wanted = terms(line)
    core = wanted & TECH
    if not wanted:
        return 0, ""
    if core:
        # Keep conjunctions. Only simple named alternatives are interchangeable.
        if re.search(r"\bor\b", line, re.I) and (not re.search(r"\band\b", line, re.I) or "and/or" in line.lower()):
            hits = core & bank.keys()
            core = {sorted(hits)[0]} if hits else core
        wanted = core
    hits = wanted & bank.keys()
    if not hits:
        return 0, ""
    excerpts = Counter(text for term in sorted(hits) for text in bank[term])
    excerpt, n = excerpts.most_common(1)[0]
    if core:
        score = 1 if core <= hits else min(.59, len(hits) / len(core))
        if n < len(hits):
            excerpt = " … ".join(dict.fromkeys(bank[word][0] for word in sorted(hits)))
    else:
        # General duties need corroborating terms in a single example.
        score = min(1, n / min(4, len(wanted)))
    return score, excerpt


SIGNALS = TECH | set("""numpy sklearn classifier training regression validation classification model
feature dataset extraction retrieval embedding prompt agentic ai test testing ci deployment
docker api rest openapi pytest vitest automation caching security authorization algorithm
architecture prototype sponsor stakeholder requirement analysis reporting queue transaction
web interface backend frontend fullstack integration accessibility simulation""".split())


def compare(post, weak, profile_bank, doc, name):
    rows = []
    total = weight = 0
    supported = 0
    resume_bank = evidence(doc)
    for label, lines, importance in (("Required", post.must_haves, 45),
                                     ("Responsibility", post.responsibilities, 35),
                                     ("Preferred", post.nice_to_haves, 15)):
        scores = []
        # Distinct technologies and methods matter even when one long requirement
        # lists several alternatives or mixes supported and unfamiliar tools.
        concepts = set()
        for line in lines:
            if not terms(line):
                continue
            concepts.update(terms(line) & profile_bank.keys() & SIGNALS)
            p, source = best(line, profile_bank)
            r, shown = best(line, resume_bank)
            uncertain = re.search(r"\d+\+?\s*(?:years?|yrs?)|clearance|citizen|sponsor|authorization|on[- ]site|relocat|graduat(?:ing|ion) (?:in|by)", line, re.I)
            if re.search(r"\bor\b", line, re.I) and terms(line) & TECH:
                # Two different alternatives must not combine into a confirmed match.
                uncertain = uncertain or not (terms(line) & TECH & profile_bank.keys() & resume_bank.keys()) and bool(shown)
            status = "Review"
            if not uncertain:
                if p >= .6 and r >= .6:
                    status = "Covered"
                elif p >= .6 and r < .35:
                    status = "Omitted"
                elif not p and not r and terms(line) & TECH:
                    status = "Profile gap"
            # Score the fraction of evidence the profile actually offers that
            # this resume shows. Keep eligibility gaps visible separately.
            if p >= .6 and not uncertain:
                supported += 1
                scores.append(1 if status == "Covered" else min(.59, r))
            row = dict(category=label, requirement=line, profile=source, resume=shown, status=status)
            if status == "Omitted":
                # Require an actual accomplishment for a recommendation to spend.
                origin = getattr(profile_bank, "sources", {})
                proof = [part for part in source.split(" … ") if part in origin]
                if proof and all(part in origin for part in source.split(" … ")):
                    row["source"] = " / ".join(dict.fromkeys(origin[part] for part in proof))
            rows.append(row)
        if scores or concepts:
            coverage = sum(scores) / len(scores) if scores else 0
            if concepts:
                evidence_share = len(concepts & resume_bank.keys()) / len(concepts)
                coverage = (coverage + evidence_share) / 2 if scores else evidence_share
            total += importance * coverage
            weight += importance
    title = terms(post.title)
    if title:
        total += 5 * len(title & terms(name)) / len(title)
        weight += 5
    score = round(100 * total / weight) if supported or weight > 5 else None
    omitted = [r["requirement"] for r in rows if r["status"] == "Omitted" and r["category"] != "Preferred"]
    reasons = []
    for row in rows:
        if not row.get("source") or row["category"] == "Preferred":
            continue
        need = terms(row["requirement"])
        missing = (need & SIGNALS & profile_bank.keys()) - resume_bank.keys()
        if not missing:
            continue
        # Require a concrete contribution that addresses a missing skill.
        # A project stack inventory alone cannot justify a paid rewrite.
        proof = next((line for line in row["profile"].split(" … ")
                      if len(line) <= 400 and terms(line) & missing
                      and not re.match(r"(?i)^(the project|the AWS|oddyssey includes|during the live)", line)), None)
        if proof and (missing & TECH or len(need & terms(proof)) >= 3):
            reasons.append(dict(row, profile=proof, source=profile_bank.sources[proof]))
    uncertain = [row for row in rows if row["category"] == "Required" and row["status"] in ("Profile gap", "Review")]
    def material(row):
        line = row["requirement"]
        if row["status"] == "Profile gap":
            return True
        if re.search(r"(?i)clearance|citizen|sponsor|authorization|relocat|on[- ]site|(?:^|\s)[1-9]\d*\+?\s+years?", line):
            return True
        if re.search(r"(?i)\b0\s*[-–]\s*\d+\s+years?", line):
            return False
        tools = terms(line) & TECH
        if tools and not tools & profile_bank.keys():
            return True
        return bool(re.search(r"(?i)\b(required|must|minimum|mandatory|proficiency|foundational understanding)\b", line)
                    and not row["resume"])
    blockers = [row for row in uncertain if material(row)]
    if weak or not post.must_haves and not post.responsibilities:
        verdict = "Insufficient information"
        reason = "Paste the full responsibilities and requirements to compare this role."
    elif blockers:
        verdict = "Review qualifications"
        reason = "A rewrite cannot resolve this requirement. Check eligibility first. " + blockers[0]["requirement"]
    elif reasons and (any(r["category"] == "Required" for r in reasons) or (score or 0) < 85):
        verdict = "Tailoring could help"
        reason = "Relevant work missing from this resume — " + reasons[0]["source"] + " · " + reasons[0]["profile"][:320]
    elif supported >= 2 and (score or 0) >= 70 and not reasons:
        verdict = "Ready to apply"
        reason = "The resume covers the strongest supported requirements. A rewrite would add little."
        if uncertain:
            reason += " Check the items marked Review before applying."
    else:
        verdict = "Review qualifications"
        reason = "There is little evidence that a rewrite would help. Review the comparison before applying."
        if uncertain:
            reason += " Check " + uncertain[0]["requirement"]
    # Older MCP clients display advice directly.
    advice = {"Ready to apply": "Reuse existing resume",
              "Review qualifications": "Check profile gaps before spending",
              "Insufficient information": "Review posting — insufficient qualification or responsibility detail",
              "Tailoring could help": "Consider generating to show omitted evidence"}[verdict]
    return dict(score=score, advice=advice, verdict=verdict, reason=reason, rows=rows,
                omitted=omitted, improvements=reasons)


def recurring(posts):
    counts = Counter()
    for post in posts:
        counts.update(terms(" ".join(post.must_haves or post.responsibilities)))
    return sorted(((w, n) for w, n in counts.items() if n >= 2), key=lambda pair: (-pair[1], pair[0]))[:12]
