"""Eval harness: ScaleDown sd_extract vs the Haiku baseline for market.py's JobRequirements extraction.

  SCALEDOWN_API_KEY=... uv run python scaledown-eval/run_eval.py --prompt scaledown-eval/prompt_v1.json [--limit N]
      [--ids a,b | --ids file.txt] [--concurrency 6] [--json-out out.json] [--compare-tags v1]

Primary metric (the user's criterion): skill-set F1 vs baseline after resumectl's own canonical() normalisation,
because the skill list is what feeds the market profile and the match meter. Also: must-flag agreement on matched
skills, min_years / degree balanced accuracy (real-valued rows vs null rows), token-F1 for signals/responsibilities.
"""
from __future__ import annotations
import argparse, json, os, re, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from resumectl.jobs.market import canonical  # same normaliser the app uses

HERE = Path(__file__).parent
BASE = os.environ.get("SCALEDOWN_BASE_URL", "https://api.scaledown.ai").rstrip("/")

try:
    import httpx
    def post(path, body, key, timeout=90):
        r = httpx.post(BASE + path, json=body, headers={"x-api-key": key}, timeout=timeout)
        return r.status_code, r.text
except ImportError:  # stdlib fallback
    import urllib.request, urllib.error
    def post(path, body, key, timeout=90):
        req = urllib.request.Request(BASE + path, json.dumps(body).encode(), {"x-api-key": key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()


def call(sample, prompt, key, tries=5):
    msgs = ([{"role": "system", "content": prompt["system"]}] if prompt.get("system") else []) + \
           [{"role": "user", "content": sample["input_text"]}]
    body = {"model": "extract", "messages": msgs, "entities": prompt["entities"]}
    body.update(prompt.get("params", {}))
    for i in range(tries):
        code, text = post("/v1/chat/completions", body, key)
        if code == 200:
            return json.loads(json.loads(text)["choices"][0]["message"]["content"])
        if code in (429, 502, 503):
            time.sleep(min(30, 2 ** i) + 0.3 * i)
            continue
        raise RuntimeError(f"HTTP {code}: {text[:300]}")
    raise RuntimeError("retries exhausted")


DEGREE = [("phd", r"ph\.?d|doctor"), ("master", r"master|m\.?s\.?\b|msc"), ("bachelor", r"bachelor|b\.?s\.?\b|b\.?a\.?\b|bsc|undergrad|4-year"),
          ("none", r"no degree|not required|or equivalent experience")]


def to_requirements(parsed, prompt):
    """Map extracted spans onto the app's JobRequirements shape."""
    by = {}
    for e in parsed.get("entities", []):
        by.setdefault(e["type"], []).append(e["text"].strip())
    m = prompt.get("type_map", {})
    g = lambda k: by.get(m.get(k, k), [])
    skills = [{"name": s, "must": True} for s in g("required skill")] + [{"name": s, "must": False} for s in g("preferred skill")]
    yrs = [int(x) for t in g("years of experience") for x in re.findall(r"\d+", t) if int(x) < 30]
    deg = None
    for t in g("degree"):
        for name, rx in DEGREE:
            if re.search(rx, t, re.I):
                deg = name if deg is None else deg  # first match wins; "none" only if nothing stronger
                break
    return {"skills": skills, "min_years": min(yrs) if yrs else None, "degree": deg, "domains": g("domain")[:3],
            "proof_signals": g("proof signal")[:5], "responsibilities": g("responsibility")[:5]}


def cset(skills):
    out = {}
    for s in skills:
        c = canonical(s["name"]).lower().strip()
        if c and (c not in out or s["must"]):
            out[c] = s["must"]
    return out


def toks(xs):
    return set(w for x in xs for w in re.findall(r"[a-z0-9]+", x.lower()) if len(w) > 2)


def f1(p, g):
    if not p and not g:
        return 1.0
    tp = len(p & g)
    return 0.0 if not tp else 2 * tp / (len(p) + len(g))


def _forms(c):
    """A skill name plus its acronym in parentheses / before parentheses, e.g. 'azure kubernetes service (aks)'."""
    out = {c}
    m = re.match(r"^(.*?)\s*\((.*?)\)\s*$", c)
    if m:
        out |= {m.group(1).strip(), m.group(2).strip()}
    out |= {x.strip() for x in re.split(r"\s*/\s*", c) if len(c.split("/")) == 2}
    return {x for x in out if x}


def loose_same(a, b):
    fa, fb = _forms(a), _forms(b)
    if fa & fb:
        return True
    ta, tb = set(re.findall(r"[a-z0-9+#.]+", a)), set(re.findall(r"[a-z0-9+#.]+", b))
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return bool(small) and small <= big and len(small) >= 1 and (len(small) >= 2 or len(big) <= 3)


def loose_f1(P, G):
    used, tp = set(), 0
    for p in P:
        g = next((g for g in G if g not in used and loose_same(p, g)), None)
        if g is not None:
            used.add(g); tp += 1
    if not P and not G:
        return 1.0, 1.0, 1.0
    prec = tp / len(P) if P else 0.0; rec = tp / len(G) if G else 1.0
    return (2 * prec * rec / (prec + rec) if prec + rec else 0.0), prec, rec


def _forms(c):
    """A skill name plus its acronym in parentheses / before parentheses, e.g. 'azure kubernetes service (aks)'."""
    out = {c}
    m = re.match(r"^(.*?)\s*\((.*?)\)\s*$", c)
    if m:
        out |= {m.group(1).strip(), m.group(2).strip()}
    if c.count("/") == 1:
        out |= {x.strip() for x in c.split("/")}
    return {x for x in out if x}


def loose_same(a, b):
    if _forms(a) & _forms(b):
        return True
    ta, tb = set(re.findall(r"[a-z0-9+#.]+", a)), set(re.findall(r"[a-z0-9+#.]+", b))
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return bool(small) and small <= big and (len(small) >= 2 or len(big) <= 3)


def loose_f1(P, G):
    used, tp = set(), 0
    for p in P:
        g = next((g for g in G if g not in used and loose_same(p, g)), None)
        if g is not None:
            used.add(g); tp += 1
    if not P and not G:
        return 1.0, 1.0, 1.0
    prec = tp / len(P) if P else 0.0; rec = tp / len(G) if G else 1.0
    return (2 * prec * rec / (prec + rec) if prec + rec else 0.0), prec, rec


def score(pred, base):
    P, G = cset(pred["skills"]), cset(base["skills"])
    lf1, lp, lr = loose_f1(list(P), list(G))
    lf1, lp, lr = loose_f1(list(P), list(G))
    tp = set(P) & set(G)
    must_agree = sum(P[k] == G[k] for k in tp) / len(tp) if tp else None
    return {"skill_p": len(tp) / len(P) if P else (1.0 if not G else 0.0), "skill_r": len(tp) / len(G) if G else 1.0,
            "skill_f1": f1(set(P), set(G)), "loose_f1": lf1, "loose_p": lp, "loose_r": lr, "n_pred": len(P), "n_base": len(G), "must_agree": must_agree,
            "years_ok": pred["min_years"] == base["min_years"], "years_real": base["min_years"] is not None,
            "degree_ok": (pred["degree"] or None) == (base["degree"] if base["degree"] != "none" else None) or pred["degree"] == base["degree"],
            "degree_real": base["degree"] not in (None, "none"),
            "signals_f1": f1(toks(pred["proof_signals"]), toks(base["proof_signals"])),
            "resp_f1": f1(toks(pred["responsibilities"]), toks(base["responsibilities"])),
            "missed": sorted(set(G) - set(P))[:12], "extra": sorted(set(P) - set(G))[:12]}


def balanced(rows, ok, real):
    a = [r[ok] for r in rows if r[real]]; b = [r[ok] for r in rows if not r[real]]
    acc = lambda x: sum(x) / len(x) if x else None
    parts = [v for v in (acc(a), acc(b)) if v is not None]
    return {"real": acc(a), "empty": acc(b), "balanced": sum(parts) / len(parts) if parts else None, "n_real": len(a), "n_empty": len(b)}


def run_pipeline(sample):
    """--prompt pipeline: the multi-call ScaleDown pipeline the app uses (jobs/sd_requirements.py)."""
    from resumectl.jobs.sd_requirements import requirements_sd
    head, _, desc = sample["input_text"].partition("\n\n")
    title = head.split("\n")[0].removeprefix("Title: "); company = head.split("\n")[1].removeprefix("Company: ") if "\n" in head else ""
    return requirements_sd(title, company, desc, workers=4).model_dump()


def in_text_recall(pred, base, text):
    """Recall only over baseline skills that literally appear in the posting (the ones an extractor can copy)."""
    from resumectl.jobs.market import _skill_rx
    G = [c for c in cset(base["skills"]) if _skill_rx(canonical(c)).search(text)]
    if not G:
        return None
    P = list(cset(pred["skills"]))
    return sum(any(loose_same(p, g) for p in P) for g in G) / len(G)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", required=True); ap.add_argument("--limit", type=int); ap.add_argument("--ids")
    ap.add_argument("--concurrency", type=int, default=6); ap.add_argument("--json-out"); ap.add_argument("--compare-tags", default="")
    a = ap.parse_args()
    key = os.environ.get("SCALEDOWN_API_KEY") or sys.exit("SCALEDOWN_API_KEY is not set (export it; it is never written to disk)")
    prompt = {} if a.prompt == "pipeline" else json.loads(Path(a.prompt).read_text())
    S = [json.loads(l) for l in (HERE / "samples.jsonl").read_text().splitlines()]
    subset = None
    if a.ids:
        ids = Path(a.ids).read_text().split() if Path(a.ids).exists() else a.ids.split(",")
        S = [s for s in S if s["id"] in set(ids)]; subset = {"ids": a.ids, "n": len(S)}
    if a.limit:
        S = S[: a.limit]; subset = {"limit": a.limit, "n": len(S)}
    rows, errors, tokens = [], [], 0
    with ThreadPoolExecutor(a.concurrency) as pool:
        futs = {(pool.submit(run_pipeline, s) if a.prompt == "pipeline" else pool.submit(call, s, prompt, key)): s for s in S}
        for f in as_completed(futs):
            s = futs[f]
            try:
                parsed = f.result()
                if a.prompt == "pipeline":
                    pred = parsed
                else:
                    tokens += parsed.get("input_tokens") or 0; pred = to_requirements(parsed, prompt)
                r = score(pred, s["baseline_output"]); r["intext_recall"] = in_text_recall(pred, s["baseline_output"], s["input_text"])
                r.update(id=s["id"], track=s["track"], pred=pred); rows.append(r)
                print(f"  {s['id'][:50]:50s} skill F1 {r['skill_f1']:.2f} loose {r['loose_f1']:.2f} loose {r['loose_f1']:.2f}  years {'ok' if r['years_ok'] else 'x'}  degree {'ok' if r['degree_ok'] else 'x'}", flush=True)
            except Exception as e:
                errors.append({"id": s["id"], "error": str(e)}); print(f"  {s['id'][:50]:50s} ERROR {e}", flush=True)
    mean = lambda k: sum(r[k] for r in rows if r[k] is not None) / max(1, sum(r[k] is not None for r in rows))
    m = {"tag": a.compare_tags, "prompt": a.prompt, "n": len(rows), "errors": errors, "subset": subset, "input_tokens": tokens,
         "skill_f1": mean("skill_f1"), "loose_f1": mean("loose_f1"), "intext_recall": mean("intext_recall"), "loose_precision": mean("loose_p"), "loose_recall": mean("loose_r"),
         "skills_per_job_pred": mean("n_pred"), "skills_per_job_base": mean("n_base"), "zero_skill_jobs": sum(r["n_pred"] == 0 for r in rows), "skill_precision": mean("skill_p"), "skill_recall": mean("skill_r"), "must_agreement": mean("must_agree"),
         "min_years": balanced(rows, "years_ok", "years_real"), "degree": balanced(rows, "degree_ok", "degree_real"),
         "signals_token_f1": mean("signals_f1"), "responsibilities_token_f1": mean("resp_f1"),
         "per_track_skill_f1": {t: sum(r["loose_f1"] for r in rows if r["track"] == t) / sum(r["track"] == t for r in rows) for t in sorted({r["track"] for r in rows})},
         "rows": rows}
    print(f"\n[{a.compare_tags or a.prompt}] n={len(rows)} errors={len(errors)}{' SUBSET ' + json.dumps(subset) if subset else ''}")
    print(f"  skill F1 {m['skill_f1']:.3f}  (P {m['skill_precision']:.3f} / R {m['skill_recall']:.3f})  must-flag agreement {m['must_agreement']:.3f}")
    print(f"  loose skill F1 {m['loose_f1']:.3f}  (P {m['loose_precision']:.3f} / R {m['loose_recall']:.3f})  skills/job {m['skills_per_job_pred']:.1f} vs baseline {m['skills_per_job_base']:.1f}  zero-skill jobs {m['zero_skill_jobs']}  in-text recall {m['intext_recall']:.3f}")
    print(f"  loose skill F1 {m['loose_f1']:.3f}  (P {m['loose_precision']:.3f} / R {m['loose_recall']:.3f})  skills/job {m['skills_per_job_pred']:.1f} vs baseline {m['skills_per_job_base']:.1f}  zero-skill jobs {m['zero_skill_jobs']}  in-text recall {m['intext_recall']:.3f}")
    for k in ("min_years", "degree"):
        v = m[k]; print(f"  {k}: balanced {v['balanced']:.3f}  real {v['real']} (n={v['n_real']})  empty {v['empty']} (n={v['n_empty']})")
    print(f"  signals token-F1 {m['signals_token_f1']:.3f}  responsibilities token-F1 {m['responsibilities_token_f1']:.3f}  input tokens {tokens}")
    if a.json_out:
        Path(a.json_out).write_text(json.dumps(m, indent=1))


if __name__ == "__main__":
    main()
