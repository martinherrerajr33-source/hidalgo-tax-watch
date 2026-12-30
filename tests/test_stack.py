import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from stack_leads import addr_key, stack, where_owner_lives


def prop(cats, prior=1000, exempt="None", mailing="10 ELM ST PHARR, TX 78577", owner="GARZA JUAN", **kw):
    sig = [{"category": c, "label": c, "ref": "1", "date": "11/1/2026", "confidence": "high", "source": "clerk",
            "deceased": False} for c in cats]
    return {"geo_id": "A", "address": "10 ELM ST", "city": "PHARR", "owner": owner, "market_value": 1, "signals": sig,
            "tax": {"prior_year_due": prior, "total_due": prior, "exemptions": exempt, "homestead": False,
                    "owner_mailing": mailing, "owner_name": owner}} | kw


def test_address_and_absentee():
    assert addr_key("817 E. Kelly Avenue") == addr_key("817 E KELLY AVE") != addr_key("817 W KELLY AVE")
    assert where_owner_lives("10 ELM ST", "10 ELM AVE PHARR, TX 78577") == ""
    assert where_owner_lives("10 ELM ST", "PO BOX 5 PHARR, TX 78577") == ""
    assert where_owner_lives("10 ELM ST", "PO BOX 5 CHICAGO, IL 60657") == "Out of state"
    assert where_owner_lives("10 ELM ST", "9 OAK ST HOUSTON, TX 77020") == "Outside the Valley"


def test_stacking_rules():
    assert stack(prop([]), {}, {}) is None                                      # taxes only
    assert stack(prop(["tax_suit", "tax_loan"]), {}, {}) is None                # same reason three ways
    assert stack(prop(["code_lien"]), {}, {})["Reasons"] == 2
    assert stack(prop(["code_lien"], exempt="OVER 65\nDEFERRAL"), {}, {}) is None
    assert stack(prop(["pre_foreclosure"], prior=0), {}, {})["Priority"] == "B"
    assert stack(prop(["mechanics_lien"]), {}, {}) is None
    assert stack(prop(["code_lien"], owner="GARZA HOMES LLC"), {}, {}) is None
    assert stack(prop(["code_lien", "heirship"]), {}, {})["_death"]


def test_extra_list():
    x = {addr_key("10 Elm Street"): {"Code violations": "Pharr"}}
    assert stack(prop([]), x, {})["Why"].count("Code violations") == 1
    assert stack(prop([]), {addr_key("10 Elm St"): {"Code violations": "Donna"}}, {}) is None


def test_government_taking_is_not_distress():
    p = prop(["lis_pendens"])
    assert stack(p, {}, {})["Reasons"] == 2
    p["signals"][0]["parties"] = "HIDALGO COUNTY DRAINAGE DISTRICT NO 1 → GARZA JUAN"
    assert stack(p, {}, {}) is None
    p["signals"][0]["parties"] = "TEXAS STATE OF → GARZA JUAN"
    assert stack(p, {}, {}) is None
