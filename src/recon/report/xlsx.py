"""report.xlsx: Summary, Matches, Exceptions, Review and Audit sheets (contract section 13).

Every str value is written as a text cell (never a formula), including strings starting with
'=', '+', '-' or '@'. Amounts are numbers formatted '#,##0.00'. Sheets above WRITE_ONLY_ROWS
rows are streamed with openpyxl write-only worksheets.
"""

from __future__ import annotations

import os
from copy import copy
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from recon.models import Component, ExceptionRecord, EXCEPTION_STATUSES

WRITE_ONLY_ROWS = 5000
SHEETS = ("Summary", "Matches", "Exceptions", "Review", "Audit")
KPI_HEADER = ["Layer", "Total", "Matched", "Exceptions", "Out of scope", "Out of period", "Cleared ratio"]
MATCH_COLUMNS = ["component_id", "layer", "source", "kind", "local_date", "amount", "status", "rule",
                 "match_group", "diff", "flags"]
EXCEPTION_COLUMNS = ["Priority", "exception_id", "exception_type", "layer", "rule", "component_ids", "diff",
                     "adjustment_amount", "advisor_category", "suggested_action", "evidence_text"]
REVIEW_COLUMNS = ["exception_id", "decision", "reviewer", "reason", "seq"]
AUDIT_COLUMNS = ["seq", "ts_utc", "actor", "event_type", "object_id", "hash"]
MONEY_COLUMNS = frozenset({"amount", "diff", "adjustment_amount"})
EVIDENCE_LIMIT = 200

PRIORITY = {
    "High": ("COMPOSITION_MISMATCH", "MISSING_IN_BANK", "MISSING_IN_PROCESSOR", "AMOUNT_MISMATCH",
             "DISPUTE_UNRECORDED"),
    "Medium": ("FEE_UNRECORDED", "REFUND_UNRECORDED", "PARTIAL_PAYMENT", "MISSING_IN_LEDGER", "DUPLICATE",
               "ID_CONFLICT"),
    "Low": ("AMBIGUOUS", "TIMING_CUTOFF", "CURRENCY_MISMATCH", "INVALID_RECORD", "WINDOW_INCOMPLETE"),
}
PRIORITY_OF = {t: level for level, types in PRIORITY.items() for t in types}
PRIORITY_RANK = {"High": 0, "Medium": 1, "Low": 2}

MONEY_FORMAT = "#,##0.00"
PERCENT_FORMAT = "0.00%"
FONT_FAMILY = "Segoe UI"
FONT_TITLE = Font(name=FONT_FAMILY, size=14, bold=True, color="FFFFFF")
FONT_META = Font(name=FONT_FAMILY, size=9.5, color="333333")
FONT_SECTION = Font(name=FONT_FAMILY, size=11, bold=True, color="1F4E78")
FONT_KPI_LABEL = Font(name=FONT_FAMILY, size=9, bold=True, color="1F4E78")
FONT_KPI_VALUE = Font(name=FONT_FAMILY, size=14, bold=True, color="1F1F1F")
FONT_KPI_ALERT = Font(name=FONT_FAMILY, size=14, bold=True, color="9C0006")
FONT_HEADER = Font(name=FONT_FAMILY, size=10, bold=True, color="FFFFFF")
FONT_BODY = Font(name=FONT_FAMILY, size=10, color="1F1F1F")
FILL_BANNER = PatternFill(fill_type="solid", start_color="1F4E78", end_color="1F4E78")
FILL_META = PatternFill(fill_type="solid", start_color="EAF1F8", end_color="EAF1F8")
FILL_HEADER = PatternFill(fill_type="solid", start_color="1F4E78", end_color="1F4E78")
FILL_KPI = PatternFill(fill_type="solid", start_color="F2F4F8", end_color="F2F4F8")
PRIORITY_FILLS = {
    "High": PatternFill(fill_type="solid", start_color="FFC7CE", end_color="FFC7CE"),
    "Medium": PatternFill(fill_type="solid", start_color="FFEB9C", end_color="FFEB9C"),
    "Low": PatternFill(fill_type="solid", start_color="EDEDED", end_color="EDEDED"),
}
_THIN = Side(style="thin", color="D9D9D9")
BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
ALIGN_LEFT = Alignment(horizontal="left", vertical="center")
ALIGN_HEADER = Alignment(horizontal="center", vertical="center", wrap_text=True)
ALIGN_BANNER = Alignment(horizontal="left", vertical="center", indent=1)


@dataclass
class ReportData:
    summary: dict[str, Any]
    components: list[Component]
    exceptions: list[ExceptionRecord]
    advice: dict[str, dict[str, str]]       # exception_id -> advice row
    audit_rows: list[tuple]                 # seq, ts_utc, actor, event_type, object_id, hash
    money: Any                              # Decimal -> canonical string
    run_id: str


# ---------------------------------------------------------------- cell helpers


def _number(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _set(cell, value: Any, font: Font = FONT_BODY, fmt: str | None = None, fill: PatternFill | None = None,
         border: Border | None = BORDER, align: Alignment | None = None):
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"  # text, never a formula
    # Registering a style is slow in openpyxl (hashes every attribute); reuse one style array per combination.
    cache = _style_cache(cell.parent.parent)
    key = (id(font), fmt, id(fill), id(border), id(align))
    template = cache.get(key)
    if template is None:
        cell.font = font
        if fmt:
            cell.number_format = fmt
        if fill is not None:
            cell.fill = fill
        if border is not None:
            cell.border = border
        if align is not None:
            cell.alignment = align
        cache[key] = copy(cell._style)
    else:
        cell._style = copy(template)
    return cell


def _style_cache(wb: Workbook) -> dict:
    cache = getattr(wb, "_recon_style_cache", None)
    if cache is None:
        cache = {}
        wb._recon_style_cache = cache  # type: ignore[attr-defined]
    return cache


Spec = tuple  # (value, font, fmt, fill, align)


class _Writer:
    """Appends styled rows to a normal or write-only worksheet."""

    def __init__(self, wb: Workbook, title: str, write_only: bool):
        self.write_only = write_only
        self.ws = wb.create_sheet(title)
        self.next_row = 1
        self.ws.sheet_view.showGridLines = False

    def width(self, col: int, width: float) -> None:
        self.ws.column_dimensions[get_column_letter(col)].width = width

    def append(self, cells: list[Spec | None], height: float | None = None) -> int:
        row = self.next_row
        if self.write_only:
            out: list[Any] = []
            for spec in cells:
                if spec is None:
                    out.append(None)
                else:
                    value, font, fmt, fill, align = spec
                    out.append(_set(WriteOnlyCell(self.ws), value, font, fmt, fill,
                                    None if fill is FILL_BANNER or fill is FILL_META else BORDER, align))
            self.ws.append(out)
        else:
            for i, spec in enumerate(cells, start=1):
                if spec is not None:
                    value, font, fmt, fill, align = spec
                    _set(self.ws.cell(row=row, column=i), value, font, fmt, fill,
                         None if fill is FILL_BANNER or fill is FILL_META else BORDER, align)
            if height:
                self.ws.row_dimensions[row].height = height
        self.next_row += 1
        return row

    def merge(self, ref: str) -> None:
        if not self.write_only:
            self.ws.merge_cells(ref)


class _Table:
    """Header plus data rows with shared styling, freeze panes and an auto filter."""

    def __init__(self, wb: Workbook, title: str, columns: list[str], write_only: bool, widths: dict[str, int]):
        self.w = _Writer(wb, title, write_only)
        self.columns = columns
        for i, col in enumerate(columns, start=1):
            self.w.width(i, widths.get(col, 16))
        self.w.ws.freeze_panes = "A2"
        self.w.append([(c, FONT_HEADER, None, FILL_HEADER, ALIGN_HEADER) for c in columns])

    def row(self, values: list[Any], fill: PatternFill | None = None) -> None:
        cells: list[Spec | None] = []
        for col, value in zip(self.columns, values):
            fmt = MONEY_FORMAT if col in MONEY_COLUMNS and isinstance(value, float) else None
            cells.append((value, FONT_BODY, fmt, fill, ALIGN_LEFT))
        self.w.append(cells)

    def finish(self) -> None:
        last = get_column_letter(len(self.columns))
        self.w.ws.auto_filter.ref = f"A1:{last}{max(self.w.next_row - 1, 1)}"


# ---------------------------------------------------------------- sheets


def _summary_sheet(wb: Workbook, data: ReportData, write_only: bool) -> None:
    s = data.summary
    w = _Writer(wb, "Summary", write_only)
    w.ws.freeze_panes = "A4"  # before any row: write-only sheets fix their view on the first append
    for col, width in enumerate((24, 14, 14, 14, 14, 14, 14), start=1):
        w.width(col, width)
    period = s["period"]
    w.append([("Payout, Bank and Ledger Reconciliation", FONT_TITLE, None, FILL_BANNER, ALIGN_BANNER)]
             + [("", FONT_TITLE, None, FILL_BANNER, None)] * 6, height=30)
    w.merge("A1:G1")
    w.append([(f"Period {period['start']} to {period['end']} ({period['timezone']})  |  run {data.run_id}  |  "
               f"{s['contract_version']}", FONT_META, None, FILL_META, ALIGN_LEFT)]
             + [("", FONT_META, None, FILL_META, None)] * 6)
    w.merge("A2:G2")
    w.append([(f"results_digest {s['results_digest']}", FONT_META, None, FILL_META, ALIGN_LEFT)]
             + [("", FONT_META, None, FILL_META, None)] * 6)
    w.merge("A3:G3")
    w.append([])

    # KPI cards: each card is one figure with one basis; no mixed bases.
    exc = s["exceptions"]
    comp = s["checks"]["payout_composition"]
    cards = [
        ("Exceptions", exc["count"], "0", exc["count"] > 0),
        ("Bank cleared", float(Decimal(s["layers"]["bank"]["cleared_ratio"])), PERCENT_FORMAT, False),
        ("Ledger cleared", float(Decimal(s["layers"]["ledger"]["cleared_ratio"])), PERCENT_FORMAT, False),
        ("Net diff", float(Decimal(exc["net_diff"])), MONEY_FORMAT, Decimal(exc["net_diff"]) != 0),
        ("Abs diff", float(Decimal(exc["abs_diff"])), MONEY_FORMAT, Decimal(exc["abs_diff"]) != 0),
        ("Composition failed", comp["failed"], "0", comp["failed"] > 0),
    ]
    w.append([(label, FONT_KPI_LABEL, None, FILL_KPI, ALIGN_HEADER) for label, _, _, _ in cards])
    w.append([(value, FONT_KPI_ALERT if alert else FONT_KPI_VALUE, fmt, FILL_KPI, ALIGN_HEADER)
              for _, value, fmt, alert in cards], height=28)
    w.append([])

    def section(title: str) -> None:
        w.append([(title, FONT_SECTION, None, None, None)])

    def table(header: list[str], rows: list[list[Any]], fmts: dict[int, str] | None = None) -> None:
        w.append([(h, FONT_HEADER, None, FILL_HEADER, ALIGN_HEADER) for h in header])
        for values in rows:
            w.append([(v, FONT_BODY, (fmts or {}).get(i) if isinstance(v, float) else None, None, ALIGN_LEFT)
                      for i, v in enumerate(values, start=1)])
        w.append([])

    section("Components by layer (total = matched + exceptions + out of scope + out of period)")
    kpi_rows = []
    for layer in ("bank", "ledger"):
        L = s["layers"][layer]
        kpi_rows.append([layer, L["total"], L["matched"], L["exceptions"], L["out_of_scope"], L["out_of_period"],
                         float(Decimal(L["cleared_ratio"]))])
    table(KPI_HEADER, kpi_rows, {7: PERCENT_FORMAT})
    none = s["layers"]["none"]
    table(["Pre-processing", "Total", "Exceptions"], [["none", none["total"], none["exceptions"]]])

    section("Amounts by layer and source (own sign convention, not summed across sources)")
    amount_rows = [[layer, source, v["count"], float(Decimal(v["amount"]))]
                   for layer, sources in s["by_layer_source"].items() for source, v in sources.items()]
    table(["Layer", "Source", "Count", "Amount"], amount_rows, {4: MONEY_FORMAT})

    section("Differences (per exception, AMOUNT_MISMATCH / PARTIAL_PAYMENT / COMPOSITION_MISMATCH)")
    table(["Measure", "Amount"], [["Net diff", float(Decimal(exc["net_diff"]))],
                                   ["Abs diff", float(Decimal(exc["abs_diff"]))]], {2: MONEY_FORMAT})
    section("Exceptions by type")
    table(["Type", "Count"], [[t, n] for t, n in exc["by_type"].items()])

    section("Payout composition check (sum of member net = -payout amount)")
    table(["Payout", "Members", "Member net", "Payout amount", "Diff", "Result"],
          [[i["payout_component"], i["member_count"], float(Decimal(i["member_net_sum"])),
            float(Decimal(i["payout_amount"])), float(Decimal(i["diff"])), i["result"]] for i in comp["items"]],
          {3: MONEY_FORMAT, 4: MONEY_FORMAT, 5: MONEY_FORMAT})

    adv = s.get("advisor")
    if adv:
        section("Advisor (suggestions only; never changes results)")
        table(["Provider", "Model", "Prompt", "Requested", "Suggested", "Invalid", "Error"],
              [[adv["provider"], adv["model"], adv["prompt_version"], adv["requested"], adv["suggested"],
                adv["invalid"], adv["error"]]])


def _matches_sheet(wb: Workbook, data: ReportData, write_only: bool) -> None:
    rows = [c for c in data.components if c.status not in EXCEPTION_STATUSES]
    rows.sort(key=lambda c: c.cid)
    t = _Table(wb, "Matches", MATCH_COLUMNS, write_only,
               {"component_id": 40, "status": 20, "match_group": 18, "flags": 16, "local_date": 12})
    for c in rows:
        t.row([c.cid, c.layer, c.source, c.kind, c.local_date.isoformat() if c.local_date else "",
               _number(c.amount), c.status.value, c.rule, c.match_group, _number(c.diff),
               ";".join(sorted(c.flags))])
    t.finish()


def _evidence(comps: list[Component]) -> str:
    """Customer, description and memo of each related raw row (once per row), joined and truncated."""
    parts: list[str] = []
    seen: set[int] = set()
    for c in comps:  # component ID order
        if id(c.row) in seen:
            continue
        seen.add(id(c.row))
        parts.extend(v for v in (c.row.customer_text, c.row.free_text) if v)
    return " | ".join(parts)[:EVIDENCE_LIMIT]


def _exceptions_sheet(wb: Workbook, data: ReportData, write_only: bool) -> None:
    by_id = {c.cid: c for c in data.components}

    def key(e: ExceptionRecord):
        level = PRIORITY_OF.get(e.exception_type, "Low")
        return (PRIORITY_RANK[level], -abs(e.diff or Decimal(0)), e.exception_id)

    ordered = sorted(data.exceptions, key=key)
    t = _Table(wb, "Exceptions", EXCEPTION_COLUMNS, write_only,
               {"exception_id": 18, "exception_type": 22, "component_ids": 44, "evidence_text": 60,
                "advisor_category": 20, "suggested_action": 28, "Priority": 10})
    for e in ordered:
        level = PRIORITY_OF.get(e.exception_type, "Low")
        advice = data.advice.get(e.exception_id, {})
        adj = e.proposed_adjustment
        comps = [by_id[cid] for cid in sorted(e.component_ids) if cid in by_id]
        t.row([level, e.exception_id, e.exception_type, e.layer, e.rule, ";".join(sorted(e.component_ids)),
               _number(e.diff), float(Decimal(adj["amount"])) if adj else None,
               advice.get("category", ""), advice.get("suggested_action", ""), _evidence(comps)],
              fill=PRIORITY_FILLS[level])
    t.finish()


def _review_sheet(wb: Workbook, write_only: bool) -> None:
    t = _Table(wb, "Review", REVIEW_COLUMNS, write_only, {"exception_id": 18, "reason": 50})
    t.finish()


def _audit_sheet(wb: Workbook, data: ReportData, write_only: bool) -> None:
    t = _Table(wb, "Audit", AUDIT_COLUMNS, write_only,
               {"seq": 8, "ts_utc": 28, "actor": 18, "event_type": 22, "object_id": 40, "hash": 66})
    for seq, ts, actor, event_type, object_id, digest in data.audit_rows:
        t.row([seq, ts, actor, event_type, object_id, digest])
    t.finish()


def write_report(path: Path, data: ReportData) -> None:
    # openpyxl write-only mode is per workbook: any sheet above the limit streams them all.
    big = max(len(data.components), len(data.exceptions), len(data.audit_rows)) > WRITE_ONLY_ROWS
    wb = Workbook(write_only=big)
    if not big:
        wb.remove(wb.active)
    _summary_sheet(wb, data, big)
    _matches_sheet(wb, data, big)
    _exceptions_sheet(wb, data, big)
    _review_sheet(wb, big)
    _audit_sheet(wb, data, big)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    try:
        wb.save(tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _rewrite_table_sheet(ws: Any, columns: list[str], rows: list[list[Any]], widths: dict[str, int]) -> None:
    if ws.max_row > 0:
        ws.delete_rows(1, ws.max_row)
    ws.sheet_view.showGridLines = False
    ws.freeze_panes = "A2"
    for i, col in enumerate(columns, start=1):
        ws.column_dimensions[get_column_letter(i)].width = widths.get(col, 16)
        _set(ws.cell(row=1, column=i), col, FONT_HEADER, None, FILL_HEADER, BORDER, ALIGN_HEADER)
    for r_idx, values in enumerate(rows, start=2):
        for c_idx, value in enumerate(values, start=1):
            _set(ws.cell(row=r_idx, column=c_idx), value, FONT_BODY, None, None, BORDER, ALIGN_LEFT)
    last = get_column_letter(len(columns))
    ws.auto_filter.ref = f"A1:{last}{max(len(rows) + 1, 1)}"


def refresh_review_and_audit(path: Path, review_rows: list[dict[str, Any]], audit_rows: list[tuple]) -> None:
    """Refresh only the Review and Audit sheets of an existing report.xlsx atomically."""
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    try:
        wb = load_workbook(path)
        try:
            review_data = [
                [r["exception_id"], r["decision"], r["reviewer"], r["reason"], r["seq"]]
                for r in sorted(review_rows, key=lambda x: x["exception_id"])
            ]
            _rewrite_table_sheet(wb["Review"], REVIEW_COLUMNS, review_data, {"exception_id": 18, "reason": 50})
            audit_data = [[seq, ts, actor, event_type, object_id, digest] for seq, ts, actor, event_type, object_id, digest in audit_rows]
            _rewrite_table_sheet(
                wb["Audit"],
                AUDIT_COLUMNS,
                audit_data,
                {"seq": 8, "ts_utc": 28, "actor": 18, "event_type": 22, "object_id": 40, "hash": 66},
            )
            wb.save(tmp)
        finally:
            wb.close()
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
