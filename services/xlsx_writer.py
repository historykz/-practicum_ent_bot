"""Простой файл Excel (.xlsx) без сторонних библиотек: один лист, жирная шапка,
закреплённая первая строка, ширина колонок по содержимому."""
import io
import re
import zipfile
from xml.sax.saxutils import escape

_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _col(n: int) -> str:
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell(ref: str, value, style: int = 0) -> str:
    if value is None or value == "":
        return f'<c r="{ref}" s="{style}"/>'
    if isinstance(value, bool):
        value = "да" if value else "нет"
    if isinstance(value, (int, float)):
        return f'<c r="{ref}" s="{style}"><v>{value}</v></c>'
    text = escape(_BAD.sub("", str(value)))
    return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'


def build(headers: list, rows: list, sheet: str = "Лист1") -> bytes:
    widths = [len(str(h)) for h in headers]
    for r in rows:
        for i, v in enumerate(r[:len(headers)]):
            widths[i] = max(widths[i], min(60, len(str(v or ""))))
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w + 3}" customWidth="1"/>' for i, w in enumerate(widths))
    body = ['<row r="1">' + "".join(_cell(f"{_col(i)}1", h, 1) for i, h in enumerate(headers)) + "</row>"]
    for n, r in enumerate(rows, start=2):
        body.append(f'<row r="{n}">' + "".join(_cell(f"{_col(i)}{n}", v) for i, v in enumerate(r[:len(headers)])) + "</row>")
    sheet_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                 '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                 f'</sheetView></sheetViews><cols>{cols}</cols><sheetData>{"".join(body)}</sheetData></worksheet>')
    files = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            '</Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>',
        "xl/workbook.xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{escape(sheet[:31])}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>',
        "xl/styles.xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
            '<fill><patternFill patternType="solid"><fgColor rgb="FFE4F3EA"/></patternFill></fill></fills>'
            '<borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs>'
            '<cellXfs count="2"><xf fontId="0" fillId="0" borderId="0"/><xf fontId="1" fillId="2" borderId="0" applyFont="1" applyFill="1"/></cellXfs>'
            '</styleSheet>',
        "xl/worksheets/sheet1.xml": sheet_xml,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def build_grouped(fixed: list, groups: list, sub: list, rows: list, sheet: str = "Лист1",
                  tail: list = ()) -> bytes:
    """Таблица с шапкой в две строки (v109, экспорт результатов):
         fixed  — колонки слева на обе строки шапки (например «№», «Ученик»);
         groups — заголовки групп, каждая над len(sub) колонками (например темы);
         sub    — подписи колонок внутри группы (например «баллы», «%»);
         tail   — колонки справа на обе строки шапки (например «Итого баллы»).
    Ячейки группы объединены, две строки шапки и левые колонки закреплены."""
    n_fixed, n_sub = len(fixed), len(sub)
    width = n_fixed + len(groups) * n_sub + len(tail)
    top = list(fixed) + [g for g in groups for _ in range(n_sub)] + list(tail)
    second = [""] * n_fixed + [s for _ in groups for s in sub] + [""] * len(tail)
    widths = [len(str(h)) for h in top]
    for i in range(width):
        if second[i]:
            widths[i] = max(len(str(second[i])) + 2, 7)
    for r in rows:
        for i, v in enumerate(r[:width]):
            widths[i] = max(widths[i], min(40, len(str(v if v is not None else ""))))
    for gi, g in enumerate(groups):                     # длинное название группы — на её колонки
        start = n_fixed + gi * n_sub
        need = min(60, len(str(g)) + 2)
        have = sum(widths[start:start + n_sub])
        if have < need:
            widths[start] += need - have
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{min(w, 40) + 3}" customWidth="1"/>' for i, w in enumerate(widths))
    body = ['<row r="1">' + "".join(_cell(f"{_col(i)}1", h, 1) for i, h in enumerate(top)) + "</row>",
            '<row r="2">' + "".join(_cell(f"{_col(i)}2", h, 1) for i, h in enumerate(second)) + "</row>"]
    for n, r in enumerate(rows, start=3):
        body.append(f'<row r="{n}">' + "".join(_cell(f"{_col(i)}{n}", v) for i, v in enumerate(r[:width])) + "</row>")
    merges = [f'{_col(i)}1:{_col(i)}2' for i in range(n_fixed)]
    merges += [f'{_col(n_fixed + gi * n_sub)}1:{_col(n_fixed + gi * n_sub + n_sub - 1)}1' for gi in range(len(groups)) if n_sub > 1]
    merges += [f'{_col(n_fixed + len(groups) * n_sub + i)}1:{_col(n_fixed + len(groups) * n_sub + i)}2' for i in range(len(tail))]
    merge_xml = (f'<mergeCells count="{len(merges)}">' + "".join(f'<mergeCell ref="{m}"/>' for m in merges) + '</mergeCells>') if merges else ""
    split = f'xSplit="{n_fixed}" ' if n_fixed else ""
    sheet_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                 f'<sheetViews><sheetView workbookViewId="0"><pane {split}ySplit="2" topLeftCell="{_col(n_fixed)}3" '
                 'activePane="bottomRight" state="frozen"/></sheetView></sheetViews>'
                 f'<cols>{cols}</cols><sheetData>{"".join(body)}</sheetData>{merge_xml}</worksheet>')
    # Оболочку (стили, книга) берём у обычного build: подменяем только лист
    base = build(["x"], [], sheet)
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(base)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = sheet_xml if item.filename == "xl/worksheets/sheet1.xml" else src.read(item.filename)
            dst.writestr(item.filename, data)
    return out.getvalue()
