"""Offline evaluation of the categorisation pipeline against the labelled datasets.

Runs the shipped rule-based pipeline (stages 1-3 plus the honest fallback) over
every labelled transaction in eval/datasets/*.jsonl and compares the predicted
category with the ground-truth expected_category. No database and no model access
are required, so the result is fully reproducible:

    python -m eval.run_eval

Writes eval/results/categorisation_results.json and categorisation_report.md.
The model stage (stage 4) is disabled here on purpose: this measures the
deterministic layer that must work even when the model is unreachable (NFR-08).
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from app.data.models import CategoryKind, RuleSource
from app.engines import categorise as engine
from app.seed import taxonomy

ROOT = Path(__file__).resolve().parent
DATASETS = ROOT / "datasets"
RESULTS = ROOT / "results"


@dataclass
class Cat:
    id: int
    name: str
    kind: CategoryKind


@dataclass
class Rule:
    id: int
    category_id: int
    match_merchant: str | None
    match_keyword: str | None
    source: RuleSource
    priority: int
    revoked_at: object = None


def build_taxonomy():
    """Rebuild the shipped system categories and rules in memory (no database).

    Mirrors app.seed.taxonomy.ensure_taxonomy: income + expense + transfer
    categories in order, merchant rules at priority 30 and keyword rules at 31.
    """
    ordered = (
        [(n, CategoryKind.income) for n in taxonomy.INCOME_CATEGORIES]
        + [(n, CategoryKind.expense) for n in taxonomy.EXPENSE_CATEGORIES]
        + [(n, CategoryKind.transfer) for n in taxonomy.TRANSFER_CATEGORIES]
    )
    cats = [Cat(i + 1, n, k) for i, (n, k) in enumerate(ordered)]
    by_name = {c.name: c for c in cats}
    rules: list[Rule] = []
    rid = 0
    for name, (merchants, keywords) in taxonomy.RULES.items():
        c = by_name.get(name)
        if c is None:
            continue
        for m in merchants:
            rid += 1
            rules.append(Rule(rid, c.id, m, None, RuleSource.system, 30))
        for k in keywords:
            rid += 1
            rules.append(Rule(rid, c.id, None, k, RuleSource.system, 31))
    return cats, rules


def load_rows(path: Path):
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if "merchant_raw" in obj and "expected_category" in obj:
            rows.append(obj)
    return rows


def evaluate():
    cats, rules = build_taxonomy()
    per_persona = {}
    cat_stats = defaultdict(lambda: {"tp": 0, "fp": 0, "fn": 0, "support": 0})
    stage_counts = Counter()
    confusions = Counter()
    total = correct = assigned = provisional = 0
    for path in sorted(DATASETS.glob("*.jsonl")):
        rows = load_rows(path)
        p_total = p_correct = p_assigned = 0
        for r in rows:
            res = engine.categorise(
                merchant_raw=r.get("merchant_raw"),
                note=r.get("note"),
                rules=rules,
                categories=cats,
                direction=r.get("direction", "expense"),
                classifier=None,
            )
            exp = r["expected_category"]
            pred = res.category_name
            total += 1
            p_total += 1
            stage_counts[res.stage] += 1
            if res.provisional:
                provisional += 1
            if pred is not None:
                assigned += 1
                p_assigned += 1
            ok = pred == exp
            if ok:
                correct += 1
                p_correct += 1
            cs = cat_stats[exp]
            cs["support"] += 1
            if ok:
                cs["tp"] += 1
            else:
                cs["fn"] += 1
                if pred is not None:
                    cat_stats[pred]["fp"] += 1
                confusions[(exp, pred or "Uncategorised")] += 1
        per_persona[path.stem] = {
            "rows": p_total,
            "correct": p_correct,
            "assigned": p_assigned,
            "accuracy": round(p_correct / p_total, 4) if p_total else 0.0,
            "coverage": round(p_assigned / p_total, 4) if p_total else 0.0,
        }
    per_category = {}
    for name, s in sorted(cat_stats.items()):
        tp, fp, fn = s["tp"], s["fp"], s["fn"]
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
        per_category[name] = {
            "support": s["support"], "tp": tp, "fp": fp, "fn": fn,
            "precision": round(prec, 4), "recall": round(rec, 4), "f1": round(f1, 4),
        }
    return {
        "mode": "rule_based (stages 1-3 + fallback; model stage disabled)",
        "total_rows": total,
        "correct": correct,
        "assigned": assigned,
        "fallback": total - assigned,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "coverage": round(assigned / total, 4) if total else 0.0,
        "precision_among_assigned": round(correct / assigned, 4) if assigned else 0.0,
        "provisional": provisional,
        "stage_distribution": dict(stage_counts),
        "per_persona": per_persona,
        "per_category": per_category,
        "top_confusions": [
            {"expected": e, "predicted": p, "count": n}
            for (e, p), n in confusions.most_common(25)
        ],
    }


def write_markdown(s: dict, path: Path):
    L = []
    L.append("# Categorisation Evaluation Results")
    L.append("")
    L.append("Mode: " + s["mode"] + ".")
    L.append("")
    L.append("Each labelled transaction in eval/datasets/*.jsonl is re-categorised by the")
    L.append("shipped pipeline and compared with its ground-truth expected_category.")
    L.append("")
    L.append("## Overall")
    L.append("")
    L.append("| Metric | Value |")
    L.append("|---|---|")
    L.append("| Labelled transactions | " + str(s["total_rows"]) + " |")
    L.append("| Correct | " + str(s["correct"]) + " |")
    L.append("| Accuracy (correct / total) | " + f"{s['accuracy']:.2%}" + " |")
    L.append("| Coverage (assigned a category) | " + f"{s['coverage']:.2%}" + " |")
    L.append("| Precision among assigned | " + f"{s['precision_among_assigned']:.2%}" + " |")
    L.append("| Left Uncategorised (fallback) | " + str(s["fallback"]) + " |")
    L.append("| Provisional (low confidence) | " + str(s["provisional"]) + " |")
    L.append("")
    L.append("## Per persona")
    L.append("")
    L.append("| Dataset | Rows | Accuracy | Coverage |")
    L.append("|---|---|---|---|")
    for p, d in s["per_persona"].items():
        L.append(f"| {p} | {d['rows']} | {d['accuracy']:.2%} | {d['coverage']:.2%} |")
    L.append("")
    L.append("## Per category")
    L.append("")
    L.append("| Category | Support | Precision | Recall | F1 |")
    L.append("|---|---|---|---|---|")
    for name, d in s["per_category"].items():
        L.append(f"| {name} | {d['support']} | {d['precision']:.2%} | {d['recall']:.2%} | {d['f1']:.2%} |")
    L.append("")
    L.append("## Stage distribution")
    L.append("")
    for stage, n in sorted(s["stage_distribution"].items(), key=lambda kv: -kv[1]):
        L.append(f"- {stage}: {n}")
    L.append("")
    L.append("## Most frequent confusions (expected -> predicted)")
    L.append("")
    L.append("| Expected | Predicted | Count |")
    L.append("|---|---|---|")
    for c in s["top_confusions"]:
        L.append(f"| {c['expected']} | {c['predicted']} | {c['count']} |")
    L.append("")
    path.write_text(chr(10).join(L), encoding="utf-8")


def main():
    RESULTS.mkdir(parents=True, exist_ok=True)
    s = evaluate()
    (RESULTS / "categorisation_results.json").write_text(
        json.dumps(s, indent=2, ensure_ascii=False), encoding="utf-8")
    write_markdown(s, RESULTS / "categorisation_report.md")
    print("TOTAL", s["total_rows"], "ACCURACY", f"{s['accuracy']:.4f}",
          "COVERAGE", f"{s['coverage']:.4f}", "FALLBACK", s["fallback"])
    for p, d in s["per_persona"].items():
        print(p, "rows", d["rows"], "acc", f"{d['accuracy']:.4f}", "cov", f"{d['coverage']:.4f}")
    print("STAGES", s["stage_distribution"])


if __name__ == "__main__":
    main()
