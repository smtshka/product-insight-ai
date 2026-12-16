"""Common validation for in-memory CSV and XLSX imports."""

import csv
import json
import unicodedata
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
from typing import Literal
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring
from openpyxl import load_workbook
from pydantic import BaseModel, ConfigDict

from .errors import ApiError

MAX_FILE = 5 * 1024**2
MAX_EXPANDED = 25 * 1024**2
MAX_MEMBERS = 1000
MAX_COLUMNS = 30
MAX_ROWS = 500
MAX_CHARS = 2000
RULES_VERSION = "import.v1"
LIMITS = dict(file_bytes=MAX_FILE, rows=MAX_ROWS, columns=MAX_COLUMNS,
              review_chars=MAX_CHARS, expanded_bytes=MAX_EXPANDED, archive_entries=MAX_MEMBERS)
csv.field_size_limit(MAX_FILE)


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")
    column: str | None = None
    delimiter: Literal[",", ";"] | None = None
    duplicate_policy: Literal["first_only", "keep_all"] = "first_only"
    journey: Literal["phone_transfer"] = "phone_transfer"
    period_from: date | None = None
    period_to: date | None = None


@dataclass(frozen=True)
class InputRow:
    source_row: int
    original_text: str | None
    invalid: bool = False
    formula: bool = False


def check_limit(value, limit, code, label, row=None):
    if value > limit:
        raise ApiError(code, f"{label}. Максимум {limit}, получено {value}.",
                       413 if code == "file_too_large" else 422,
                       row=row, limit=limit, actual=value)


def table(records, column, *, excel=False):
    first = next(records, ())
    check_limit(len(first), MAX_COLUMNS, "too_many_columns", "Слишком много столбцов", 1)
    headers = []
    for cell in first:
        value = cell.value if excel else cell
        if not isinstance(value, str) or not value.strip() or (excel and cell.data_type in ("f", "e")):
            raise ApiError("invalid_header", "Укажите текстовое имя у каждого столбца.", row=1)
        headers.append(value.strip())
    if not headers:
        raise ApiError("empty_file", "В файле нет строки заголовков.")
    if len(set(headers)) != len(headers):
        raise ApiError("duplicate_header", "Имена столбцов должны быть уникальными.", row=1)
    if column is not None and column not in headers:
        raise ApiError("unknown_column", "Выберите столбец из этого файла.", field="column")
    index = headers.index(column) if column is not None else None
    rows, examples = [], []
    for number, cells in enumerate(records, 2):
        check_limit(number - 1, MAX_ROWS, "too_many_rows", "Слишком много записей", number)
        check_limit(len(cells), MAX_COLUMNS, "too_many_columns", "Слишком много столбцов", number)
        if len(cells) > len(headers) or (not excel and cells and len(cells) != len(headers)):
            raise ApiError("row_width", "Количество полей не совпадает с заголовком. "
                           "Проверьте разделитель и кавычки.", 400, row=number)
        if index is None:
            if len(examples) < 3:
                examples.append([str(c.value if excel else c) if not excel or c.value is not None
                                 else "" for c in cells])
            rows.append(InputRow(number, None))
            continue
        if index >= len(cells):
            rows.append(InputRow(number, None))
            continue
        cell = cells[index]
        value = cell.value if excel else cell
        invalid = value is not None and (not isinstance(value, str) or (excel and cell.data_type == "e"))
        rows.append(InputRow(number, None if value is None else str(value),
                             invalid, bool(excel and cell.data_type == "f")))
    return headers, rows, examples


def csv_rows(data, options):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ApiError("invalid_encoding", "Сохраните CSV в кодировке UTF-8.") from None
    if "\x00" in text:
        raise ApiError("invalid_csv", "Файл содержит двоичные данные. Нужен CSV в UTF-8.", 400)

    def reader(sep):
        return csv.reader(StringIO(text, newline=""), delimiter=sep, strict=True)

    try:
        sep = options.delimiter
        if sep is None:
            possible = []
            for candidate in (",", ";"):
                try:
                    if len(next(reader(candidate), [])) > 1:
                        possible.append(candidate)
                except csv.Error:
                    continue
            if len(possible) > 1:
                raise ApiError("ambiguous_delimiter", "Выберите разделитель CSV вручную.",
                               field="delimiter")
            sep = possible[0] if possible else ","
        return table(reader(sep), options.column), sep
    except csv.Error:
        raise ApiError("invalid_csv", "Не удалось разобрать CSV. Проверьте кавычки и разделитель.",
                       400) from None


def inspect_archive(archive: ZipFile):
    members = archive.infolist()
    check_limit(len(members), MAX_MEMBERS, "too_many_entries", "Слишком много элементов в XLSX")
    names = {m.filename for m in members}
    if len(names) != len(members) or not {"[Content_Types].xml", "xl/workbook.xml"} <= names:
        raise ApiError("invalid_xlsx", "Архив не является корректной книгой XLSX.", 400)
    expanded = 0
    for member in members:
        if member.flag_bits & 1:
            raise ApiError("encrypted", "Зашифрованные книги не поддерживаются.")
        if "vbaproject" in member.filename.lower() or "macrosheet" in member.filename.lower():
            raise ApiError("macros", "Книги с макросами не поддерживаются.")
        check_limit(expanded + member.file_size, MAX_EXPANDED, "archive_too_large",
                    "Распакованный XLSX превышает 25 МиБ")
        metadata = member.filename == "[Content_Types].xml"
        content = bytearray()
        with archive.open(member) as stream:
            while chunk := stream.read(65536):
                expanded += len(chunk)
                check_limit(expanded, MAX_EXPANDED, "archive_too_large",
                            "Распакованный XLSX превышает 25 МиБ")
                if metadata:
                    content.extend(chunk)
        if metadata:
            for node in fromstring(bytes(content)):
                kind = node.get("ContentType", "").lower()
                if any(marker in kind for marker in ("macroenabled", "vbaproject", "macrosheet")):
                    raise ApiError("macros", "Книги с макросами не поддерживаются.")


def excel_rows(data, options):
    if data.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
        raise ApiError("encrypted", "Нужен незашифрованный XLSX. Старый формат XLS не поддерживается.")
    if not data.startswith(b"PK\x03\x04"):
        raise ApiError("invalid_xlsx", "Содержимое файла не соответствует XLSX.", 400)
    if options.delimiter is not None:
        raise ApiError("unexpected_delimiter", "Разделитель применяется только к CSV.")
    try:
        with ZipFile(BytesIO(data)) as archive:
            inspect_archive(archive)
        book = load_workbook(BytesIO(data), read_only=True, keep_links=False,
                             keep_vba=False, data_only=False)
        try:
            sheet = next((s for s in book.worksheets if s.sheet_state == "visible"), None)
            if sheet is None:
                raise ApiError("no_visible_sheet", "В книге нет видимых листов с данными.")
            # Ignore cached Excel dimensions. They may omit populated rows or columns.
            sheet.reset_dimensions()
            result = table(sheet.iter_rows(), options.column, excel=True)
            return result, sheet.title, len(book.sheetnames)
        finally:
            book.close()
    except ApiError:
        raise
    except Exception:
        raise ApiError("invalid_xlsx", "Не удалось прочитать книгу. Проверьте формат XLSX.", 400) from None


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def classify_rows(records, policy):
    first = {}
    rows = []
    for record in records:
        text, number = record.original_text, record.source_row
        if record.formula:
            raise ApiError("formula", "Формула в столбце отзывов. Замените её текстом.", row=number)
        check_limit(len(text or ""), MAX_CHARS, "review_too_long",
                    "Слишком длинный отзыв", number)
        key = normalize(text or "")
        duplicate_of = None
        reason = None
        if record.invalid:
            reason = "non_text"
        elif not key:
            reason = "empty"
        elif key in first:
            duplicate_of = first[key]
            if policy == "first_only":
                reason = "excluded_duplicate"
        else:
            first[key] = number
        status = ("eligible" if not reason else
                  "excluded_duplicate" if reason == "excluded_duplicate" else "invalid")
        rows.append(dict(source_row=number, original_text=text, status=status,
                         duplicate_of=duplicate_of, exclusion_reason=reason))
    return rows


def preview(filename: str, data: bytes, options: Options, *, mode="demo"):
    check_limit(len(data), MAX_FILE, "file_too_large", "Файл превышает 5 МиБ")
    if not data:
        raise ApiError("empty_file", "Файл пуст.")
    if options.period_from and options.period_to and options.period_from > options.period_to:
        raise ApiError("invalid_period", "Дата начала должна быть не позже даты окончания.")
    ext = Path(filename).suffix.lower()
    sheet, delimiter, warnings = None, None, []
    if ext == ".csv":
        result, delimiter = csv_rows(data, options)
    elif ext == ".xlsx":
        result, sheet, count = excel_rows(data, options)
        if count > 1:
            warnings.append(f"В книге {count} листов. Использован только первый видимый лист «{sheet}».")
    else:
        raise ApiError("unsupported_type", "Выберите CSV или Excel (.xlsx).", 415)
    headers, records, examples = result
    rows = classify_rows(records, options.duplicate_policy) if options.column is not None else []
    count = sum(row["status"] == "eligible" for row in rows)
    fingerprint = None
    if options.column is not None:
        parameters = dict(rules=RULES_VERSION, format=ext, sheet=sheet, separator=delimiter,
                          options=options.model_dump(mode="json"), mode=mode)
        digest = sha256(data).digest()
        fingerprint = sha256(digest + json.dumps(parameters, sort_keys=True).encode()).hexdigest()
    return dict(mode=mode, columns=headers, sheet=sheet, warnings=warnings, examples=examples,
                rows=rows, row_count=len(records), eligible_count=count, delimiter=delimiter,
                duplicate_count=sum(row["duplicate_of"] is not None for row in rows),
                excluded_count=len(rows) - count, fingerprint=fingerprint,
                can_confirm=bool(count and options.period_from and options.period_to))
