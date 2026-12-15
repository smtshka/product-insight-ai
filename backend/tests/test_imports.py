from io import BytesIO
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook

from backend.app import imports
from backend.app.errors import ApiError
from backend.app.imports import MAX_EXPANDED, MAX_FILE, Options, inspect_archive, preview


def excel(rows, *, extra=False):
    book = Workbook()
    sheet = book.active
    sheet.title = "Переводы"
    if extra:
        book.create_sheet("Не выбран", 0).sheet_state = "hidden"
        book.create_sheet("Остальные").append(["Не загружать"])
    for row in rows:
        sheet.append(row)
    data = BytesIO()
    book.save(data)
    return data.getvalue()


def csv(text, **params):
    return preview("demo.csv", text.encode(), Options(column="text", **params))


def failure(code, func, *args, **kwargs):
    with pytest.raises(ApiError) as error:
        func(*args, **kwargs)
    assert error.value.details["code"] == code
    return error.value.details


def test_equivalent_multiline_csv_and_xlsx():
    original = 'Сказали "успешно",\n но статус неясен; жду.'
    data = excel([["id", "text"], [1, original], [2, "Далее"], [3, "далее "], [4, "  "]], extra=True)
    xlsx = preview("demo.xlsx", data, Options(column="text"))
    assert xlsx["sheet"] == "Переводы" and xlsx["warnings"]
    for sep in (",", ";"):
        result = csv(f'\ufeffid{sep}text\n1{sep}"Сказали ""успешно"",\n но статус неясен; жду."'
                     f'\n2{sep}Далее\n3{sep}далее \n4{sep}  ')
        assert result["rows"] == xlsx["rows"]
        assert result["rows"][0]["original_text"] == original
        assert result["rows"][1]["source_row"] == 3
        assert result["rows"][2]["duplicate_of"] == 3
        assert result["rows"][3]["exclusion_reason"] == "empty"
        assert result["delimiter"] == sep


def test_ambiguous_header_explicit_separator():
    text = "text,id;code\nОтзыв,1;2"
    failure("ambiguous_delimiter", csv, text)
    assert csv(text, delimiter=",")["eligible_count"] == 1
    assert preview("d.csv", text.encode(), Options(delimiter=";"))["columns"] == ["text,id", "code"]


@pytest.mark.parametrize("policy", ["first_only", "keep_all"])
def test_normalization_and_duplicates(policy):
    data = "text\n  Ёлка   Й  \nе\u0308лка\tи\u0306\nЕлка Й\nЁлка Й.\n\n  \nЁЛКА Й\nStraße\nSTRASSE"
    result = csv(data, duplicate_policy=policy)
    rows = result["rows"]
    assert rows[0]["original_text"] == "  Ёлка   Й  "
    assert [r["duplicate_of"] for r in rows] == [None, 2, None, None, None, None, 2, None, 9]
    assert rows[4]["status"] == rows[5]["status"] == "invalid"
    assert result["duplicate_count"] == 3
    assert result["eligible_count"] == (4 if policy == "first_only" else 7)
    assert rows[1]["status"] == ("eligible" if policy == "keep_all" else "excluded_duplicate")


@pytest.mark.parametrize(("data", "code"), [
    (b"", "empty_file"), (b"text\n\xff", "invalid_encoding"),
    (b"text, text \na,b", "duplicate_header"), (b"text, \na,b", "invalid_header"),
    (b"text\nfoo,bar", "row_width"), (b'text\n"oops', "invalid_csv"),
    (b"text\n\x00", "invalid_csv"), (b"other\nvalue", "unknown_column"),
])
def test_bad_input(data, code):
    failure(code, preview, "d.csv", data, Options(column="text"))


def test_only_invalid_or_headers():
    for text in ("text\n", "text\n\n\n  "):
        result = csv(text)
        assert not result["can_confirm"] and not result["eligible_count"]


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_table_limits(fmt):
    def parse(rows):
        data = excel(rows) if fmt == "xlsx" else "\n".join(",".join(row) for row in rows).encode()
        return preview("d." + fmt, data, Options(column="text"))

    rows = [["text"]] + [["a"]] * 500
    assert parse(rows)["duplicate_count"] == 499
    assert failure("too_many_rows", parse, rows + [["a"]])["source_row"] == 502
    headers = ["text"] + [str(i) for i in range(29)]
    assert len(parse([headers])["columns"]) == 30
    failure("too_many_columns", parse, [headers + ["more"]])
    text = "🙂" * 2000
    assert parse([["text"], [text]])["rows"][0]["original_text"] == text
    assert failure("review_too_long", parse, [["text"], [text + " "]])["actual"] == 2001


def test_empty_rows_count_before_exclusion():
    failure("too_many_rows", csv, "text\n" + "\n" * 501)


def test_file_size():
    prefix = b"text,other\na,"
    data = prefix + b"z" * (MAX_FILE - len(prefix))
    assert preview("d.csv", data, Options(column="text"))["eligible_count"] == 1
    assert failure("file_too_large", preview, "d.csv", data + b"z", Options())["actual"] == MAX_FILE + 1


def test_excel_data_types_and_formulas():
    data = excel([["text", "other"], [42, "=1+1"], [True, None], [None, "a"], ["  ", None]])
    result = preview("d.xlsx", data, Options(column="text"))
    assert [row["exclusion_reason"] for row in result["rows"]] == ["non_text", "non_text", "empty", "empty"]
    assert result["rows"][0]["original_text"] == "42"
    assert not result["can_confirm"]
    with patch("backend.app.imports.load_workbook", wraps=imports.load_workbook) as loader:
        failure("formula", preview, "d.xlsx", data, Options(column="other"))
        assert loader.call_args.kwargs == dict(read_only=True, keep_links=False,
                                               keep_vba=False, data_only=False)


def test_content_and_encryption():
    failure("invalid_xlsx", preview, "d.xlsx", b"CSV", Options())
    failure("invalid_xlsx", preview, "d.xlsx", b"PK\x03\x04bad", Options())
    failure("encrypted", preview, "d.xlsx", bytes.fromhex("D0CF11E0A1B11AE1"), Options())
    failure("unsupported_type", preview, "d.xls", b"x", Options())
    data = bytearray(excel([["text"]]))
    pos = data.index(b"PK\x01\x02")
    data[pos + 8] |= 1
    failure("encrypted", preview, "d.xlsx", bytes(data), Options())


def archive(extra_entries=0, size=None, macro=False):
    target = BytesIO()
    with ZipFile(target, "w", compression=ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", b"<Types/>")
        z.writestr("xl/workbook.xml", b"")
        if size:
            z.writestr("data", b" " * (size - 8))
        if macro:
            z.writestr("xl/vbaProject.bin", b"")
        for i in range(extra_entries):
            z.writestr(str(i), b"")
    return ZipFile(target)


def test_archive_boundaries():
    with archive(998) as book:
        inspect_archive(book)
    with archive(999) as book:
        failure("too_many_entries", inspect_archive, book)
    with archive(size=MAX_EXPANDED) as book:
        inspect_archive(book)
    with archive(size=MAX_EXPANDED + 1) as book:
        failure("archive_too_large", inspect_archive, book)
    with archive(macro=True) as book:
        failure("macros", inspect_archive, book)


def test_actual_extracted_size_checked_independently(monkeypatch):
    monkeypatch.setattr(imports, "MAX_EXPANDED", 20)
    with archive() as book:
        with patch.object(book, "open", side_effect=[BytesIO(b"<Types/>"), BytesIO(b"a" * 13)]):
            assert failure("archive_too_large", inspect_archive, book)["actual"] == 21


def test_fingerprint_covers_rules_and_parameters(monkeypatch):
    data = "text\nИсходный отзыв"
    digest = csv(data)["fingerprint"]
    assert digest != csv(data + " ")["fingerprint"]
    assert digest != csv(data, duplicate_policy="keep_all")["fingerprint"]
    monkeypatch.setattr(imports, "RULES_VERSION", "next")
    assert digest != csv(data)["fingerprint"]
