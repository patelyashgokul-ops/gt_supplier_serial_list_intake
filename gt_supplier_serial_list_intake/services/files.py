"""Bound supplier input before handing workbook metadata to openpyxl."""
import csv
import hashlib
import io
import json
import re
import zipfile
from pathlib import PurePosixPath

from lxml import etree
from openpyxl import Workbook, load_workbook
from openpyxl.styles import numbers
from openpyxl.utils import column_index_from_string

from odoo.exceptions import UserError

MAX_BYTES = 5 * 1024**2
MAX_ROWS = 10000
SHEET = "Supplier List"
HEADERS = ("SKU", "Serial Number")
ALIASES = ({"sku", "internal reference", "product code"},
           {"serial number", "serial", "serial no"})


def template(kind):
    if kind == "csv":
        return b"SKU,Serial Number\r\n"
    book = Workbook()
    try:
        sheet = book.active
        sheet.title = SHEET
        sheet.append(HEADERS)
        for col in "AB":
            sheet.column_dimensions[col].width = 32
            sheet.column_dimensions[col].number_format = numbers.FORMAT_TEXT
            sheet[col + "2"].number_format = numbers.FORMAT_TEXT
        stream = io.BytesIO()
        book.save(stream)
        return stream.getvalue()
    finally:
        book.close()


def _csv(data):
    content = data.decode("utf-8-sig")
    header = next((s for s in io.StringIO(content) if s.strip()), "")
    outside = re.sub(r'"(?:[^"]|"")*"', "", header)
    delimiter = ";" if outside.count(";") > outside.count(",") else ","
    reader = csv.reader(io.StringIO(content, newline=""), delimiter=delimiter, strict=True)
    width = None
    while True:
        number = reader.line_num + 1
        row = next(reader, None)
        if row is None:
            break
        if number > 50000 or len(row) > 64:
            raise UserError("CSV exceeds 50,000 physical lines or 64 columns.")
        if not any(row):
            continue
        if width is None:
            width = len(row)
        if width != len(row):
            raise UserError(f"CSV row {number} has the wrong column count.")
        yield number, row, set()


def _inspect(archive):
    names = set()
    size = nodes = 0
    sheets = []
    if len(archive.filelist) > 128:
        raise UserError("Too many workbook parts.")
    for part in archive.infolist():
        name = part.filename
        key = name.lower()
        size += part.file_size
        if (size > 24 * 1024**2 or part.flag_bits & 1 or key in names
                or name.startswith("/") or "\\" in name or ":" in name
                or ".." in PurePosixPath(name).parts or "externallinks/" in key
                or not key.endswith((".xml", ".rels", "/"))
                or part.compress_type not in (0, 8)):
            raise UserError("Unsafe, encrypted or oversized workbook archive.")
        names.add(key)
        if part.is_dir():
            continue
        data = archive.read(part)
        if (b"\0" in data or b"<!" in data or b"macroenabled" in data.lower()
                or b"vbaproject" in data.lower()):
            raise UserError("Unsupported XML or macro content.")
        if key.startswith("xl/worksheets/") and key.endswith(".xml"):
            sheets.append(name)
        # Check actual references, including those outside the advertised dimension.
        for _, node in etree.iterparse(io.BytesIO(data), events=("end",),
                                       resolve_entities=False, no_network=True):
            nodes += 1
            if nodes > 350000 or node.get("TargetMode", "").lower() == "external":
                raise UserError("Workbook is too complex or contains external links.")
            if node.tag.endswith("}f"):
                raise UserError("Remove worksheet formulas before uploading.")
            if node.tag.endswith("}c"):
                match = re.fullmatch(r"([A-Z]{1,3})([1-9]\d{0,4})", node.get("r", ""))
                if (not match or column_index_from_string(match[1]) > 64
                        or int(match[2]) > 20000):
                    raise UserError("Worksheet exceeds 20,000 rows or 64 columns.")
            if node.tag.endswith("}row") and not 1 <= int(node.get("r", 0)) <= 20000:
                raise UserError("Invalid worksheet row.")
            node.clear()
    if len(sheets) != 1:
        raise UserError("Supply exactly one Supplier List worksheet.")
    return sheets[0]


def _xlsx(data):
    # Bound allocation before ZipFile constructs its central directory.
    if data.count(b"PK\x01\x02") > 128:
        raise UserError("Too many workbook parts.")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        path = _inspect(archive)
        # Retain the exact XML lexeme for rejected numeric cells.
        raw = {}
        last = 0
        for _, row in etree.iterparse(archive.open(path), tag="{*}row", events=("end",),
                                      resolve_entities=False, no_network=True):
            number = int(row.get("r"))
            if number <= last:
                raise UserError("Repeated or unordered worksheet row.")
            last = number
            seen = set()
            for cell in row.findall("{*}c"):
                ref = cell.get("r")
                if ref in seen or int(ref.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")) != number:
                    raise UserError("Invalid or duplicate worksheet coordinate.")
                seen.add(ref)
                if cell.get("t", "n") not in ("s", "inlineStr", "str"):
                    raw[ref] = cell.findtext("{*}v", "")
            row.clear()
    with io.BytesIO(data) as stream:
        book = load_workbook(stream, read_only=True, data_only=False, keep_links=False)
        try:
            if book.sheetnames != [SHEET] or book.active is None:
                raise UserError("Use one visible worksheet named Supplier List.")
            sheet = book[SHEET]
            if sheet.sheet_state != "visible" or sheet._worksheet_path != path:
                raise UserError("Invalid Supplier List worksheet.")
            sheet.reset_dimensions()
            for number, cells in enumerate(sheet.rows, 1):
                values, numeric = [], set()
                for index, cell in enumerate(cells):
                    if cell.data_type == "f":
                        raise UserError(f"Remove formulas from row {number}.")
                    value = cell.value
                    if (value is not None and not isinstance(value, str)) or cell.data_type == "e":
                        numeric.add(index)
                        value = raw.get(cell.coordinate, "")
                    values.append(value or "")
                if any(values) or numeric:
                    yield number, values, numeric
        finally:
            book.close()


def parse(filename, data):
    if not data or len(data) > MAX_BYTES:
        raise UserError("Select a non-empty file up to 5 MiB.")
    kind = (filename or "").lower().rsplit(".", 1)[-1]
    if kind not in ("csv", "xlsx") or "." not in filename:
        raise UserError("Upload a CSV or XLSX file.")
    source = (_csv if kind == "csv" else _xlsx)(data)
    rows = []
    expanded = 0
    try:
        _, header, _ = next(source)
        keys = [s.strip().lower() for s in header]
        columns = []
        for title, aliases in zip(HEADERS, ALIASES):
            matches = [i for i, key in enumerate(keys) if key in aliases]
            if len(matches) != 1:
                raise UserError(f"Provide exactly one {title} column.")
            columns.append(matches[0])
        for number, values, numeric in source:
            if len(rows) >= MAX_ROWS:
                raise UserError("Maximum 10,000 data rows.")
            sku, serial = (values[i] if i < len(values) else "" for i in columns)
            expanded += len(sku) + len(serial)
            if expanded > 6_000_000:
                raise UserError("Expanded identifier data exceeds six million characters.")
            flags = [i in numeric for i in columns]
            rows.append((number, sku, serial, flags))
    except UserError:
        raise
    except Exception as exc:
        raise UserError("Malformed or empty file. Check UTF-8 CSV quoting or use the XLSX template.") from exc
    finally:
        source.close()
    if not rows:
        raise UserError("Add at least one supplier row.")
    canonical = [(sku.strip(), serial.strip(), flags, [bool(re.search(r"[\x00-\x1f\x7f-\x9f]", v))
                  for v in (sku, serial)]) for _, sku, serial, flags in rows]
    return rows, hashlib.sha256(json.dumps(canonical, separators=(",", ":")).encode()).hexdigest()
