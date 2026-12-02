"""The verifier must tie each value to its field, not just find the number anywhere in the clause."""
from decimal import Decimal as D

from app.engine import Facts
from app.ingest import Clause
from app.schemas import Cited, Rules, SubLimit
from app.verify import verify
from datetime import date


def cl(cid, text, kind="policy"):
    return Clause(cid, cid.split(":")[0], kind, date(2023, 1, 1), cid, text)


SI = cl("p:1", "The Sum Insured under this policy is Rs. 5,00,000 per policy year.")
SPECIFIC = cl("p:2", "Cataract and hernia are covered only after 24 months of continuous coverage.")
PED = cl("p:3", "Pre-existing diseases are covered after 48 months of continuous coverage.")
ROOM = cl("p:4", "Room rent is limited to Rs. 5,000 per day. Cataract surgery is payable up to Rs. 40,000 per eye.")
F = Facts(procedure="cataract surgery", diagnosis="cataract", pre_existing=True, coverage_months=30)
IRDAI = cl("irdai:1", "The waiting period for pre-existing diseases cannot exceed 36 months of continuous coverage.", "irdai")
ALL = {c.id: c for c in (SI, SPECIFIC, PED, ROOM, IRDAI)}


def rules(**kw):
    return Rules(sum_insured=Cited(value=D(500000), clause_id="p:1"), **kw)


def test_correct_values_pass():
    r = rules(waiting_period_months=Cited(value=D(24), clause_id="p:2"), ped_waiting_months=Cited(value=D(48), clause_id="p:3"),
              room_rent_cap_per_day=Cited(value=D(5000), clause_id="p:4"))
    assert verify(r, F, ALL) == []


def test_specific_wait_cannot_pose_as_ped_wait():
    assert verify(rules(ped_waiting_months=Cited(value=D(24), clause_id="p:2")), F, ALL)


def test_wrong_unit_rejected():
    # 5,000 is a rupee amount, not months
    assert verify(rules(waiting_period_months=Cited(value=D(5000), clause_id="p:4")), F, ALL)


def test_room_cap_cannot_take_sub_limit_amount():
    assert verify(rules(room_rent_cap_per_day=Cited(value=D(40000), clause_id="p:4")), F, ALL)


def test_sub_limit_amount_must_share_sentence_with_procedure():
    ok = rules(sub_limit=SubLimit(procedure="cataract", amount=D(40000), clause_id="p:4"))
    bad = rules(sub_limit=SubLimit(procedure="cataract", amount=D(5000), clause_id="p:4"))
    assert verify(ok, F, ALL) == [] and verify(bad, F, ALL)


def test_lakh_amounts():
    c = {"p:9": cl("p:9", "Sum insured: 5 lakh per policy year.")}
    assert verify(Rules(sum_insured=Cited(value=D(500000), clause_id="p:9")), F, c) == []


def test_repair_replaces_irdai_value_put_in_policy_field():
    from app.verify import repair
    bad = rules(ped_waiting_months=Cited(value=D(36), clause_id="irdai:1"))
    fixed = repair(bad, ALL)
    assert fixed.ped_waiting_months.value == D(48) and fixed.ped_waiting_months.clause_id == "p:3"
    assert verify(fixed, F, ALL) == []


def test_repair_leaves_ambiguous_fields_to_abstain():
    from app.verify import repair
    two = {**ALL, "p:7": cl("p:7", "Pre-existing diseases are covered after 24 months for the silver plan.")}
    bad = rules(ped_waiting_months=Cited(value=D(36), clause_id="irdai:1"))
    assert verify(repair(bad, two), F, two)
