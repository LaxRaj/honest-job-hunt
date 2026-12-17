"""Try ScaleDown's Decisions `score` question as the fit judge, on the calibration's held-out jobs."""
import json, random, sqlite3, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from resumectl.agents import scaledown as sd
from resumectl.jobs.market import profile_corpus
from resumectl.jobs.schemas import JobRequirements
from resumectl.jobs.sd_fit import candidate_years, candidate_summary
from resumectl.storage import load_profile

prof = load_profile("data/profile.yaml"); cand = candidate_summary(prof)
db = sqlite3.connect("data/jobs.db"); db.row_factory = sqlite3.Row
rows = [r for r in db.execute("""SELECT j.key, j.title, j.company_name, j.fit_score, j.fit_json, r.json FROM jobs j
        JOIN job_requirements r ON r.job_key=j.key WHERE j.fit_score IS NOT NULL AND j.fit_json IS NOT NULL""")
        if not json.loads(r["fit_json"]).get("dealbreakers")]
random.seed(5); random.shuffle(rows); test = rows if (len(sys.argv) > 1 and sys.argv[1] == "all") else rows[int(len(rows) * 0.8):]
LEVELS = ["Very unlikely: the role needs much more experience or different skills than the candidate has",
          "Unlikely: several important requirements are missing",
          "Possible: matches some core requirements, gaps elsewhere",
          "Likely: matches most core requirements at the right level",
          "Very likely: an excellent match for the role and level"]


def one(r):
    req = JobRequirements.model_validate_json(r["json"])
    must = ", ".join(s.name for s in req.skills if s.must)[:700]; nice = ", ".join(s.name for s in req.skills if not s.must)[:300]
    state = (f"CANDIDATE: {cand}\n\nJOB: {r['title']} at {r['company_name']}. Requires: {must}. "
             f"Nice to have: {nice}. Years required: {req.min_years or 'not stated'}. Degree: {req.degree or 'not stated'}.")
    a = sd.decide(state, {"fit": {"type": "score", "criteria": LEVELS,
                                  "instructions": "How likely is this candidate to get a first-round interview for this job?"}},
                  purpose="fit: judge")
    return r, float((a.get("fit") or {}).get("score") or 0.0)


with ThreadPoolExecutor(3) as p:
    out = list(p.map(one, test))
h = [r["fit_score"] for r, _ in out]; s = [x for _, x in out]
def spearman(a, b):
    ra = {i: k for k, i in enumerate(sorted(range(len(a)), key=lambda i: a[i]))}; rb = {i: k for k, i in enumerate(sorted(range(len(b)), key=lambda i: b[i]))}
    n = len(a); return 1 - 6 * sum((ra[i] - rb[i]) ** 2 for i in range(n)) / (n * (n * n - 1))
print("n", len(out), "spearman", round(spearman(s, h), 3))
print("score range", round(min(s), 2), round(max(s), 2))
Path("scaledown-eval/metrics_fit_judge_all.json").write_text(json.dumps([{"key": r["key"], "haiku": r["fit_score"], "sd": x} for r, x in out]))
