"""Result sets as downloadable files. CSV is written with a byte-order mark so Excel opens it with the right
characters and column splits; JSON is a list of objects (one per row)."""
import csv
import io
import json
import re

EXPORT_LIMIT = 50000          # rows of one export (the result grid itself shows the first 500)
FORMATS = {'csv': ('text/csv; charset=utf-8', 'csv'), 'json': ('application/json; charset=utf-8', 'json')}


def _cell(value):
    """A spreadsheet treats a cell starting with = + - @ as a formula; prefix such text with a quote."""
    if isinstance(value, str) and value[:1] in ('=', '+', '-', '@') and not re.fullmatch(r'-?\d+(\.\d+)?', value):
        return "'" + value
    return '' if value is None else value


def to_csv(columns, rows):
    out = io.StringIO()
    writer = csv.writer(out, lineterminator='\r\n')
    writer.writerow([_cell(c) for c in columns])
    for row in rows:
        writer.writerow([_cell(v) for v in row])
    return out.getvalue().encode('utf-8-sig')


def to_json(columns, rows):
    return json.dumps([dict(zip(columns, row)) for row in rows], ensure_ascii=False, indent=1, default=str).encode('utf-8')


def render(fmt, columns, rows):
    """(bytes, content_type, extension) for 'csv' or 'json'."""
    if fmt not in FORMATS:
        raise ValueError('Choose CSV or JSON.')
    body = to_csv(columns, rows) if fmt == 'csv' else to_json(columns, rows)
    return body, FORMATS[fmt][0], FORMATS[fmt][1]


def file_name(label, ext):
    base = re.sub(r'[^A-Za-z0-9._-]+', '_', label or 'query').strip('_')[:60] or 'query'
    return f'{base}.{ext}'
