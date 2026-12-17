"""Calibrate the ScaleDown fit formula (jobs/sd_fit.py) against Haiku's fit scores. Local only, no API calls.

Uses jobs that have both a Haiku fit score and stored requirements. 80/20 split: weights fit on train, all numbers
reported on the held-out 20%. Prints the weights to paste into sd_fit.WEIGHTS.

  uv run python scaledown-eval/calibrate_fit.py
"""
import json, random, sqlite3, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from resumectl.jobs.market import profile_corpus
from resumectl.jobs.schemas import JobRequirements
from resumectl.jobs.sd_fit import WEIGHTS, candidate_degree, candidate_years, features, score_from
from resumectl.storage import load_profile

prof = load_profile("data/profile.yaml"); corpus = profile_corpus(prof)
cy, cd = candidate_years(prof), candidate_degree(prof)
db = sqlite3.connect("data/jobs.db"); db.row_factory = sqlite3.Row
rows = db.execute("""SELECT j.key, j.title, j.fit_score, j.fit_json, r.json FROM jobs j JOIN job_requirements r ON r.job_key=j.key
                     WHERE j.fit_score IS NOT NULL AND j.fit_json IS NOT NULL""").fetchall()
data = []
for r in rows:
    fj = json.loads(r["fit_json"])
    if fj.get("dealbreakers"):          # blocks are handled by the pre-check, not the formula
        continue
    f = features(r["title"], JobRequirements.model_validate_json(r["json"]), corpus, cy, cd)
    data.append((f, r["fit_score"], r["key"]))
random.seed(5); random.shuffle(data)
cut = int(len(data) * 0.8); train, test = data[:cut], data[cut:]
keys = list(WEIGHTS)

try:
    import numpy as np
    X = np.array([[f.vector()[k] for k in keys] for f, _, _ in train]); y = np.array([s for _, s, _ in train], float)
    w = np.linalg.lstsq(X, y, rcond=None)[0]
    fitted = {k: round(float(v), 2) for k, v in zip(keys, w)}
except ImportError:
    fitted = dict(WEIGHTS)


def spearman(a, b):
    ra = {i: r for r, i in enumerate(sorted(range(len(a)), key=lambda i: a[i]))}
    rb = {i: r for r, i in enumerate(sorted(range(len(b)), key=lambda i: b[i]))}
    n = len(a); d2 = sum((ra[i] - rb[i]) ** 2 for i in range(n))
    return 1 - 6 * d2 / (n * (n * n - 1))


def report(name, weights):
    p = [score_from(f, weights) for f, _, _ in test]; h = [s for _, s, _ in test]
    mae = sum(abs(a - b) for a, b in zip(p, h)) / len(p)
    out = {"name": name, "n_test": len(p), "spearman": round(spearman(p, h), 3), "mae": round(mae, 1)}
    for t in (40, 55, 85):   # min_fit, tailor_min_fit, premium_max_fit+1
        agree = sum((a >= t) == (b >= t) for a, b in zip(p, h)) / len(p)
        tp = sum(a >= t and b >= t for a, b in zip(p, h)); fp = sum(a >= t and b < t for a, b in zip(p, h))
        fn = sum(a < t and b >= t for a, b in zip(p, h))
        out[f"@{t}"] = {"agree": round(agree, 3), "precision": round(tp / (tp + fp), 3) if tp + fp else None,
                        "recall": round(tp / (tp + fn), 3) if tp + fn else None}
    print(json.dumps(out))
    return out


print(f"{len(data)} jobs (train {len(train)}, held-out {len(test)}); candidate years {cy}, degree rank {cd}")
print("Haiku score distribution (held-out):", sorted(s for _, s, _ in test)[::max(1, len(test) // 12)])
report("hand weights", WEIGHTS)
r = report("fitted weights", fitted)
print("WEIGHTS =", json.dumps(fitted))
Path("scaledown-eval/metrics_fit_calibration.json").write_text(json.dumps({"fitted": fitted, "report": r}, indent=1))
