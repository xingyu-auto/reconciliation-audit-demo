"""Self-consistency of the hand-written golden cases (no engine needed).

Guards the answer key itself: every expected value that can be recomputed from the raw inputs
with spec 3.2 arithmetic is recomputed here, so a typo in expected.json fails before it can
be blamed on the engine.
"""

from __future__ import annotations

import hashlib
import tomllib
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal

import pytest

from conftest import GOLDEN_DIR, MATCHED, Golden, canon, golden_cases, golden_params, money, read_csv

D = Decimal
CONFIG_KEYS = {
    "": {"settlement_currency", "lookback_days", "period", "inputs", "coverage", "windows", "matching", "accounts",
         "advisor"},
    "period": {"start", "end", "timezone"},
    "inputs": {"processor", "bank", "ledger"},
    "coverage": {"bank_covers_through", "ledger_covers_through"},
    "windows": {"bank_arrival_days", "ledger_days"},
    "matching": {"amount_tolerance", "bank_keyword", "fuzzy_threshold", "rounding"},
    "accounts": {"clearing", "fees", "refunds", "chargebacks"},
    "advisor": {"provider", "include_text", "timeout_seconds", "model"},
}
TYPE_COMBOS = {("charge", "charge"), ("refund", "refund"), ("adjustment", "dispute"), ("payout", "payout")}
ORIGIN_RULES = {"PRE-1", "PRE-2", "PRE-4"}  # raw-row components (contract 5)


def config(g: Golden) -> dict:
    return tomllib.loads((g.path / "recon.toml").read_text(encoding="utf-8"))


def ledger_rows(g: Golden) -> list[dict]:
    cfg = config(g)
    path = g.path / cfg["inputs"]["ledger"]
    if path.suffix == ".csv":
        return read_csv(path)[1]
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    rows = list(wb.worksheets[0].iter_rows(values_only=True))
    header = [str(h) for h in rows[0]]
    return [dict(zip(header, r)) for r in rows[1:]]


def local_date(ts: str) -> str | None:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/New_York")
    except Exception:  # tzdata missing on this interpreter
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz).date().isoformat()


def test_golden_dir_has_all_a2_cases():
    names = {g.name for g in golden_cases()}
    assert len(names) >= 9, names
    covered = {a for g in golden_cases() for a in g.expected["acceptance"]}
    for item in ("A2-1", "A2-2", "A2-3", "A2-4", "A2-5", "A2-6", "A10"):
        assert item in covered, f"{item} not covered by any golden case in {GOLDEN_DIR}"


@pytest.mark.parametrize("g", golden_params())
def test_config_uses_contract_keys_only(g: Golden):
    cfg = config(g)
    assert set(cfg) <= CONFIG_KEYS[""]
    for section, keys in CONFIG_KEYS.items():
        if section and section in cfg:
            assert set(cfg[section]) <= keys, (section, set(cfg[section]) - keys)
    for required in ("period", "inputs", "windows", "matching", "accounts", "settlement_currency", "lookback_days"):
        assert required in cfg
    for name in cfg["inputs"].values():
        assert (g.path / name).is_file(), name


LIMIT = D(10) ** (15 - 2)  # contract-v1.6 section 1: |amount| < 10^(15 - places); USD has 2 places -> 10^13


def amount_ok(value) -> bool:
    """Valid USD amount: plain decimal (or XLSX number), at most two decimals, |v| < 10^15."""
    if isinstance(value, bool) or value is None:
        return False
    try:
        d = D(repr(value)) if isinstance(value, float) else D(str(value).strip())
    except Exception:
        return False
    if not d.is_finite() or abs(d) >= LIMIT:
        return False
    return d == d.quantize(D("0.01"))


def processor_row_invalid(r: dict) -> bool:
    """Independent PRE-1 judgement for a processor row (spec 3.2/3.3, contract 4 rule 1, contract 1 magnitude)."""
    if not all(amount_ok(r[c]) for c in ("amount", "fee", "net")):
        return True
    amount, fee, net = D(r["amount"]), D(r["fee"]), D(r["net"])
    if net != amount - fee or (r["type"], r["reporting_category"]) not in TYPE_COMBOS:
        return True
    if (r["type"] == "charge") != (amount > 0):
        return True
    return r["type"] == "payout" and not (r["payout_id"] and r["arrival_date"])


@pytest.mark.parametrize("g", golden_params())
def test_processor_rows_are_valid(g: Golden):
    _, rows = read_csv(g.path / "processor.csv")
    comps = {c["id"]: c for c in g.expected["components"]}
    for r in rows:
        if processor_row_invalid(r):
            c = comps.get(f"processor:{r['id']}")
            assert c and (c["status"], c["rule"]) == ("INVALID_RECORD", "PRE-1"), f"{r['id']}: invalid row needs PRE-1"
            continue
        fee = D(r["fee"])
        if r["type"] == "payout":
            assert fee == 0
        assert fee != 0 or r["type"] == "payout", "goldens avoid zero-fee charges/refunds"


@pytest.mark.parametrize("g", golden_params())
def test_out_of_range_amounts_are_invalid(g: Golden):
    """contract-v1.6 R01: any ledger amount with |v| >= 10^13 (or unparseable) is a PRE-1 raw-row component."""
    comps = {c["id"]: c for c in g.expected["components"]}
    for r in ledger_rows(g):
        v = r["amount"]
        try:
            big = not isinstance(v, bool) and v is not None and abs(D(repr(v)) if isinstance(v, float) else D(str(v))) >= LIMIT
        except Exception:
            big = False
        if big:
            c = comps.get(f"ledger:{r['entry_id']}")
            assert c and (c["status"], c["rule"], c["amount"]) == ("INVALID_RECORD", "PRE-1", ""), r["entry_id"]


def derived_component_ids(g: Golden) -> set[str]:
    """Component IDs implied by the raw inputs (spec 4.1, contract 5)."""
    ids: set[str] = set()
    for r in read_csv(g.path / "processor.csv")[1]:
        if processor_row_invalid(r):  # raw-row component, no # suffix (contract 5)
            ids.add(f"processor:{r['id']}")
            continue
        cat = r["reporting_category"]
        if cat in ("charge", "refund"):
            ids.add(f"processor:{r['id']}#principal")
            if D(r["fee"]) != 0:
                ids.add(f"processor:{r['id']}#fee")
        else:
            ids.add(f"processor:{r['id']}#{cat}")
    bank_header, bank = read_csv(g.path / "bank.csv")
    ids |= _same_id_components("bank", "bank_ref", bank)
    ids |= _same_id_components("ledger", "entry_id", ledger_rows(g))
    return ids


def _same_id_components(source: str, key: str, rows: list[dict]) -> set[str]:
    by_id = defaultdict(list)
    for r in rows:
        by_id[str(r[key])].append(r)
    out = set()
    for rid, group in by_id.items():
        distinct = {canon({k: str(v) for k, v in r.items()}) for r in group}
        if len(distinct) == 1:
            out.add(f"{source}:{rid}")
        else:  # ID_CONFLICT: one raw-row component per row (contract 5)
            for r in group:
                h = hashlib.sha256(canon({k: ("" if v is None else str(v)) for k, v in r.items()})).hexdigest()[:8]
                out.add(f"{source}:{rid}~{h}")
    return out


@pytest.mark.parametrize("g", golden_params())
def test_every_raw_row_has_exactly_the_expected_components(g: Golden):
    expected_ids = [c["id"] for c in g.expected["components"]]
    assert len(expected_ids) == len(set(expected_ids)), "duplicate component ids in expected.json"
    assert set(expected_ids) == derived_component_ids(g)


@pytest.mark.parametrize("g", golden_params())
def test_component_fields_follow_contract(g: Golden):
    exp = g.expected
    proc = {r["id"]: r for r in read_csv(g.path / "processor.csv")[1]}
    bank = {r["bank_ref"]: r for r in read_csv(g.path / "bank.csv")[1]}
    ledger = {str(r["entry_id"]): r for r in ledger_rows(g)}
    natural = {"payout": "bank", "bank_line": "bank", "principal": "ledger", "fee": "ledger", "dispute": "ledger",
               "ledger_entry": "ledger"}
    for c in exp["components"]:
        cid, kind = c["id"], c["kind"]
        assert c["rule"], f"{cid}: rule is mandatory"
        if c["rule"] in ORIGIN_RULES:
            assert kind == "" and c["layer"] == "none", cid
            continue
        if c["rule"] == "PRE-3":
            assert c["layer"] == "none", cid
        else:
            assert c["layer"] == natural[kind], cid
        source, rest = cid.split(":", 1)
        if source == "processor":
            rid, suffix = rest.split("#")
            r = proc[rid]
            assert suffix == kind
            value = {"principal": r["amount"], "fee": r["fee"], "dispute": r["net"], "payout": r["amount"]}[kind]
            assert c["amount"] == money(value), cid
            ld = local_date(r["created"])
            if ld:
                assert c["local_date"] == ld, cid
        elif source == "bank":
            assert kind == "bank_line" and c["amount"] == money(bank[rest]["amount"])
            assert c["local_date"] == bank[rest]["date"]
        else:
            assert kind == "ledger_entry"
            if isinstance(ledger[rest]["amount"], str):
                assert c["amount"] == money(ledger[rest]["amount"]), cid
        if c["status"] not in ("AMOUNT_MISMATCH", "PARTIAL_PAYMENT"):
            assert c["diff"] == "", cid


@pytest.mark.parametrize("g", golden_params())
def test_matched_groups_balance(g: Golden):
    """Each group satisfies spec 3.2 when matched, or has diff = actual - expected when not."""
    comps = {c["id"]: c for c in g.expected["components"]}
    groups = defaultdict(list)
    for c in comps.values():
        if c["group"]:
            groups[c["group"]].append(c)
    for name, members in groups.items():
        kinds = Counter(m["kind"] for m in members)
        statuses = {m["status"] for m in members}
        assert len(statuses) == 1, (name, statuses)
        status = statuses.pop()
        if "payout" in kinds:
            payout = sum(D(m["amount"]) for m in members if m["kind"] == "payout")
            bank = sum(D(m["amount"]) for m in members if m["kind"] == "bank_line")
            actual_diff = bank - (-payout)
        elif "fee" in kinds:
            fees = sum(D(m["amount"]) for m in members if m["kind"] == "fee")
            entries = [D(m["amount"]) for m in members if m["kind"] == "ledger_entry"]
            if status == "FEE_UNRECORDED":
                assert not entries
                continue
            actual_diff = sum(entries) - (-fees)
        else:
            proc = sum(D(m["amount"]) for m in members if m["id"].startswith("processor:"))
            led = sum(D(m["amount"]) for m in members if m["kind"] == "ledger_entry")
            actual_diff = led - proc
        if status in MATCHED or status == "TIMING_CUTOFF":  # TIMING_CUTOFF groups balance, diff stays empty
            assert actual_diff == 0, name
            assert {m["diff"] for m in members} == {""}, name
        else:
            assert {m["diff"] for m in members} == {money(actual_diff)}, name


@pytest.mark.parametrize("g", golden_params())
def test_payout_composition_items(g: Golden):
    rows = read_csv(g.path / "processor.csv")[1]
    comps = {c["id"]: c for c in g.expected["components"]}
    period = config(g)["period"]

    def in_period(r: dict) -> bool:  # spec 4.5: only payouts of this period are checked
        return period["start"] <= comps[f"processor:{r['id']}#payout"]["local_date"] <= period["end"]

    items = []
    for p in sorted((r for r in rows if r["type"] == "payout" and in_period(r)), key=lambda r: r["id"]):
        members = [r for r in rows if r["payout_id"] == p["payout_id"] and r["type"] != "payout"]
        net_sum = sum((D(m["net"]) for m in members), D(0))
        diff = -D(p["amount"]) - net_sum
        items.append({"payout_component": f"processor:{p['id']}#payout", "member_count": len(members),
                      "member_net_sum": money(net_sum), "payout_amount": money(p["amount"]), "diff": money(diff),
                      "result": "PASS" if diff == 0 else "FAIL"})
    pc = g.expected["summary"]["payout_composition"]
    assert pc["items"] == items
    assert pc["checked"] == len(items) and pc["failed"] == sum(i["result"] == "FAIL" for i in items)
    for e in g.expected["exceptions"]:
        if e["type"] == "COMPOSITION_MISMATCH":
            item = next(i for i in items if i["payout_component"] == e["component_ids"][0])
            assert e["diff"] == item["diff"] and e["layer"] == "bank" and e["rule"] == "C-1"
            assert e["detail"]["member_net_sum"] == item["member_net_sum"]
            assert len(e["detail"]["members"]) == item["member_count"]


@pytest.mark.parametrize("g", golden_params())
def test_exceptions_and_summary_agree_with_components(g: Golden):
    exp = g.expected
    comps = {c["id"]: c for c in exp["components"]}
    for e in exp["exceptions"]:
        assert e["component_ids"] == sorted(e["component_ids"])
        members = [comps[i] for i in e["component_ids"]]
        if e["type"] == "COMPOSITION_MISMATCH" or (e["type"] == "DUPLICATE" and e["rule"] == "PRE-2"):
            continue
        assert {m["status"] for m in members} == {e["type"]}, e
        assert {m["rule"] for m in members} == {e["rule"]}, e
        assert {m["layer"] for m in members} == {e["layer"]}, e
        assert {m["diff"] for m in members} == {e["diff"]}, e
    s = exp["summary"]
    assert s["counts_by_status"] == dict(sorted(Counter(c["status"] for c in exp["components"]).items()))
    assert s["exceptions"]["count"] == len(exp["exceptions"])
    assert s["exceptions"]["by_type"] == dict(Counter(e["type"] for e in exp["exceptions"]))
    diffs = [D(e["diff"]) for e in exp["exceptions"] if e["diff"]]
    assert s["exceptions"]["net_diff"] == money(sum(diffs, D(0)))
    assert s["exceptions"]["abs_diff"] == money(sum((abs(d) for d in diffs), D(0)))
    assert s["invalid_record_count"] == s["counts_by_status"].get("INVALID_RECORD", 0)
    assert s["currency_mismatch_count"] == s["counts_by_status"].get("CURRENCY_MISMATCH", 0)


@pytest.mark.parametrize("g", golden_params())
def test_proposed_adjustments_follow_spec_5(g: Golden):
    comps = {c["id"]: c for c in g.expected["components"]}
    proc = {r["id"]: r for r in read_csv(g.path / "processor.csv")[1]}
    accounts = config(g)["accounts"]
    for e in g.expected["exceptions"]:
        adj = e["proposed_adjustment"]
        if e["type"] not in ("FEE_UNRECORDED", "REFUND_UNRECORDED", "DISPUTE_UNRECORDED"):
            assert adj is None
            continue
        assert set(adj) == {"entry_date", "debit_account", "credit_account", "amount", "memo", "source_refs"}
        assert adj["credit_account"] == accounts["clearing"]
        assert adj["source_refs"] == sorted(e["component_ids"])
        rows = [proc[i.split(":")[1].split("#")[0]] for i in e["component_ids"]]
        if e["type"] == "FEE_UNRECORDED":
            payout_id = rows[0]["payout_id"]
            payout = next((r for r in proc.values() if r["type"] == "payout" and r["payout_id"] == payout_id), None)
            assert adj["debit_account"] == accounts["fees"]
            assert adj["amount"] == money(sum(D(r["fee"]) for r in rows))
            assert adj["memo"] == f"Stripe fees for payout {payout_id}"
            if payout is not None:
                assert adj["entry_date"] == comps[f"processor:{payout['id']}#payout"]["local_date"]
            else:  # contract-v1.6 Q33: payout row missing -> latest member local date
                assert adj["entry_date"] == max(comps[i]["local_date"] for i in e["component_ids"])
        elif e["type"] == "REFUND_UNRECORDED":
            (r,) = rows
            assert adj["debit_account"] == accounts["refunds"]
            assert adj["amount"] == money(abs(D(r["amount"])))
            assert adj["memo"] == f"Refund {r['source_id']}"
            assert adj["entry_date"] == comps[e["component_ids"][0]]["local_date"]
        else:
            (r,) = rows
            assert adj["debit_account"] == accounts["chargebacks"]
            assert adj["amount"] == money(abs(D(r["net"])))
            assert adj["memo"] == f"Dispute {r['source_id']}: amount {money(abs(D(r['amount'])))} + fee {money(r['fee'])}"
            assert adj["entry_date"] == comps[e["component_ids"][0]]["local_date"]


def test_g02_differs_from_g01_only_in_composition():
    g1, g2 = (next(g for g in golden_cases() if g.name.startswith(p)) for p in ("G01_", "G02_"))
    assert (g1.path / "bank.csv").read_bytes() == (g2.path / "bank.csv").read_bytes()
    bank1 = [c for c in g1.expected["components"] if c["layer"] == "bank"]
    bank2 = [c for c in g2.expected["components"] if c["layer"] == "bank"]
    assert bank1 == bank2
