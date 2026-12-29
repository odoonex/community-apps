import io
from datetime import date, datetime

import xlsxwriter

MAX_TEXT = 32_000  # Excel's own limit for a cell is 32,767


def make_xlsx(labels, rows):
    """ Return the content of an Excel file with a header and these rows. """
    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(output, {'in_memory': True, 'remove_timezone': True})
    header = workbook.add_format({'bold': True})
    formats = {
        datetime: workbook.add_format({'num_format': 'yyyy-mm-dd hh:mm'}),
        date: workbook.add_format({'num_format': 'yyyy-mm-dd'}),
        float: workbook.add_format({'num_format': '#,##0.00'}),
    }
    sheet = workbook.add_worksheet()
    sheet.freeze_panes(1, 0)
    for column, label in enumerate(labels):
        sheet.write_string(0, column, label, header)
        width = max([len(label), *(len(_text(row[column])) for row in rows[:100])])
        sheet.set_column(column, column, min(max(width + 2, 8), 50))
    if labels and rows:
        sheet.autofilter(0, 0, len(rows), len(labels) - 1)
    for line, row in enumerate(rows, start=1):
        for column, value in enumerate(row):
            if isinstance(value, bool):
                sheet.write_boolean(line, column, value)
            elif isinstance(value, (int, float)):
                sheet.write_number(line, column, value, formats[float] if isinstance(value, float) else None)
            elif isinstance(value, date) and value.year >= 1900:  # Excel knows no earlier dates
                sheet.write_datetime(line, column, value, formats[type(value)])
            elif value not in (None, ''):
                # always as text: a name like "=1+1" must not become a formula
                sheet.write_string(line, column, _text(value)[:MAX_TEXT])
    workbook.close()
    return output.getvalue()


def _text(value):
    return '' if value is None else str(value)
