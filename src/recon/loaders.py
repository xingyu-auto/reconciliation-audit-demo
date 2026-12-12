"""Input loading: CSV/XLSX reading, structural checks and row-level validation."""

from __future__ import annotations

import csv
import io
import math
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from recon.models import RawRow
from recon.normalize import (
    CURRENCY_RE,
    minor_units,
    check_magnitude,
    parse_amount,
    parse_local_date,
    parse_timestamp_local_date,
    quantum,
    sha256_hex,
)

REQUIRED_COLUMNS = {
    "processor": ("id", "created", "type", "reporting_category", "amount", "fee", "net", "currency"),
    "bank": ("date", "description", "amount", "bank_ref"),
    "ledger": ("entry_id", "date", "type", "ref_no", "customer", "account", "amount", "currency", "memo"),
}
OPTIONAL_COLUMNS = {
    "processor": ("source_id", "payout_id", "arrival_date", "customer_name", "invoice_ref", "description"),
    "bank": ("balance",),
    "ledger": (),
}

PROCESSOR_COMBOS = {
    ("charge", "charge"): "charge",
    ("refund", "refund"): "refund",
    ("adjustment", "dispute"): "dispute",
    ("payout", "payout"): "payout",
}
LEDGER_TYPES = frozenset({"Payment", "Refund", "Expense", "Journal"})
FLOAT_EPSILON = Decimal("1e-9")


class InputError(Exception):
    """Structural input problems: list of (file, line or None, message)."""

    def __init__(self, errors: list[tuple[str, int | None, str]]):
        super().__init__(f"{len(errors)} structural input error(s)")
        self.errors = errors


@dataclass
class LoadedInput:
    source: str
    path: Path
    sha256: str
    header: list[str]
    rows: list[RawRow]
    warnings: list[str] = field(default_factory=list)

    def max_date(self) -> date | None:
        dates = [r.f("local_date") for r in self.rows if r.f("local_date") is not None]
        return max(dates) if dates else None


# ---------------------------------------------------------------- reading


def _check_header(source: str, label: str, header: list[str], errors: list, warnings: list[str]) -> None:
    named = [h for h in header if h != ""]
    dupes = sorted({h for h in named if named.count(h) > 1})
    if dupes:
        errors.append((label, 1, f"duplicate column(s): {', '.join(dupes)}"))
    missing = [c for c in REQUIRED_COLUMNS[source] if c not in header]
    if missing:
        errors.append((label, 1, f"missing required column(s): {', '.join(missing)}"))
    known = set(REQUIRED_COLUMNS[source]) | set(OPTIONAL_COLUMNS[source])
    extra = sorted({h for h in named if h not in known})
    if extra:
        warnings.append(f"{label}: ignoring unknown column(s): {', '.join(extra)}")


def _read_csv(source: str, path: Path, data: bytes, errors: list) -> tuple[list[str], list[RawRow], list[str]]:
    label = str(path)
    warnings: list[str] = []
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        errors.append((label, None, f"file is not valid UTF-8 (byte offset {exc.start})"))
        return [], [], warnings
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = [h.strip() for h in next(reader)]
    except StopIteration:
        errors.append((label, None, "file is empty (no header row)"))
        return [], [], warnings
    except csv.Error as exc:
        errors.append((label, 1, f"cannot parse header: {exc}"))
        return [], [], warnings
    _check_header(source, label, header, errors, warnings)
    rows: list[RawRow] = []
    try:
        for values in reader:
            line = reader.line_num
            if not values or all(v.strip() == "" for v in values):
                continue
            cells: dict[str, Any] = {}
            raw: dict[str, str] = {}
            for i, name in enumerate(header):
                if name == "":
                    continue
                value = values[i] if i < len(values) else None
                cells[name] = value
                raw[name] = value if value is not None else ""
            row = RawRow(source=source, line=line, cells=cells, raw=raw)
            if len(values) != len(header):
                row.errors.append(f"row has {len(values)} fields but the header has {len(header)}")
            rows.append(row)
    except csv.Error as exc:
        errors.append((label, reader.line_num, f"malformed CSV: {exc}"))
    return header, rows, warnings


def _xlsx_raw(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _read_xlsx(source: str, path: Path, data: bytes, errors: list) -> tuple[list[str], list[RawRow], list[str]]:
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    label = str(path)
    warnings: list[str] = []
    try:
        wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except (InvalidFileException, zipfile.BadZipFile, KeyError, OSError, ValueError) as exc:
        errors.append((label, None, f"cannot open workbook: {exc}"))
        return [], [], warnings
    try:
        ws = wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        try:
            header_cells = next(it)
        except StopIteration:
            errors.append((label, None, "first worksheet is empty (no header row)"))
            return [], [], warnings
        header = ["" if h is None else str(h).strip() for h in header_cells]
        _check_header(source, label, header, errors, warnings)
        rows: list[RawRow] = []
        for offset, values in enumerate(it, start=2):
            if values is None or all(v is None or (isinstance(v, str) and v.strip() == "") for v in values):
                continue
            cells: dict[str, Any] = {}
            raw: dict[str, str] = {}
            for i, name in enumerate(header):
                if name == "":
                    continue
                value = values[i] if i < len(values) else None
                cells[name] = value
                raw[name] = _xlsx_raw(value)
            rows.append(RawRow(source=source, line=offset, cells=cells, raw=raw))
        return header, rows, warnings
    finally:
        wb.close()


def read_input(source: str, path: Path, errors: list) -> LoadedInput | None:
    label = str(path)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        errors.append((label, None, "file not found"))
        return None
    except OSError as exc:
        errors.append((label, None, f"cannot read file: {exc.strerror or exc}"))
        return None
    return parse_input_bytes(source, path, data, errors)


def parse_input_bytes(source: str, path: Path, data: bytes, errors: list) -> LoadedInput:
    """Parse already-read input bytes; ``path`` only selects the format and labels messages."""
    if path.suffix.lower() == ".xlsx":
        header, rows, warnings = _read_xlsx(source, path, data, errors)
    else:
        header, rows, warnings = _read_csv(source, path, data, errors)
    return LoadedInput(source=source, path=path, sha256=sha256_hex(data), header=header, rows=rows, warnings=warnings)


# ---------------------------------------------------------------- cell parsing


class _Cells:
    def __init__(self, row: RawRow):
        self.row = row

    def _err(self, msg: str) -> None:
        self.row.errors.append(msg)

    def text(self, col: str, required: bool = False) -> str | None:
        value = self.row.cells.get(col)
        if isinstance(value, bool):
            if required:
                self._err(f"{col}: boolean value in a required column")
                return None
            return "TRUE" if value else "FALSE"
        if value is None:
            text = None
        elif isinstance(value, str):
            text = value.strip() or None
        elif isinstance(value, float):
            text = str(int(value)) if value.is_integer() else repr(value)
        elif isinstance(value, (datetime, date)):
            text = value.isoformat()
        else:
            text = str(value)
        if text is None and required:
            self._err(f"{col}: missing value")
        return text

    def amount(self, col: str, places: int) -> Decimal | None:
        value = self.row.cells.get(col)
        if value is None or (isinstance(value, str) and value.strip() == ""):
            self._err(f"{col}: missing value")
            return None
        if isinstance(value, bool):
            self._err(f"{col}: boolean value in a required column")
            return None
        if isinstance(value, float):
            if math.isnan(value) or math.isinf(value):
                self._err(f"{col}: amount is not finite")
                return None
            exact = Decimal(repr(value))
            try:
                check_magnitude(exact, places)
                quantized = exact.quantize(quantum(places), rounding=ROUND_HALF_UP)
            except ValueError as exc:
                self._err(f"{col}: {exc}")
                return None
            except InvalidOperation:  # contract section 1: a row-level error, never a batch failure
                self._err(f"{col}: amount {value!r} out of range (cannot be quantized)")
                return None
            if abs(exact - quantized) >= FLOAT_EPSILON:
                self._err(f"{col}: float {value!r} is not a {places}-decimal amount")
                return None
            return quantized
        if isinstance(value, int):
            value = str(value)
        if not isinstance(value, str):
            self._err(f"{col}: unsupported cell value {value!r}")
            return None
        try:
            return parse_amount(value.strip(), places)
        except ValueError as exc:
            self._err(f"{col}: {exc}")
            return None
        except InvalidOperation:
            self._err(f"{col}: amount {value.strip()!r} out of range (cannot be parsed)")
            return None

    def date(self, col: str, required: bool = True) -> date | None:
        value = self.row.cells.get(col)
        if isinstance(value, datetime):
            if value.time() != time(0, 0):
                self.row.warnings.append(f"{col}: datetime {value.isoformat()} has a time of day; using its date")
            return value.date()
        if isinstance(value, date):
            return value
        if value is None or (isinstance(value, str) and value.strip() == ""):
            if required:
                self._err(f"{col}: missing value")
            return None
        if not isinstance(value, str):
            self._err(f"{col}: unsupported cell value {value!r}")
            return None
        try:
            return parse_local_date(value.strip())
        except ValueError as exc:
            self._err(f"{col}: {exc}")
            return None

    def currency(self, col: str) -> str | None:
        text = self.text(col, required=True)
        if text is None:
            return None
        if not CURRENCY_RE.fullmatch(text):
            self._err(f"{col}: not a 3-letter currency code: {text!r}")
            return None
        return text.lower()


# ---------------------------------------------------------------- row validation


def validate_processor(row: RawRow, tz: ZoneInfo) -> None:
    c = _Cells(row)
    fl = row.fields
    fl["id"] = c.text("id", required=True)
    created = c.text("created", required=True)
    if created is not None:
        try:
            fl["local_date"] = parse_timestamp_local_date(created, tz)
        except ValueError as exc:
            row.errors.append(f"created: {exc}")
    rtype = c.text("type", required=True)
    rcat = c.text("reporting_category", required=True)
    category = None
    if rtype is not None and rcat is not None:
        category = PROCESSOR_COMBOS.get((rtype, rcat))
        if category is None:
            row.errors.append(f"type/reporting_category combination not allowed: {rtype}/{rcat}")
    fl["category"] = category
    currency = c.currency("currency")
    fl["currency"] = currency
    places = minor_units(currency)
    amount = c.amount("amount", places)
    fee = c.amount("fee", places)
    net = c.amount("net", places)
    fl["amount"], fl["fee"], fl["net"] = amount, fee, net
    if amount is not None and fee is not None and net is not None and net != amount - fee:
        row.errors.append(f"net {net} does not equal amount {amount} minus fee {fee}")
    if category is not None and amount is not None:
        if category == "charge" and not amount > 0:
            row.errors.append("charge amount must be positive")
        elif category in ("refund", "dispute", "payout") and not amount < 0:
            row.errors.append(f"{category} amount must be negative")
    for col, key in (("source_id", "source_id"), ("payout_id", "payout_id"), ("customer_name", "customer"),
                     ("invoice_ref", "invoice_ref"), ("description", "description")):
        fl[key] = c.text(col) or ""
    if category == "payout":
        if not fl["payout_id"]:
            row.errors.append("payout_id: missing value on a payout row")
        fl["arrival_date"] = c.date("arrival_date", required=True)
    else:
        fl["arrival_date"] = None


def validate_bank(row: RawRow, places: int) -> None:
    c = _Cells(row)
    fl = row.fields
    fl["bank_ref"] = c.text("bank_ref", required=True)
    fl["local_date"] = c.date("date")
    fl["amount"] = c.amount("amount", places)
    fl["description"] = c.text("description") or ""


def validate_ledger(row: RawRow) -> None:
    c = _Cells(row)
    fl = row.fields
    fl["entry_id"] = c.text("entry_id", required=True)
    fl["local_date"] = c.date("date")
    ltype = c.text("type", required=True)
    if ltype is not None and ltype not in LEDGER_TYPES:
        row.errors.append(f"type: not one of {', '.join(sorted(LEDGER_TYPES))}: {ltype!r}")
        ltype = None
    fl["type"] = ltype
    fl["account"] = c.text("account", required=True)
    currency = c.currency("currency")
    fl["currency"] = currency
    fl["amount"] = c.amount("amount", minor_units(currency))
    fl["ref_no"] = c.text("ref_no") or ""
    fl["customer"] = c.text("customer") or ""
    fl["memo"] = c.text("memo") or ""


def load_inputs(paths: dict[str, Path], tz: ZoneInfo, settlement_currency: str) -> dict[str, LoadedInput]:
    """Read and validate all three inputs; raise InputError listing every structural problem."""
    errors: list[tuple[str, int | None, str]] = []
    loaded: dict[str, LoadedInput] = {}
    for source in ("processor", "bank", "ledger"):
        result = read_input(source, paths[source], errors)
        if result is not None:
            loaded[source] = result
    if errors:
        raise InputError(errors)
    bank_places = minor_units(settlement_currency)
    for row in loaded["processor"].rows:
        validate_processor(row, tz)
    for row in loaded["bank"].rows:
        validate_bank(row, bank_places)
    for row in loaded["ledger"].rows:
        validate_ledger(row)
    return loaded
