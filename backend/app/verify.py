"""Citation verification in code: every cited clause must be one we retrieved, and the extracted value
must literally appear in that clause. Returns a list of problems; empty means verified."""
import re
from decimal import Decimal

from .engine import Facts
from .ingest import Clause
from .schemas import Rules

_NUM = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(lakhs?|crores?)?", re.I)
_MULT = {"lakh": 100000, "lakhs": 100000, "crore": 10000000, "crores": 10000000}


def numbers_in(text: str) -> set[Decimal]:
    out = set()
    for m in _NUM.finditer(text):
        try:
            v = Decimal(m.group(1).replace(",", ""))
        except Exception:
            continue
        if m.group(2):
            v *= _MULT[m.group(2).lower()]
        out.add(v)
        # Indian grouping "5,00,000" and plain digits both reduce to the same Decimal above
    return out


# A number only counts for a field when it sits in a sentence about that field AND carries the field's unit,
# so "24 months" in a cataract clause cannot pass as the pre-existing-disease wait.
_AMT = r"(\d[\d,]*(?:\.\d+)?)"
_UNIT = {
    "money": re.compile(r"(?:rs\.?|inr|₹)\s*" + _AMT + r"\s*(lakhs?|crores?)?|" + _AMT + r"\s*(lakhs?|crores?)", re.I),
    "months": re.compile(_AMT + r"\s*months?", re.I),
    "days": re.compile(_AMT + r"\s*days?", re.I),
    "percent": re.compile(_AMT + r"\s*(?:%|per\s*cent|percent)", re.I),
}
FIELDS = {  # field: (unit, keywords; one must be in the same sentence)
    "sum_insured": ("money", ("sum insured",)),
    "room_rent_cap_per_day": ("money", ("room",)),
    "copay_percent": ("percent", ("co-pay", "copay", "co pay")),
    "deductible": ("money", ("deductible",)),
    "initial_waiting_days": ("days", ("commencement", "waiting", "first")),
    "waiting_period_months": ("months", ("waiting", "after")),
    "ped_waiting_months": ("months", ("pre-existing", "pre existing")),
    "irdai_ped_cap_months": ("months", ("pre-existing", "pre existing")),
    "restoration": ("percent", ("restor",)),
}


def _sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.;])\s+(?=[A-Z(])", text)


def values_for(text: str, unit: str, keywords=()) -> set[Decimal]:
    out = set()
    for sent in _sentences(text):
        low = sent.lower()
        if keywords and not any(k in low for k in keywords):
            continue
        for m in _UNIT[unit].finditer(sent):
            g = [x for x in m.groups() if x is not None]
            try:
                v = Decimal(g[0].replace(",", ""))
            except Exception:
                continue
            if len(g) > 1:
                v *= _MULT[g[1].lower()]
            out.add(v)
    return out


_GENERIC = {"treatment", "surgery", "procedure", "therapy", "disease", "diseases", "condition", "care", "replacement", "unless"}


def term_in_case(term: str, case_text: str) -> bool:
    """Exclusion term must be reflected in the claim facts. Accept the phrase, or its distinctive word(s)
    ("cosmetic surgery" matches procedure "nose reshaping" + diagnosis "cosmetic"); generic words never match alone."""
    if term in case_text:
        return True
    words = [w for w in re.findall(r"[a-z]{5,}", term) if w not in _GENERIC]
    return bool(words) and any(w in case_text for w in words)


# Fields the code may re-read from the policy itself when the model's citation fails. Not the specific waiting
# period (that one must name this diagnosis) and not the IRDAI cap (code adds it, see pipeline).
_REPAIRABLE = ("sum_insured", "room_rent_cap_per_day", "copay_percent", "deductible", "initial_waiting_days",
               "ped_waiting_months", "restoration")


def repair(rules: Rules, clauses: dict[str, Clause]) -> Rules:
    """Models often put a regulator's number in a policy field (the IRDAI 36-month cap as the policy's
    pre-existing wait). Only for that mistake (a policy field citing an IRDAI clause) the code re-reads the
    retrieved policy clauses with the field-bound rule verify() uses: exactly one distinct value -> use it and
    cite where it was found; none or several -> leave it, so verify() fails and the case goes to human review.
    Invented clause ids or numbers are never repaired: they still abstain."""
    upd = {}
    for name in _REPAIRABLE:
        f = getattr(rules, name)
        if f is None:
            continue
        unit, keys = FIELDS[name]
        c = clauses.get(f.clause_id)
        if not c or c.kind != "irdai":
            continue
        found = {}
        for cl in clauses.values():
            if cl.kind == "policy":
                for v in values_for(cl.text, unit, keys):
                    found.setdefault(v, cl.id)
        if len(found) == 1:
            (v, cid), = found.items()
            upd[name] = type(f)(value=v, clause_id=cid)
    return rules.model_copy(update=upd) if upd else rules


def verify(rules: Rules, facts: Facts, clauses: dict[str, Clause]) -> list[str]:
    problems = []

    def clause(cid):
        c = clauses.get(cid)
        if not c:
            problems.append(f"cited clause {cid!r} was not retrieved")
        return c

    for name, (unit, keys) in FIELDS.items():
        f = getattr(rules, name)
        if f is None:
            continue
        c = clause(f.clause_id)
        if c and f.value not in values_for(c.text, unit, keys):
            problems.append(f"{name}={f.value} not stated as a {unit} value for this field in {f.clause_id}")
        if c and name == "irdai_ped_cap_months" and c.kind != "irdai":
            problems.append("irdai cap must cite an IRDAI clause")
        if c and name != "irdai_ped_cap_months" and c.kind != "policy":
            problems.append(f"{name} must cite a policy clause")

    case_text = f"{facts.procedure} {facts.diagnosis}".lower()
    if rules.exclusion:
        c = clause(rules.exclusion.clause_id)
        t = rules.exclusion.term.lower()
        if c and t not in c.text.lower():
            problems.append(f"exclusion term {t!r} not in {c.id}")
        if not term_in_case(t, case_text):
            problems.append(f"exclusion term {t!r} not in the claim facts")
    if rules.sub_limit:
        sl = rules.sub_limit
        c = clause(sl.clause_id)
        t = sl.procedure.lower()
        same_sentence = c and any(t in x.lower() and sl.amount in values_for(x, "money") for x in _sentences(c.text))
        if c and not same_sentence:
            problems.append(f"sub-limit {t!r}={sl.amount} not stated in {sl.clause_id}")
        if t not in case_text:
            problems.append(f"sub-limit procedure {t!r} not in the claim facts")
    return problems
