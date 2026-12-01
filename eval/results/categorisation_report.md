# Categorisation Evaluation Results

Mode: rule_based (stages 1-3 + fallback; model stage disabled).

Each labelled transaction in eval/datasets/*.jsonl is re-categorised by the
shipped pipeline and compared with its ground-truth expected_category.

## Overall

| Metric | Value |
|---|---|
| Labelled transactions | 3078 |
| Correct | 2532 |
| Accuracy (correct / total) | 82.26% |
| Coverage (assigned a category) | 96.36% |
| Precision among assigned | 85.37% |
| Left Uncategorised (fallback) | 112 |
| Provisional (low confidence) | 112 |

## Per persona

| Dataset | Rows | Accuracy | Coverage |
|---|---|---|---|
| persona_a_categorisation | 732 | 78.96% | 95.22% |
| persona_b_categorisation | 1097 | 84.50% | 96.44% |
| persona_c_categorisation | 1249 | 82.23% | 96.96% |

## Per category

| Category | Support | Precision | Recall | F1 |
|---|---|---|---|---|
| Allowance | 12 | 0.00% | 0.00% | 0.00% |
| Dining | 902 | 95.98% | 71.40% | 81.88% |
| Education | 63 | 8.31% | 42.86% | 13.92% |
| Entertainment | 199 | 100.00% | 100.00% | 100.00% |
| Fees & Charges | 68 | 100.00% | 82.35% | 90.32% |
| Gifts & Social | 106 | 100.00% | 43.40% | 60.53% |
| Groceries | 477 | 97.75% | 100.00% | 98.86% |
| Health | 78 | 100.00% | 23.08% | 37.50% |
| Housing & Utilities | 153 | 92.16% | 92.16% | 92.16% |
| Other | 73 | 0.00% | 0.00% | 0.00% |
| Personal Care | 78 | 67.24% | 100.00% | 80.41% |
| Salary | 29 | 100.00% | 58.62% | 73.91% |
| Shopping | 185 | 82.86% | 94.05% | 88.10% |
| Stipend & Scholarship | 15 | 100.00% | 100.00% | 100.00% |
| Transfer Out | 0 | 0.00% | 0.00% | 0.00% |
| Transport | 622 | 100.00% | 100.00% | 100.00% |
| Travel | 18 | 100.00% | 100.00% | 100.00% |

## Stage distribution

- system_rule: 2966
- fallback: 112

## Most frequent confusions (expected -> predicted)

| Expected | Predicted | Count |
|---|---|---|
| Dining | Education | 258 |
| Other | Uncategorised | 67 |
| Health | Personal Care | 38 |
| Education | Shopping | 36 |
| Gifts & Social | Uncategorised | 33 |
| Gifts & Social | Dining | 27 |
| Health | Education | 22 |
| Allowance | Housing & Utilities | 12 |
| Salary | Uncategorised | 12 |
| Housing & Utilities | Education | 12 |
| Fees & Charges | Transfer Out | 12 |
| Shopping | Groceries | 11 |
| Other | Education | 6 |
