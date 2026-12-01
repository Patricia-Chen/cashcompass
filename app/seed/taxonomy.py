"""The system category taxonomy and the shipped merchant/keyword table (PRD 17.1).

These rows have `user_id IS NULL` and `is_system = true`, so they are shared by
every account and are visible through `CategoryRepo._visible()` alongside a
user's own rows. Seeding is idempotent on `(name, kind, is_system)`, so re-running
it after a redeploy adds nothing and renames nothing.

The keyword table is deliberately oriented to Hong Kong student and early-career
life -- MTR, Wellcome, 759 Store, CLP, Foodpanda, Taobao, Klook -- because a
generic Western merchant list would leave most real rows Uncategorised and push
the product into its review queue on day one.
"""
from __future__ import annotations

import logging
from typing import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data.models import Category, CategoryKind, CategoryRule, RuleSource

log = logging.getLogger(__name__)

INCOME_CATEGORIES: list[str] = [
    "Allowance", "Salary", "Stipend & Scholarship", "Bonus & Gifts", "Refund", "Other Income",
]
EXPENSE_CATEGORIES: list[str] = [
    "Dining", "Groceries", "Transport", "Housing & Utilities", "Shopping", "Entertainment",
    "Health", "Education", "Travel", "Personal Care", "Gifts & Social", "Fees & Charges", "Other",
]
TRANSFER_CATEGORIES: list[str] = ["Transfer In", "Transfer Out"]

# category name -> (merchant patterns, keywords)
# A merchant pattern is matched exactly against the normalised merchant; a keyword
# is a substring match against merchant + note. Merchants are the stronger signal
# and are checked first by the pipeline, so both are worth shipping.
RULES: dict[str, tuple[Sequence[str], Sequence[str]]] = {
    "Dining": (
        ["mcdonalds", "kfc", "yoshinoya", "starbucks", "pacific coffee", "heytea",
         "foodpanda", "deliveroo", "uber eats", "kei lam", "cha chaan teng",
         "cafe de coral", "fairwood", "maxim", "genki sushi", "sushiro",
         "the penny black", "tamjai samgor", "hua xiao", "din tai fung"],
        ["canteen", "restaurant", "cafe", "coffee", "lunch", "dinner", "breakfast",
         "noodle", "dim sum", "boba", "milk tea", "bakery", "snack", "bar", "pub",
         "delivery", "takeaway", "hotpot", "bbq", "teahouse", "bubble tea"],
    ),
    "Groceries": (
        ["wellcome", "parknshop", "park n shop", "7-eleven", "seven eleven", "circle k",
         "759 store", "taste", "don don donki", "daiso", "city super", "great food hall",
         "aeon", "yue hwa", "sogo"],
        ["supermarket", "grocery", "groceries", "wet market", "convenience store",
         "mini mart", "food store"],
    ),
    "Transport": (
        ["mtr", "kmb", "citybus", "new world first bus", "nwfb", "long win bus",
         "star ferry", "taxi", "uber", "gokube", "hk taxi", "octopus"],
        ["bus", "minibus", "ferry", "tram", "tunnel", "top up", "topup", "top-up",
         "parking", "petrol", "shell", "esso", "caltex", "ride", "commute"],
    ),
    "Housing & Utilities": (
        ["clp", "china light power", "hk electric", "hkelectric", "towngas", "town gas",
         "hkbn", "hgc", "chinanet", "cmhk", "smarTone", "csl", "3hk", "hutchison",
         "sunday mobile", "bird home"],
        ["rent", "electricity", "water bill", "gas bill", "broadband", "internet",
         "mobile plan", "phone bill", "management fee", "management charge", "utilities",
         "housing", "dormitory", "hall fee", "accommodation"],
    ),
    "Shopping": (
        ["taobao", "alibaba", "tmall", "amazon", "shopee", "aliexpress", "uniqlo",
         "muji", "zara", "h m", "gap", "ikea", "japan home centre", "apita",
         "chinese university press", "commercial press", "bookazine", "kinokuniya",
         "apple store", "broadway photo", "fortress", "sungai", "log-on", "samsung",
         "colourmix", "godivea"],
        ["shopping", "clothes", "clothing", "shoes", "book", "bookstore", "stationery",
         "electronics", "gadget", "furniture", "homeware", "department store",
         "online order", "marketplace"],
    ),
    "Entertainment": (
        ["netflix", "spotify", "youtube premium", "disney", "hbo", "viu", "steam",
         "playstation", "nintendo", "xbox", "broadway circuit", "ua cinema", "mcl cinema",
         "asia world expo", "hong kong coliseum"],
        ["cinema", "movie", "concert", "karaoke", "game", "gaming", "subscription",
         "streaming", "museum", "exhibition", "theme park", "entertainment", "hobby"],
    ),
    "Health": (
        ["hkust medical centre", "matilda", "canossa", "gleneagles", "quality health care",
         "hkbna", "yu yan dental", "one dental", "university health service"],
        ["clinic", "hospital", "doctor", "dentist", "dental", "medicine", "pharmacy",
         "medical", "health check", "physio", "counselling", "gym", "fitness",
         "sports centre", "swimming"],
    ),
    "Personal Care": (
        ["watsons", "mannings", "sasa", "the body shop", "innisfree", "etude",
         "tony moly", "cut above", "salon", "tony hair"],
        ["haircut", "barber", "salon", "cosmetics", "skincare", "toiletries",
         "laundry", "dry cleaning", "personal care"],
    ),
    "Education": (
        ["coursera", "udemy", "edx", "hkust", "hku", "polyu", "cuhk", "hkbu", "cityu",
         "ln.edu", "sfc", "british council", "ielts", "toefl", "gre", "gmat"],
        ["tuition", "course", "textbook", "exam", "exam fee", "registration fee",
         "thesis", "binding", "printing", "library fine", "student union",
         "conference fee", "workshop", "training", "semester fee"],
    ),
    "Travel": (
        ["cathay", "cathay pacific", "hk express", "hong kong airlines", "airbnb",
         "booking com", "agoda", "trip com", "klook", "expedia", "hotel", "hostel",
         "japan rail", "jr east", "scoot", "airasia", "peach aviation"],
        ["flight", "airfare", "air ticket", "hotel", "hostel", "travel", "trip",
         "tour", "visa", "visa fee", "rail pass", "luggage", "holiday"],
    ),
    "Gifts & Social": (
        ["the gift shop", "hallmark", "flowers by the bay"],
        ["gift", "present", "wedding", "birthday", "red packet", "lai see", "flowers",
         "bouquet", "celebration", "dinner with friends", "drinks with", "graduation"],
    ),
    "Fees & Charges": (
        ["hsbc", "hang seng", "bank of china", "standard chartered", "boc hk"],
        ["bank fee", "atm fee", "service charge", "admin fee", "administration fee",
         "late fee", "late charge", "interest charge", "membership fee", "handling fee",
         "transfer fee", "overdraft fee", "annual fee"],
    ),
    "Salary": (
        [], ["salary", "payroll", "wage", "employment income", "part time job",
             "teaching assistant", "ta payment", "research assistant", "ra payment"],
    ),
    "Stipend & Scholarship": (
        [], ["stipend", "scholarship", "fellowship", "grant", "studentship",
             "postgraduate stipend", "hkpfs", "rgc"],
    ),
    "Allowance": (
        [], ["allowance", "from parents", "from mum", "from mom", "from dad",
             "family support", "pocket money", "living allowance"],
    ),
    "Refund": (
        [], ["refund", "reimbursement", "cashback", "rebate", "claim paid"],
    ),
    "Bonus & Gifts": (
        [], ["bonus", "year end bonus", "gift received", "money gift", "hongbao received"],
    ),
    "Transfer In": ([], ["transfer in", "received transfer", "top up from"]),
    "Transfer Out": ([], ["transfer out", "sent transfer", "transfer to"]),
}


def _kind_for(name: str) -> CategoryKind:
    if name in INCOME_CATEGORIES:
        return CategoryKind.income
    if name in TRANSFER_CATEGORIES:
        return CategoryKind.transfer
    return CategoryKind.expense


def ensure_taxonomy(db: Session) -> dict[str, int]:
    """Create the system categories and the shipped rules. Safe to call repeatedly."""
    created_categories = 0
    created_rules = 0

    ordered = (
        [(name, CategoryKind.income) for name in INCOME_CATEGORIES]
        + [(name, CategoryKind.expense) for name in EXPENSE_CATEGORIES]
        + [(name, CategoryKind.transfer) for name in TRANSFER_CATEGORIES]
    )
    by_name: dict[str, Category] = {}
    for index, (name, kind) in enumerate(ordered):
        row = db.scalars(
            select(Category).where(
                Category.name == name, Category.kind == kind,
                Category.user_id.is_(None), Category.is_system.is_(True),
            )
        ).first()
        if row is None:
            row = Category(user_id=None, name=name, kind=kind, is_system=True, sort_order=index)
            db.add(row)
            db.flush()
            created_categories += 1
        by_name[name] = row

    for category_name, (merchants, keywords) in RULES.items():
        category = by_name.get(category_name)
        if category is None:
            log.warning("rule table references unknown category %s", category_name)
            continue
        for merchant in merchants:
            exists = db.scalars(
                select(CategoryRule).where(
                    CategoryRule.source == RuleSource.system,
                    CategoryRule.user_id.is_(None),
                    CategoryRule.match_merchant == merchant,
                )
            ).first()
            if exists is None:
                db.add(CategoryRule(
                    user_id=None, source=RuleSource.system, match_merchant=merchant,
                    category_id=category.id, priority=30,
                ))
                created_rules += 1
        for keyword in keywords:
            exists = db.scalars(
                select(CategoryRule).where(
                    CategoryRule.source == RuleSource.system,
                    CategoryRule.user_id.is_(None),
                    CategoryRule.match_keyword == keyword,
                )
            ).first()
            if exists is None:
                db.add(CategoryRule(
                    user_id=None, source=RuleSource.system, match_keyword=keyword,
                    category_id=category.id, priority=31,
                ))
                created_rules += 1

    db.commit()
    log.info("taxonomy: %d categories, %d rules created (idempotent)",
             created_categories, created_rules)
    return {"categories": created_categories, "rules": created_rules,
            "total_categories": len(by_name)}