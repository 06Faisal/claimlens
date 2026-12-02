"""Real wordings defer limits to the policy schedule; user-entered schedule values must price the claim."""
from datetime import date
from decimal import Decimal as D

from app.engine import Facts
from app.ingest import load_corpus
from app.llm import LLMError
from app.mock_llm import MockLLM
from app.pipeline import assess
from app.schemas import AssessRequest, Cited, Rules
from app.upload import clauses_from_chunks

WORDING = ["Room rent: if the room rent rate exceeds the limit opted, our liability is restricted to the same proportion "
           "except for medicines and consumables.", "Pre-existing diseases are excluded until the expiry of the number of "
           "months specified in the Policy Schedule."]
FACTS = Facts(procedure="knee replacement", diagnosis="osteoarthritis", pre_existing=False, coverage_months=0)


class NoSumInsured(MockLLM):
    def extract_rules(self, facts, clauses):
        raise LLMError("sum insured not found")


def req(**sch):
    return AssessRequest(policy_id="upload-abc123", policy_chunks=WORDING, description="knee replacement", pre_existing=False,
                         policy_start_date=date(2024, 6, 1), claim_date=date(2025, 6, 1), continuous_coverage_months=40,
                         room_rent_per_day=D(8000), room_days=5, associated_charges=D(120000), other_charges=D(160000),
                         non_payable_charges=D(0), schedule=sch or None)


def corpus():
    return {**load_corpus(), **clauses_from_chunks(WORDING, "upload-abc123")}


def test_wording_alone_abstains_with_hint():
    a = assess(req(), corpus(), NoSumInsured(FACTS, None))
    assert a.status == "abstained" and "schedule" in a.reason


def test_schedule_values_price_the_claim():
    a = assess(req(sum_insured=500000, room_rent_limit_per_day=5000), corpus(), NoSumInsured(FACTS, None))
    assert a.status == "answered" and a.payable == D("260000.00")
    assert any(c["clause_id"] == "upload-abc123:schedule" for c in a.citations)


def test_schedule_overrides_model_and_zero_means_none():
    model = MockLLM(FACTS, Rules(sum_insured=Cited(value=D(300000), clause_id="upload-abc123:s1"),
                                 copay_percent=Cited(value=D(20), clause_id="upload-abc123:s1")))
    a = assess(req(sum_insured=500000, copay_percent=0), corpus(), model)
    # model's (unverifiable) values replaced: no co-pay, 5 lakh cap, no room cap -> full 320k
    assert a.status == "answered" and a.payable == D("320000.00")


def test_schedule_ped_wait_capped_by_irdai():
    a = assess(AssessRequest(**{**req(sum_insured=500000, ped_waiting_months=48).model_dump(), "pre_existing": True}),
               corpus(), NoSumInsured(Facts(**{**FACTS.model_dump(), "pre_existing": True}), None))
    # schedule says 48, IRDAI caps at 36 (applied in code); 40 months covered -> waiting period is over
    assert a.status == "answered" and a.verdict != "rejected"
    assert any(c["clause_id"] == "irdai-2024-master:1" for c in a.citations)


def test_schedule_ped_wait_rejects_inside_cap():
    r = req(sum_insured=500000, ped_waiting_months=48).model_dump()
    r.update(pre_existing=True, continuous_coverage_months=30)
    a = assess(AssessRequest(**r), corpus(), NoSumInsured(Facts(**{**FACTS.model_dump(), "pre_existing": True}), None))
    assert a.status == "answered" and a.verdict == "rejected"
