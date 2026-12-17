"""Form-topic routing eval.

Known set: real form questions your regex rules already recognise (ground truth = the regex topic) -> agreement.
Unknown set: real questions no rule recognises (data/unanswered_questions.yaml) -> what ScaleDown would route,
printed for a human check (a wrong route is caught by the rule's own checks, but it should still be rare).

  uv run python scaledown-eval/eval_topics.py [--json-out f]
"""
import argparse, json, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from resumectl.jobs import sd_forms, topics
from resumectl.jobs.schemas import FormField

ap = argparse.ArgumentParser(); ap.add_argument("--json-out"); a = ap.parse_args()
u = yaml.safe_load(open("data/unanswered_questions.yaml")) or {}
labels = [(v.get("label") or k, [("Yes" if o is True else "No" if o is False else str(o)) for o in (v.get("options") or [])]) for k, v in u.items()]
# known: synthetic-free — topic examples written as real forms ask them (from the user's own logs where possible)
KNOWN = [
    ("What is your current street address?", "address"), ("Which city and state do you currently reside in?", "residence"),
    ("What are your salary expectations for this role?", "compensation"), ("How would you rate your English proficiency?", "english"),
    ("Do you speak Spanish fluently?", "language"), ("What was your undergraduate GPA?", "gpa"),
    ("Have you previously worked for this company?", "worked_here"), ("Were you referred by a current employee?", "referred"),
    ("Do you have any relatives employed by our company?", "relatives"), ("Are you subject to a non-compete agreement?", "non_compete"),
    ("Have you ever been convicted of a felony?", "felony"), ("Are you at least 18 years of age?", "over_18"),
    ("Are you able to work on-site in our San Francisco office 3 days per week?", "onsite"),
    ("Are you available to work full-time?", "full_time"), ("Can you perform the essential functions of this job with or without accommodation?", "essential_functions"),
    ("Are you able to work during US Pacific business hours?", "us_hours"), ("Are you willing to travel occasionally for work?", "travel"),
    ("Have you ever been terminated from a job?", "terminated"),
]
known = [(q, t) for q, t in KNOWN] + [(l, topics.topic_for(l).id) for l, _ in labels if topics.topic_for(l)]
unknown = [(l, o) for l, o in labels if not topics.topic_for(l)]


def route(q, opts=()):
    try:
        return sd_forms.route_topic(FormField(key="k", label=q, kind="text", options=list(opts)))
    except Exception as e:
        return f"ERR {e}"


with ThreadPoolExecutor(2) as pool:
    kres = list(pool.map(lambda x: route(x[0]), known))
    ures = list(pool.map(lambda x: route(x[0], x[1]), unknown))
right = sum(r == t for r, (q, t) in zip(kres, known)); wrong = [(q, t, r) for r, (q, t) in zip(kres, known) if r and r != t]
abstain = sum(r is None for r in kres)
print(f"known: {right}/{len(known)} right, {len(wrong)} WRONG, {abstain} abstained (precision on routed: "
      f"{right / max(1, right + len(wrong)):.3f})")
for w in wrong:
    print("  WRONG", w)
print(f"\nunknown ({len(unknown)}): routed {sum(1 for r in ures if r and not str(r).startswith('ERR'))}")
for (q, _), r in zip(unknown, ures):
    if r:
        print(f"  {r:20s} <- {q[:100]}")
if a.json_out:
    Path(a.json_out).write_text(json.dumps({"known": list(zip([q for q, _ in known], [t for _, t in known], kres)),
                                            "unknown": list(zip([q for q, _ in unknown], ures))}, indent=1))
