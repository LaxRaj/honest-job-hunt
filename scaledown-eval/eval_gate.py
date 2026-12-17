"""Fit pre-check eval: ScaleDown gate vs Haiku's verified dealbreakers (sponsorship / citizenship / clearance).

  uv run python scaledown-eval/eval_gate.py [--n-pos 40 --n-neg 60] [--json-out f]

Positive = Haiku kept a verified sponsorship/citizenship/clearance dealbreaker (with a quote found in the JD).
Negative = Haiku scored the job with no such dealbreaker. Candidate needs sponsorship (the user's real setting).
Bar: skip precision >= 0.98 (a wrongly skipped job is a lost application); recall = Haiku calls saved on true blocks.
"""
import argparse, json, random, re, sqlite3, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from resumectl.jobs.sd_gate import prescreen
from resumectl.jobs.schemas import JobPosting, Preferences

EXPL = re.compile(r"sponsor|visa|citizen|green card|permanent resident|u\.?s\.? person|clearance|authoriz|eligible to work|right to work", re.I)
KIND = re.compile(r"sponsor|visa|citizen|green card|permanent resident|u\.?s\.? person|clearance", re.I)

ap = argparse.ArgumentParser(); ap.add_argument("--n-pos", type=int, default=40); ap.add_argument("--n-neg", type=int, default=60)
ap.add_argument("--json-out"); ap.add_argument("--concurrency", type=int, default=2)
a = ap.parse_args()
db = sqlite3.connect("data/jobs.db"); db.row_factory = sqlite3.Row
pos, neg = [], []
for r in db.execute("SELECT * FROM jobs WHERE fit_json IS NOT NULL AND length(description) > 400"):
    f = json.loads(r["fit_json"])
    d = f.get("dealbreakers", [])
    explicit = any(KIND.search(x) for x in d) and any(EXPL.search(q) for q in f.get("dealbreaker_quotes", []))
    if explicit:
        pos.append(r)            # Haiku's block AND a quote that says it (quote-less blocks are not ground truth)
    elif not any(KIND.search(x) for x in d):
        neg.append(r)
random.seed(11); S = random.sample(pos, min(a.n_pos, len(pos))) + random.sample(neg, min(a.n_neg, len(neg)))
prefs = Preferences(needs_sponsorship=True)


def one(r):
    job = JobPosting(ats=r["ats"], company_token=r["company_token"], company_name=r["company_name"], job_id=r["job_id"],
                     title=r["title"], url=r["url"], apply_url=r["apply_url"], location=r["location"] or "",
                     description_text=r["description"])
    t = time.time()
    try:
        g = prescreen(job, prefs)
        return r, g, None, time.time() - t
    except Exception as e:
        return r, None, str(e), time.time() - t


rows = []
with ThreadPoolExecutor(a.concurrency) as pool:
    for r, g, err, dt in pool.map(one, S):
        truth = r in pos
        skip = bool(g and g.skip_reason)
        rows.append({"key": r["key"], "truth": truth, "skip": skip, "err": err, "probs": g.probs if g else None,
                     "quote": g.quotes[0] if g and g.quotes else None,
                     "haiku": [x for x in json.loads(r["fit_json"]).get("dealbreakers", []) if KIND.search(x)]})
        print(f"  {'POS' if truth else 'neg'} {'SKIP' if skip else 'pass'} {dt:5.1f}s {r['company_name'][:20]:20s} "
              f"{(g.quotes[0][:70] if g and g.quotes else err or '')}", flush=True)
tp = sum(r["truth"] and r["skip"] for r in rows); fp = sum((not r["truth"]) and r["skip"] for r in rows)
fn = sum(r["truth"] and not r["skip"] for r in rows); errs = sum(bool(r["err"]) for r in rows)
m = {"n": len(rows), "errors": errs, "tp": tp, "fp": fp, "fn": fn,
     "skip_precision": tp / (tp + fp) if tp + fp else None, "recall": tp / (tp + fn) if tp + fn else None,
     "haiku_calls_saved_share": (tp + fp) / len(rows), "rows": rows}
print(f"\nskip precision {m['skip_precision']}  recall {m['recall']}  (tp {tp}, fp {fp}, fn {fn}, errors {errs})")
for r in rows:
    if r["skip"] and not r["truth"]:
        print("  FALSE SKIP:", r["key"], r["quote"])
if a.json_out:
    Path(a.json_out).write_text(json.dumps(m, indent=1, default=str))
