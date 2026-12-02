"""structure -> retrieve -> extract -> compute -> verify -> explain, or abstain with a reason."""
import logging
from decimal import Decimal
import re
from typing import Optional

from .engine import Bill, Facts, compute
from .ingest import Clause
from .llm import LLM, LLMError
from .retrieve import retrieve
from datetime import date

from .schemas import Assessment, AssessRequest, Cited, Outcome, Rules, Schedule
from .verify import numbers_in, repair, verify

log = logging.getLogger("claimlens")
UNVERIFIED = "Could not verify every cited clause against the policy text."


def abstain(reason: str) -> Assessment:
    return Assessment(status="abstained", reason=reason + " Please consult the insurer or a human claims adviser.")


def _safe_explanation(text: str, outcome: Outcome) -> Optional[str]:
    """Reject LLM prose that cites unknown clauses or states amounts the engine did not produce."""
    # every id inside every [...] (one or several, comma-separated) must be a clause the engine used
    cited = {i.strip() for grp in re.findall(r"\[([^\]]*:[^\]]*)\]", text) for i in grp.split(",")}
    if not cited <= set(outcome.clause_ids):
        return None
    text_no_ids = re.sub(r"\[[^\]]*\]", " ", text)  # "irdai-2020-..." is an id, not ₹2,020
    # any amount the engine itself showed (totals, step results, and the figures in each step's working) is fine;
    # anything else is a number the model made up
    shown = " ".join(line for s in outcome.steps for line in [s.note, *s.calc])
    allowed = {outcome.payable, outcome.claimed} | {s.amount_after for s in outcome.steps} | numbers_in(shown)
    if not {n for n in numbers_in(text_no_ids) if n >= 1000} <= allowed:
        return None
    return text


def _template(outcome: Outcome) -> str:
    return ""  # the UI already shows the amount and every step, so no filler sentence when the model prose is rejected


# field -> (Rules attribute, sentence). Sentences carry each field's keyword and unit so verify() accepts them.
_SCHEDULE = {
    "sum_insured": ("sum_insured", "The Sum Insured is Rs. {v} per policy year."),
    "room_rent_limit_per_day": ("room_rent_cap_per_day", "Room rent is limited to Rs. {v} per day."),
    "copay_percent": ("copay_percent", "A co-payment of {v}% applies to each claim."),
    "deductible": ("deductible", "A deductible of Rs. {v} applies to each claim."),
    "initial_waiting_days": ("initial_waiting_days", "Claims in the first {v} days from commencement are not payable, except for accidents (initial waiting period)."),
    "specific_waiting_months": ("waiting_period_months", "This condition has a specific waiting period: covered only after {v} months."),
    "ped_waiting_months": ("ped_waiting_months", "Pre-existing diseases are covered after {v} months of continuous coverage."),
    "restoration_percent": ("restoration", "Restoration of {v}% of the Sum Insured applies once after it is exhausted."),
}


def schedule_clause(policy_id: str, sch: Schedule) -> Clause:
    sents = [tpl.format(v=f"{Decimal(getattr(sch, k)).normalize():f}") for k, (_, tpl) in _SCHEDULE.items() if getattr(sch, k)]
    return Clause(f"{policy_id}:schedule", policy_id, "policy", date(1900, 1, 1),
                  "Your policy schedule (values you entered)", " ".join(sents) or "No schedule values entered.")


def apply_schedule(rules: Rules, sch: Schedule, cid: str) -> Rules:
    """User-entered schedule values win over the model's reading of the wording; 0 means the policy has none."""
    upd = {}
    for k, (attr, _) in _SCHEDULE.items():
        v = getattr(sch, k)
        if v is None:
            continue
        upd[attr] = Cited(value=Decimal(v), clause_id=cid) if v else None
    if upd.get("restoration"):
        upd["unsupported"] = [u for u in rules.unsupported if u != "restoration_benefit"]
    return rules.model_copy(update=upd)


IRDAI_PED_CLAUSE, IRDAI_PED_MONTHS = "irdai-2024-master:1", Decimal(36)


def _irdai_ped_cap(rules: Rules, corpus: dict[str, Clause], start: date) -> Rules:
    """The IRDAI cap on pre-existing waits is law, not something to hope the model notices."""
    c = corpus.get(IRDAI_PED_CLAUSE)
    if rules.ped_waiting_months and not rules.irdai_ped_cap_months and c and c.effective <= start:
        return rules.model_copy(update={"irdai_ped_cap_months": Cited(value=IRDAI_PED_MONTHS, clause_id=IRDAI_PED_CLAUSE)})
    return rules


def assess(req: AssessRequest, corpus: dict[str, Clause], llm: LLM) -> Assessment:
    sched = schedule_clause(req.policy_id, req.schedule) if req.schedule else None
    if sched:
        corpus = {**corpus, sched.id: sched}
    try:
        facts = llm.structure(req.description)
        facts = Facts(**{**facts.model_dump(), "coverage_months": req.continuous_coverage_months})
        if req.pre_existing is not None:
            facts = Facts(**{**facts.model_dump(), "pre_existing": req.pre_existing})
        if req.accident is not None:
            facts = Facts(**{**facts.model_dump(), "accident": req.accident})
        clauses = retrieve(corpus, req.policy_id, req.policy_start_date, f"{facts.procedure} {facts.diagnosis}",
                           per_topic=3 if req.policy_id.startswith("upload-") else 2)
        if sched:
            clauses = [sched] + [c for c in clauses if c.id != sched.id]
        if not clauses:
            return abstain("No policy clauses found.")
        try:
            rules = llm.extract_rules(facts, clauses)
        except LLMError:
            if not (req.schedule and req.schedule.sum_insured):
                raise
            rules = Rules(sum_insured=Cited(value=req.schedule.sum_insured, clause_id=sched.id))
        if req.schedule:
            rules = apply_schedule(rules, req.schedule, sched.id)
        rules = _irdai_ped_cap(rules, corpus, req.policy_start_date)
    except LLMError as e:
        hint = " Real policy wordings usually leave the sum insured to your policy schedule: enter it under 'From your policy schedule'." \
            if "sum insured" in str(e) else ""
        if "description does not say" in str(e):
            return abstain("We could not tell what treatment or illness this claim is for. Please describe it, "
                           "for example 'knee replacement for arthritis'.")
        return abstain(f"Could not extract rules ({e}).{hint}")
    except Exception as e:  # network, validation, SDK errors: never leak details to the client
        log.warning("llm step failed: %s", type(e).__name__)
        return abstain("The analysis service could not complete.")

    total = (req.room_rent_per_day * req.room_days + req.associated_charges + req.other_charges + req.non_payable_charges)
    # Restoration is modelled when the model extracted it; otherwise it only matters once the year's limit runs out.
    fits = req.prior_claims_this_year + total <= rules.sum_insured.value
    unsupported = [u for u in rules.unsupported if not (u == "restoration_benefit" and (rules.restoration or fits))]
    if unsupported:
        return abstain(f"Policy features not yet modelled: {', '.join(unsupported)}.")
    by_id = {c.id: c for c in clauses}
    rules = repair(rules, by_id)
    problems = verify(rules, facts, by_id)
    if problems:
        log.info("verification failed: %s", problems)
        return abstain(UNVERIFIED)

    bill = Bill(room_rent_per_day=req.room_rent_per_day, room_days=req.room_days, associated=req.associated_charges,
                other=req.other_charges, non_payable=req.non_payable_charges, prior_claims=req.prior_claims_this_year)
    outcome = compute(rules, facts, bill)
    if outcome is None:
        return abstain("We could not tell whether this condition existed before you bought the policy. Please answer Yes or No in step 2.")
    if any(i not in corpus for i in outcome.clause_ids):
        return abstain(UNVERIFIED)
    cite_clauses = [corpus[i] for i in outcome.clause_ids]

    try:
        text = _safe_explanation(llm.explain(outcome, cite_clauses), outcome)
    except Exception as e:
        log.warning("explain failed: %s", type(e).__name__)
        text = None
    return Assessment(status="answered", verdict=outcome.verdict, payable=outcome.payable, claimed=outcome.claimed,
                      steps=outcome.steps, explanation=text or _template(outcome),
                      citations=[{"clause_id": c.id, "title": c.title, "text": c.text} for c in cite_clauses])
