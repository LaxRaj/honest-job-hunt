"""Build samples.jsonl from jobs already extracted by Haiku (the baseline). Local only."""
import json, random, sqlite3, sys
from pathlib import Path
n = int(sys.argv[1]) if len(sys.argv) > 1 else 60
db = sqlite3.connect("data/jobs.db"); db.row_factory = sqlite3.Row
rows = db.execute("""SELECT j.key, j.track, j.title, j.company_name, j.description, r.json FROM job_requirements r
                     JOIN jobs j ON j.key = r.job_key WHERE length(j.description) > 400""").fetchall()
by = {}
for r in rows: by.setdefault(r["track"] or "?", []).append(r)
random.seed(7); out = []
while len(out) < n and any(by.values()):          # round-robin across tracks
    for t in sorted(by):
        if by[t] and len(out) < n:
            out.append(by[t].pop(random.randrange(len(by[t]))))
with open("scaledown-eval/samples.jsonl", "w") as f:
    for r in out:
        text = f"Title: {r['title']}\nCompany: {r['company_name']}\n\n{r['description'][:7000]}"
        f.write(json.dumps({"id": r["key"], "track": r["track"], "input_text": text,
                            "baseline_output": json.loads(r["json"]), "synthetic": False}) + "\n")
print(len(out), "samples from", len(rows), "extracted jobs;", {t: sum(1 for r in out if r['track']==t) for t in by})
