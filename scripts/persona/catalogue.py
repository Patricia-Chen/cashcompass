"""The merchant catalogue behind the persona generator.

Each entry is (display merchant, category, relative weight, amount range in HKD).
The names are the ones that actually appear on a Hong Kong student's or young
professional's statement, which is the point: the generator's job is to produce
categorisation cases the shipped keyword table can and cannot resolve, so the
evaluation measures something real rather than a synthetic vocabulary.

`expect` is the ground truth. Where it differs from what the shipped rule table
would produce, the case is a genuine test of the pipeline rather than a tautology.
"""
from __future__ import annotations

from typing import NamedTuple


class Merchant(NamedTuple):
    merchant_raw: str
    note: str
    category: str
    weight: float
    low: float
    high: float


# ── everyday spending ─────────────────────────────────────────────────────
DAILY: list[Merchant] = [
    Merchant("MCDONALDS HKS042", "", "Dining", 9, 28, 62),
    Merchant("CAFE DE CORAL", "", "Dining", 7, 35, 68),
    Merchant("YOSHINOYA HK", "", "Dining", 5, 38, 66),
    Merchant("STARBUCKS COFFEE", "", "Dining", 5, 38, 62),
    Merchant("PACIFIC COFFEE", "", "Dining", 4, 32, 52),
    Merchant("HKUST CANTEEN LG1", "", "Dining", 12, 22, 45),
    Merchant("HKUST CANTEEN LS", "", "Dining", 8, 24, 48),
    Merchant("TAMJAI SAMGOR NOODLE", "", "Dining", 5, 42, 78),
    Merchant("SUSHIRO HONG KONG", "", "Dining", 3, 88, 190),
    Merchant("FOODPANDA ORDER", "dinner delivered", "Dining", 8, 55, 145),
    Merchant("DELIVEROO", "lunch", "Dining", 5, 60, 150),
    Merchant("UBER EATS", "", "Dining", 3, 55, 140),
    Merchant("THE PENNY BLACK", "drinks with lab mates", "Gifts & Social", 2, 120, 340),
    Merchant("7-ELEVEN STORE 1188", "", "Groceries", 10, 12, 55),
    Merchant("WELLCOME SUPERMARKET", "", "Groceries", 8, 40, 210),
    Merchant("PARKN SHOP", "", "Groceries", 6, 45, 230),
    Merchant("759 STORE", "", "Groceries", 5, 25, 120),
    Merchant("TASTE OF EUROPE", "", "Groceries", 2, 90, 320),
    Merchant("DON DON DONKI", "", "Groceries", 2, 60, 260),
    Merchant("CIRCLE K", "", "Groceries", 6, 10, 45),
    Merchant("MTR COMPANY LTD", "", "Transport", 22, 5, 32),
    Merchant("KMB BUS", "", "Transport", 8, 5, 22),
    Merchant("CITYBUS LTD", "", "Transport", 5, 5, 20),
    Merchant("UBER TRIP HK", "", "Transport", 3, 45, 160),
    Merchant("TAXI HK 4482", "", "Transport", 2, 40, 130),
    Merchant("STAR FERRY", "", "Transport", 2, 3, 6),
    Merchant("OCTOPUS TOP UP", "", "Transport", 6, 100, 300),
    Merchant("WATSONS PERSONAL CARE", "", "Personal Care", 4, 35, 180),
    Merchant("MANNINGS PHARMACY", "cold medicine", "Health", 3, 30, 150),
    Merchant("SASA COSMETICS", "", "Personal Care", 2, 45, 260),
    Merchant("CUT ABOVE SALON", "", "Personal Care", 1, 180, 380),
    Merchant("UNIVERSITY HEALTH SERVICE", "", "Health", 1, 60, 300),
    Merchant("HKUST SPORTS CENTRE", "", "Health", 2, 30, 90),
    Merchant("TAOBAO ORDER", "", "Shopping", 4, 25, 320),
    Merchant("AMAZON MARKETPLACE", "", "Shopping", 3, 60, 480),
    Merchant("SHOPEE HK", "", "Shopping", 3, 20, 180),
    Merchant("UNIQLO HONG KONG", "", "Shopping", 2, 99, 399),
    Merchant("MUJI HK", "", "Shopping", 2, 40, 220),
    Merchant("BOOKAZINE", "course reading", "Education", 2, 60, 320),
    Merchant("CITYSUPER LOG-ON", "", "Shopping", 1, 80, 600),
    Merchant("NETFLIX.COM", "", "Entertainment", 4, 63, 93),
    Merchant("SPOTIFY", "", "Entertainment", 4, 58, 78),
    Merchant("STEAM GAMES", "", "Entertainment", 2, 40, 260),
    Merchant("BROADWAY CIRCUIT", "", "Entertainment", 2, 60, 150),
    Merchant("MCL CINEMA", "", "Entertainment", 2, 55, 130),
    Merchant("COURSERA", "online certificate", "Education", 1, 290, 620),
    Merchant("CSCSE EXAM FEE", "", "Education", 1, 900, 2100),
    Merchant("HSBC BANK FEE", "atm withdrawal overseas", "Fees & Charges", 2, 20, 60),
    Merchant("HSBC SERVICE CHARGE", "", "Fees & Charges", 2, 15, 50),
    Merchant("ALIPAY TRANSFER", "split bill with friend", "Gifts & Social", 3, 40, 200),
    Merchant("WECHAT PAY", "birthday gift", "Gifts & Social", 2, 80, 400),
    Merchant("FLOWERS BY THE BAY", "", "Gifts & Social", 1, 220, 520),
    # Deliberately ambiguous: no shipped rule resolves these, so they exercise the
    # model stage and, failing that, the honest Uncategorised fallback.
    Merchant("TPV TECHNOLOGY LTD", "", "Other", 2, 30, 180),
    Merchant("HKD PAYMENT 88213", "", "Other", 2, 20, 150),
    Merchant("ZASHI WORKSHOP", "", "Other", 1, 80, 300),
    Merchant("MERCADO LOCAL", "", "Other", 1, 45, 220),
]

# ── recurring monthly bills the generator posts as transactions too ───────
BILLS: list[Merchant] = [
    Merchant("CLP POWER HK", "electricity", "Housing & Utilities", 1, 120, 380),
    Merchant("CHINA MOBILE HK", "mobile plan", "Housing & Utilities", 1, 78, 168),
    Merchant("HKBN BROADBAND", "", "Housing & Utilities", 1, 128, 208),
]

INCOME_MERCHANTS: list[Merchant] = [
    Merchant("UNIVERSITY STIPEND", "monthly stipend", "Stipend & Scholarship", 1, 0, 0),
    Merchant("PAYROLL HK", "salary", "Salary", 1, 0, 0),
    Merchant("FAMILY TRANSFER", "allowance from parents", "Allowance", 1, 0, 0),
    Merchant("RESEARCH GRANT USD", "quarterly grant", "Stipend & Scholarship", 1, 0, 0),
    Merchant("TA PAYMENT", "teaching assistant", "Salary", 1, 0, 0),
    Merchant("TUTORING PAYMENT", "part-time tutoring", "Salary", 1, 0, 0),
    Merchant("AMAZON REFUND", "returned item", "Refund", 1, 0, 0),
]

# ── anomalies the generator injects on purpose, with labels ───────────────
ANOMALIES: list[dict] = [
    {"merchant_raw": "NETFLIX.COM", "note": "", "category": "Entertainment",
     "kind": "duplicate", "amount_hkd": 78.0, "days_ago": 34, "repeat_after_days": 0},
    {"merchant_raw": "SAMSUNG EXPERIENCE STORE", "note": "unplanned phone replacement",
     "category": "Shopping", "kind": "unusual_amount", "amount_hkd": 6280.0, "days_ago": 61},
    {"merchant_raw": "CATHAY PACIFIC", "note": "conference flight", "category": "Travel",
     "kind": "large", "amount_hkd": 3850.0, "days_ago": 118},
    {"merchant_raw": "KLOOK TRAVEL", "note": "hotel deposit", "category": "Travel",
     "kind": "large", "amount_hkd": 2240.0, "days_ago": 152},
]

# ── persona definitions ───────────────────────────────────────────────────
PERSONAS: dict[str, dict] = {
    "persona_a": {
        "display_name": "Persona A - Undergraduate",
        "title": "Undergraduate living in hall, allowance from parents",
        "safety_buffer_hkd": "300",
        "large_purchase_threshold_hkd": "1500",
        "budget_hkd": "5000",
        "accounts": [("Everyday", "debit", "HKD", "2200"), ("Hall Savings", "debit", "HKD", "4800")],
        "income": [
            {"name": "Allowance from parents", "merchant": "FAMILY TRANSFER",
             "amount": "6000", "currency": "HKD", "day": 3},
            {"name": "Part-time tutoring", "merchant": "TUTORING PAYMENT",
             "amount": "2000", "currency": "HKD", "day": 20},
        ],
        "obligations": [
            {"label": "Hall fee", "amount": "1800", "day": 1, "committed": True,
             "category": "Housing & Utilities", "merchant": "HKUST HALL FEE"},
            {"label": "Mobile plan", "amount": "118", "day": 12, "committed": True,
             "category": "Housing & Utilities", "merchant": "CHINA MOBILE HK"},
        ],
        "goals": [{"name": "New laptop", "target": "9000", "months": 8, "saved": "1200"}],
        "daily_density": 1.7,
        "payday_skew_days": 0,
    },
    "persona_b": {
        # The primary persona: a stipend landing on the 25th against rent due on
        # the 1st is exactly the timing mismatch PRD 4.2 describes, and it is what
        # makes the projection interesting rather than flat.
        "display_name": "Persona B - Postgraduate researcher",
        "title": "Postgraduate researcher, multi-currency income, rent before stipend",
        "safety_buffer_hkd": "1500",
        "large_purchase_threshold_hkd": "2000",
        "budget_hkd": "9000",
        "accounts": [("Everyday", "debit", "HKD", "3100"),
                     ("Savings", "debit", "HKD", "18500"),
                     ("USD grant account", "debit", "USD", "640")],
        "income": [
            {"name": "Postgraduate stipend", "merchant": "UNIVERSITY STIPEND",
             "amount": "12500", "currency": "HKD", "day": 25},
            {"name": "Research grant (USD)", "merchant": "RESEARCH GRANT USD",
             "amount": "1200", "currency": "USD", "day": 15, "quarterly": True},
            {"name": "Teaching income", "merchant": "TA PAYMENT",
             "amount": "2400", "currency": "HKD", "day": 10, "occasional": True},
        ],
        "obligations": [
            {"label": "Rent", "amount": "6500", "day": 1, "committed": True,
             "category": "Housing & Utilities", "merchant": "LANDLORD WONG"},
            {"label": "Electricity", "amount": "210", "day": 18, "committed": True,
             "category": "Housing & Utilities", "merchant": "CLP POWER HK"},
            {"label": "Broadband", "amount": "158", "day": 8, "committed": True,
             "category": "Housing & Utilities", "merchant": "HKBN BROADBAND"},
            {"label": "Goal contribution - Japan trip", "amount": "1200", "day": 26,
             "committed": False, "category": "Travel", "merchant": "TRANSFER TO SAVINGS"},
        ],
        "goals": [{"name": "Japan conference trip", "target": "12000", "months": 6, "saved": "3400"}],
        "daily_density": 2.75,
        "payday_skew_days": 0,
    },
    "persona_c": {
        "display_name": "Persona C - Early-career professional",
        "title": "Early-career professional, fixed salary, wants a savings method",
        "safety_buffer_hkd": "2000",
        "large_purchase_threshold_hkd": "3000",
        "budget_hkd": "12000",
        "accounts": [("Payroll account", "debit", "HKD", "5400"),
                     ("Savings", "debit", "HKD", "26000")],
        "income": [
            {"name": "Salary", "merchant": "PAYROLL HK", "amount": "19000",
             "currency": "HKD", "day": 28},
        ],
        "obligations": [
            {"label": "Rent", "amount": "8500", "day": 5, "committed": True,
             "category": "Housing & Utilities", "merchant": "BLUE HOUSE PROPERTIES"},
            {"label": "Mobile plan", "amount": "188", "day": 14, "committed": True,
             "category": "Housing & Utilities", "merchant": "SMARTONE HK"},
            {"label": "Goal contribution - emergency fund", "amount": "2500", "day": 1,
             "committed": False, "category": "Fees & Charges", "merchant": "TRANSFER TO SAVINGS"},
        ],
        "goals": [{"name": "Emergency fund", "target": "30000", "months": 12, "saved": "9500"}],
        "daily_density": 3.25,
        "payday_skew_days": 0,
    },
}