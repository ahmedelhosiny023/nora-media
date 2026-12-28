"""Spreadsheets: write an .xlsx, edit one in place, read one out as CSV.

openpyxl writes the file; nothing here needs Excel or LibreOffice. Formulas are
deliberately not used for totals: he reads the file on a phone, so every number
in the sheet is a value that is already computed.
"""
import csv
import io
from copy import copy
import json
import re
from datetime import date, datetime, time as _time
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import params as P
from registry import ToolError, tool

MAX_ROWS = 50000
MAX_COLS = 60
MAX_CELL = 2000
HEADER_FILL = "DDEBF7"
TOTAL_FILL = "F2F2F2"
THIN = Side(style="thin", color="D0D7DE")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

NUMBER_FORMATS = {
    "money": "#,##0.00",
    "price": "#,##0.00",
    "int": "#,##0",
    "number": "#,##0.##",
    "percent": "0.0%",
    "date": "yyyy-mm-dd",
}


def _as_number(v):
    """Return an int/float when the text really is a number, else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if not isinstance(v, str):
        return None
    s = v.strip().replace(",", "").replace("\u066b", ".")
    if not s:
        return None
    # Arabic-Indic digits to ASCII
    s = s.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    if not re.fullmatch(r"-?\d+(\.\d+)?", s):
        return None
    f = float(s)
    return int(f) if f.is_integer() else f


def _as_date(v):
    if isinstance(v, (date, datetime)):
        return v
    if not isinstance(v, str):
        return None
    s = v.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _cell_value(v, kind=None):
    if v is None:
        return None
    if isinstance(v, (int, float, date, datetime)):
        return v
    s = str(v)
    if len(s) > MAX_CELL:
        raise ToolError("one cell is longer than %d characters; shorten it or split the sheet" % MAX_CELL)
    if kind in ("text", "string"):
        return s
    if kind in ("date",):
        d = _as_date(s)
        return d if d is not None else s
    if kind in ("money", "price", "int", "number", "percent"):
        n = _as_number(s)
        return n if n is not None else s
    d = _as_date(s)
    if d is not None:
        return d
    n = _as_number(s)
    return n if n is not None else s


def _csv_rows(path):
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ToolError("could not read that CSV; save it as UTF-8 and send it again")
    rows = list(csv.reader(io.StringIO(text)))
    return [[c for c in row] for row in rows if any((c or "").strip() for c in row)]


def _spec_sheets(p, inputs):
    """Sheets to write: from params.sheets, or one sheet from columns+rows, or a CSV input."""
    specs = p.get("sheets")
    if isinstance(specs, dict):
        specs = [specs]
    if specs and not isinstance(specs, list):
        raise ToolError("sheets must be a list")
    if specs:
        if len(specs) > 6:
            raise ToolError("one file holds up to six sheets")
        out = []
        for s in specs:
            if not isinstance(s, dict):
                raise ToolError("each sheet must be an object with name, columns and rows")
            out.append({
                "name": P.text(s, "name", "Sheet", 31),
                "columns": s.get("columns") or [],
                "rows": s.get("rows") or [],
                "totals": s.get("totals") or [],
                "rtl": s.get("rtl"),
            })
        return out

    rows = p.get("rows") or []
    columns = p.get("columns") or []
    if not rows and inputs:
        data = _csv_rows(inputs[0]["path"])
        if not data:
            raise ToolError("that CSV is empty")
        if not columns:
            columns = [{"header": h} for h in data[0]]
            rows = data[1:]
        else:
            rows = data
    if not rows and not columns:
        raise ToolError("nothing to write: send columns and rows, or a CSV file")
    return [{"name": P.text(p, "sheet_name", "Sheet1", 31), "columns": columns, "rows": rows,
             "totals": p.get("totals") or [], "rtl": p.get("rtl")}]


def _width_for(header, values, given=None):
    if given:
        try:
            return max(8, min(60, float(given)))
        except (TypeError, ValueError):
            pass
    longest = len(str(header or ""))
    for v in values[:200]:
        longest = max(longest, len(str(v)) if v is not None else 0)
    return max(9, min(45, longest + 3))


def _write_sheet(ws, spec, rtl_default):
    columns = spec["columns"] or []
    rows = spec["rows"] or []
    if not columns:
        columns = [{"header": ""} for _ in range(max((len(r) for r in rows), default=0))]
    if len(columns) > MAX_COLS:
        raise ToolError("a sheet holds up to %d columns" % MAX_COLS)
    total_rows = len(rows) + 1 + (1 if spec["totals"] else 0)
    if total_rows > MAX_ROWS:
        raise ToolError("this sheet has %d rows and the limit is %d. Split it into two files, or send only the columns he needs." % (total_rows, MAX_ROWS))

    headers = [str(c.get("header") if isinstance(c, dict) else c or "") for c in columns]
    kinds = [str(c.get("kind") or c.get("type") or "") if isinstance(c, dict) else "" for c in columns]

    ws.append(headers)
    for idx, cell in enumerate(ws[1], start=1):
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor=HEADER_FILL)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
    ws.freeze_panes = "A2"
    ws.row_dimensions[1].height = 22

    width_vals = [[] for _ in columns]
    for r in rows:
        if not isinstance(r, (list, tuple)):
            r = [r]
        if len(r) > MAX_COLS:
            raise ToolError("a row has %d cells and the limit is %d columns" % (len(r), MAX_COLS))
        out = []
        for i, v in enumerate(r):
            kind = kinds[i] if i < len(kinds) else ""
            out.append(_cell_value(v, kind))
            if i < len(width_vals):
                width_vals[i].append(v)
        ws.append(out)
    last_col = max(len(columns), 1)
    for i in range(1, last_col + 1):
        letter = get_column_letter(i)
        spec_col = columns[i - 1] if i - 1 < len(columns) and isinstance(columns[i - 1], dict) else {}
        ws.column_dimensions[letter].width = _width_for(headers[i - 1] if i - 1 < len(headers) else "",
                                                        width_vals[i - 1] if i - 1 < len(width_vals) else [],
                                                        spec_col.get("width"))
        fmt = NUMBER_FORMATS.get(str(spec_col.get("format") or kinds[i - 1] or "").lower())
        if fmt:
            for cell in ws[letter][1:]:
                if isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool):
                    cell.number_format = fmt
        for cell in ws[letter][1:]:
            cell.border = BORDER
            cell.alignment = Alignment(horizontal="right" if rtl_default else "left", vertical="center")

    if len(rows) > 1 and last_col > 1:
        ws.auto_filter.ref = "A1:%s%d" % (get_column_letter(last_col), len(rows) + 1)

    totals = spec["totals"] or []
    if totals:
        row = []
        for i in range(last_col):
            want = False
            for t in totals:
                if isinstance(t, (int, float)) and int(t) == i + 1:
                    want = True
                elif isinstance(t, str) and (t.strip().lower() == str(i + 1) or t.strip() == headers[i]):
                    want = True
            if not want:
                row.append(None)
                continue
            total = 0
            seen = False
            for r in rows:
                if isinstance(r, (list, tuple)) and i < len(r):
                    n = _as_number(r[i])
                    if n is not None:
                        total += n
                        seen = True
            row.append(total if seen else None)
        if row and row[0] is None:
            row[0] = "المجموع"
        ws.append(row)
        for i, cell in enumerate(ws[ws.max_row], start=1):
            cell.font = Font(bold=True)
            cell.fill = PatternFill("solid", fgColor=TOTAL_FILL)
            cell.border = BORDER
            spec_col = columns[i - 1] if i - 1 < len(columns) and isinstance(columns[i - 1], dict) else {}
            fmt = NUMBER_FORMATS.get(str(spec_col.get("format") or kinds[i - 1] if i - 1 < len(kinds) else "").lower())
            if fmt and isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool):
                cell.number_format = fmt

    rtl = spec["rtl"]
    if rtl is None:
        rtl = rtl_default
    ws.sheet_view.rightToLeft = bool(rtl)


@tool("sheet_write")
def sheet_write(p, inputs, outdir):
    """Write an .xlsx from columns and rows, or from a CSV file."""
    name = P.text(p, "filename", "sheet.xlsx", 80).strip() or "sheet.xlsx"
    if not name.lower().endswith(".xlsx"):
        name += ".xlsx"
    name = re.sub(r"[^A-Za-z0-9._\u0600-\u06FF-]", "_", name)[:80]
    if inputs and len(inputs) > 1:
        raise ToolError("sheet_write takes at most one CSV file")

    rtl_default = P.flag(p, "rtl", True)
    specs = _spec_sheets(p, inputs)
    wb = Workbook()
    wb.remove(wb.active)
    for spec in specs:
        ws = wb.create_sheet(title=spec["name"][:31] or "Sheet")
        _write_sheet(ws, spec, rtl_default)
    out = Path(outdir) / name
    wb.save(out)
    if not out.exists() or out.stat().st_size == 0:
        raise ToolError("the spreadsheet came out empty; check the columns and rows")
    sheets = [{"name": s["name"], "rows": len(s["rows"]), "columns": len(s["columns"] or (s["rows"][0] if s["rows"] else []))} for s in specs]
    return {"outputs": [{"path": str(out), "name": out.name,
                         "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}],
            "meta": {"sheets": sheets, "rows_total": sum(s["rows"] for s in sheets)}}


def _find_sheet(wb, name):
    if not name:
        return wb[wb.sheetnames[0]]
    if name in wb.sheetnames:
        return wb[name]
    low = str(name).strip().lower()
    for n in wb.sheetnames:
        if n.strip().lower() == low:
            return wb[n]
    raise ToolError("no sheet called %s in that file; it has: %s" % (name, ", ".join(wb.sheetnames)))


@tool("sheet_edit")
def sheet_edit(p, inputs, outdir):
    """Change cells, rows or formatting in an .xlsx and return the same file."""
    if len(inputs) != 1:
        raise ToolError("sheet_edit takes exactly one .xlsx file")
    src = Path(inputs[0]["path"])
    if src.suffix.lower() not in (".xlsx", ".xlsm"):
        raise ToolError("sheet_edit needs an .xlsx; send the spreadsheet itself")
    ops = p.get("ops") or []
    if isinstance(ops, str):
        try:
            ops = json.loads(ops)
        except Exception:
            raise ToolError("ops has to be a list of changes, or JSON that reads as one")
    if not isinstance(ops, list) or not ops:
        raise ToolError("nothing to do: send ops as a list")
    if len(ops) > 200:
        raise ToolError("that is %d changes in one go; the limit is 200" % len(ops))

    try:
        wb = load_workbook(src)
    except Exception:
        raise ToolError("that file would not open as an .xlsx; it may be damaged or password protected")

    changed = 0
    for op in ops:
        if not isinstance(op, dict):
            raise ToolError("each op must be an object")
        kind = str(op.get("op") or "").strip().lower()
        ws = _find_sheet(wb, op.get("sheet"))
        if kind in ("set_cell", "set", "cell"):
            ref = P.text(op, "cell", None, 12).strip().upper()
            if not re.fullmatch(r"[A-Z]{1,3}\d{1,7}", ref):
                raise ToolError("cell must look like B4, not %s" % ref)
            ws[ref] = _cell_value(op.get("value"))
            changed += 1
        elif kind in ("append_row", "append"):
            row = op.get("row") or op.get("values") or []
            if not isinstance(row, list):
                raise ToolError("append_row needs row as a list")
            values = [_cell_value(v) for v in row]
            totals = _totals_row(ws)
            if totals:
                # A stock sheet ends with its totals row. A new item belongs
                # above it, and the totals have to count it, or the sheet reads
                # wrong to a person even though every value is there.
                look = _row_style(ws, totals)
                ws.insert_rows(totals, 1)
                for i, v in enumerate(values, start=1):
                    cell = ws.cell(row=totals, column=i, value=v)
                    above = ws.cell(row=totals - 1, column=i)
                    # A price added to a money column should look like money.
                    if above.number_format and above.number_format != "General":
                        cell.number_format = above.number_format
                _recompute_totals(ws, totals + 1)
                _apply_row_style(ws, totals + 1, look)
            else:
                ws.append(values)
            changed += 1
        elif kind in ("format", "style"):
            rng = P.text(op, "range", None, 40).strip().upper()
            if not re.fullmatch(r"[A-Z]{1,3}\d{1,7}(:[A-Z]{1,3}\d{1,7})?", rng):
                raise ToolError("range must look like A1 or A1:D20, not %s" % rng)
            for r in ws[rng]:
                for cell in r:
                    if P.flag(op, "bold", False):
                        # Copy the existing font so size, name and colour survive; assigning
                        # a fresh Font drops them, and passing an rgb string as colour raises.
                        f = copy(cell.font)
                        f.bold = True
                        cell.font = f
                    if op.get("fill"):
                        cell.fill = PatternFill("solid", fgColor=str(op["fill"]).lstrip("#")[:8])
                    fmt = NUMBER_FORMATS.get(str(op.get("number_format") or "").lower())
                    if fmt:
                        cell.number_format = fmt
            changed += 1
        elif kind in ("add_sheet", "new_sheet"):
            nm = P.text(op, "name", None, 31)
            if nm in wb.sheetnames:
                raise ToolError("a sheet called %s is already in that file" % nm)
            wb.create_sheet(title=nm)
            changed += 1
        elif kind in ("delete_row", "remove_row"):
            n = int(P.num(op, "row", lo=2, hi=MAX_ROWS, integer=True))
            ws.delete_rows(n, 1)
            changed += 1
        else:
            raise ToolError("I do not know the change %s. Use set_cell, append_row, format, add_sheet or delete_row." % (kind or "?"))
    if not changed:
        raise ToolError("nothing changed; check the ops")

    name = P.text(p, "filename", src.name, 80).strip() or src.name
    if not name.lower().endswith((".xlsx", ".xlsm")):
        name += ".xlsx"
    out = Path(outdir) / re.sub(r"[^A-Za-z0-9._\u0600-\u06FF-]", "_", name)[:80]
    wb.save(out)
    return {"outputs": [{"path": str(out), "name": out.name,
                         "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}],
            "meta": {"changes": changed, "sheets": wb.sheetnames}}


TOTAL_LABELS = {"المجموع", "المجموع الكلي", "total", "totals", "grand total", "sum"}


def _row_style(ws, row):
    """The look of a row, so it survives the shift when a row is inserted."""
    return [(copy(c.font), copy(c.fill), copy(c.border), copy(c.alignment), c.number_format)
            for c in ws[row]]


def _apply_row_style(ws, row, look):
    for i, (font, fill, border, alignment, fmt) in enumerate(look, start=1):
        cell = ws.cell(row=row, column=i)
        cell.font = font
        cell.fill = fill
        cell.border = border
        cell.alignment = alignment
        cell.number_format = fmt


def _totals_row(ws):
    """The row number of a totals row at the bottom of the sheet, if there is one."""
    if ws.max_row < 2:
        return None
    first = ws.cell(row=ws.max_row, column=1).value
    label = str(first or "").strip().lower()
    return ws.max_row if label in TOTAL_LABELS else None


def _recompute_totals(ws, row):
    """Sum each numeric total from the rows above it, so the total stays true."""
    for col in range(1, ws.max_column + 1):
        cell = ws.cell(row=row, column=col)
        if not isinstance(cell.value, (int, float)) or isinstance(cell.value, bool):
            continue
        total = 0
        seen = False
        for r in range(2, row):
            v = ws.cell(row=r, column=col).value
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                total += v
                seen = True
        if seen:
            cell.value = int(total) if float(total).is_integer() else total


def _csv_cell(v):
    """Dates go out as dates, not as midnight timestamps, so the model reads them."""
    if isinstance(v, datetime):
        return v.date().isoformat() if v.time() == _time(0, 0) else v.isoformat(sep=" ")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


@tool("sheet_read")
def sheet_read(p, inputs, outdir):
    """Turn a spreadsheet into CSV files, one per sheet, with the numbers intact."""
    if len(inputs) != 1:
        raise ToolError("sheet_read takes exactly one spreadsheet")
    src = Path(inputs[0]["path"])
    suffix = src.suffix.lower()
    want = P.text(p, "sheet", "", 31).strip()
    max_rows = int(P.num(p, "max_rows", default=2000, lo=1, hi=MAX_ROWS, integer=True))

    if suffix in (".csv", ".txt"):
        rows = _csv_rows(src)
        if not rows:
            raise ToolError("that CSV is empty")
        sheets = [("csv", rows)]
        names = ["csv"]
    else:
        if suffix not in (".xlsx", ".xlsm"):
            raise ToolError("sheet_read needs an .xlsx or .csv; send the spreadsheet itself")
        try:
            wb = load_workbook(src, data_only=True, read_only=True)
        except Exception:
            raise ToolError("that file would not open as an .xlsx; it may be damaged or password protected")
        names = wb.sheetnames
        if want:
            _find_sheet(wb, want)
            names = [_find_sheet(wb, want).title]
        sheets = []
        for n in names:
            ws = wb[n]
            rows = []
            for row in ws.iter_rows(values_only=True):
                rows.append(["" if v is None else v for v in row])
                if len(rows) > max_rows:
                    raise ToolError("that sheet has more than %d rows. Ask for a range or raise max_rows, up to %d." % (max_rows, MAX_ROWS))
            while rows and not any(str(c).strip() for c in rows[-1]):
                rows.pop()
            sheets.append((n, rows))

    outputs = []
    meta = {"sheets": []}
    for idx, (n, rows) in enumerate(sheets, start=1):
        if not rows:
            meta["sheets"].append({"name": n, "rows": 0, "columns": 0, "skipped": "empty sheet"})
            continue
        ascii_name = re.sub(r"[^A-Za-z0-9_-]", "", str(n))[:40]
        base = ascii_name or "sheet"
        out = Path(outdir) / ("%02d-%s.csv" % (idx, base))
        with open(out, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            for row in rows:
                w.writerow([_csv_cell(v) for v in row])
        outputs.append({"path": str(out), "name": out.name, "mime": "text/csv"})
        meta["sheets"].append({"name": n, "rows": max(0, len(rows) - 1), "columns": max((len(r) for r in rows), default=0)})
    if not outputs:
        raise ToolError("that file has no sheets with content")
    meta["rows_total"] = sum(s["rows"] for s in meta["sheets"])
    return {"outputs": outputs, "meta": meta}
