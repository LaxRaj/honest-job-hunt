"""Blend: ScaleDown judge score + literal-evidence features -> Haiku fit score. Same 80/20 split as calibrate_fit."""
import json, random, sqlite3, sys
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from resumectl.jobs.market import profile_corpus
from resumectl.jobs.schemas import JobRequirements
from resumectl.jobs.sd_fit import WEIGHTS, candidate_degree, candidate_years, features
from resumectl.storage import load_profile

prof = load_profile("data/profile.yaml"); corpus = profile_corpus(prof); cy, cd = candidate_years(prof), candidate_degree(prof)
judge = {x["key"]: x["sd"] for x in json.load(open("scaledown-eval/metrics_fit_judge_all.json"))}
db = sqlite3.connect("data/jobs.db"); db.row_factory = sqlite3.Row
rows = [r for r in db.execute("""SELECT j.key, j.title, j.fit_score, j.fit_json, r.json FROM jobs j JOIN job_requirements r ON r.job_key=j.key
        WHERE j.fit_score IS NOT NULL AND j.fit_json IS NOT NULL""") if not json.loads(r["fit_json"]).get("dealbreakers")]
random.seed(5); random.shuffle(rows); cut = int(len(rows) * 0.8)
keys = [k for k in WEIGHTS] + ["judge"]
def vec(r):
    v = features(r["title"], JobRequirements.model_validate_json(r["json"]), corpus, cy, cd).vector(); v["judge"] = judge[r["key"]]; return [v[k] for k in keys]
X = np.array([vec(r) for r in rows]); y = np.array([r["fit_score"] for r in rows], float)
Xtr, ytr, Xte, yte = X[:cut], y[:cut], X[cut:], y[cut:]
def spearman(a, b):
    ra = np.argsort(np.argsort(a)); rb = np.argsort(np.argsort(b)); n = len(a); return 1 - 6 * ((ra - rb) ** 2).sum() / (n * (n * n - 1))
def report(name, p):
    p = np.clip(np.round(p), 0, 100); out = {"name": name, "spearman": round(float(spearman(p, yte)), 3), "mae": round(float(np.abs(p - yte).mean()), 1)}
    for t in (40, 55):
        tp = int(((p >= t) & (yte >= t)).sum()); fp = int(((p >= t) & (yte < t)).sum()); fn = int(((p < t) & (yte >= t)).sum())
        out[f"@{t}"] = {"agree": round(float(((p >= t) == (yte >= t)).mean()), 3), "precision": round(tp / (tp + fp), 3) if tp + fp else None,
                        "recall": round(tp / (tp + fn), 3) if tp + fn else None}
    print(json.dumps(out)); return out
report("constant (mean)", np.full(len(yte), ytr.mean()))
# judge alone, linear
A = np.c_[np.ones(cut), Xtr[:, -1]]; wj = np.linalg.lstsq(A, ytr, rcond=None)[0]
report("judge only", wj[0] + wj[1] * Xte[:, -1])
w = np.linalg.lstsq(Xtr, ytr, rcond=None)[0]
r = report("judge + features", Xte @ w)
fitted = {k: round(float(v), 2) for k, v in zip(keys, w)}
print("BLEND_WEIGHTS =", json.dumps(fitted))
Path("scaledown-eval/metrics_fit_blend.json").write_text(json.dumps({"weights": fitted, "report": r, "judge_only": [float(x) for x in wj]}, indent=1))
