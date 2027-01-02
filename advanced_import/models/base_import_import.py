import base64
import copy
import csv
import datetime
import io
import re
from collections import defaultdict

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_date

from odoo.addons.base_import.models.base_import import ImportValidationError

from .state import CONTEXT_KEY, ImportState, get_state

# Odoo stops a batch after about 10 records that can't be saved. The check goes on after
# them, up to this many times for each batch.
MAX_ROUNDS = 20
PROBLEM_COLUMN = 'Problem (not imported)'
SWAPPED = {'%m': '%d', '%d': '%m'}


def column_letter(index):
    letters = ''
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def is_blank_row(row):
    return not any(cell and (not isinstance(cell, str) or cell.strip()) for cell in row)


class BaseImport(models.TransientModel):
    _inherit = 'base_import.import'

    advanced_import_id = fields.Many2one('advanced.import', ondelete='set null')

    # ------------------------------------------------------------
    # The import
    # ------------------------------------------------------------

    def execute_import(self, fields, columns, options, dryrun=False):
        """ Keep a history of every import. For the import screen (when the options hold
        `advanced_import`), also check all rows and say what is wrong with each. """
        if get_state(self.env):
            return super().execute_import(fields, columns, options, dryrun=dryrun)
        self.ensure_one()
        settings = options.get('advanced_import')
        state = ImportState(dryrun=dryrun, settings=settings)
        state.res_model = self.res_model
        is_new = False
        if not dryrun:
            state.history, is_new = self._advanced_history(options)
        importer = self.with_context(**{CONTEXT_KEY: state})
        if state.screen:
            result = importer._advanced_execute(state, fields, columns, options)
        else:
            result = super(BaseImport, importer).execute_import(fields, columns, options, dryrun=dryrun)
        if state.history:
            if result.get('ids') or (state.screen and not result['advanced']['failed']):
                state.history._close_batch(state, stopped=bool(result.get('nextrow')))
            elif is_new:
                state.history.sudo().unlink()
                state.history = None
            if state.screen:
                result['advanced'].update(self._advanced_history_info(state.history))
        return result

    def _advanced_history(self, options):
        """ The batches of one file belong to one import. """
        history = self.advanced_import_id.exists()
        if int(options.get('skip') or 0) and history and history.user_id == self.env.user \
                and history.state == 'done':
            return history.sudo(False), False
        history = self.env['advanced.import'].sudo().create({
            'name': self.file_name or self.env._("File"),
            'res_model': self.res_model,
            'user_id': self.env.uid,
            'company_id': self.env.company.id,
        })
        self.advanced_import_id = history
        return history.sudo(False), True

    def _advanced_history_info(self, history):
        history = history.sudo() if history else self.env['advanced.import']
        return {
            'history_id': history.id,
            'total_created': history.created_count,
            'total_updated': history.updated_count,
        }

    def _advanced_execute(self, state, field_paths, columns, options):
        options = {key: value for key, value in options.items() if key != 'advanced_import'}
        skip = int(options.get('skip') or 0)
        problems, seen, notices = [], set(), []
        result = {}
        savepoint = self.env.cr.savepoint()
        start = skip
        complete = False
        try:
            for _round in range(MAX_ROUNDS if state.dryrun else 1):
                state.begin(start)
                result = super().execute_import(
                    field_paths, columns, dict(copy.deepcopy(options), skip=start), dryrun=state.dryrun)
                found, interrupted = self._advanced_problems(state, result, field_paths, columns, options)
                for problem in found:
                    key = (problem['from'], problem['field'], problem['message'])
                    if key not in seen:
                        seen.add(key)
                        problems.append(problem)
                if not interrupted:
                    complete = True
                    break
                last = max((p['index'] for p in found if p['phase'] == 'save'), default=None)
                if last is None or last + 1 >= (state.window_end or 0):
                    complete = True
                    break
                start = last + 1
            notices = state.notices + self._advanced_cleared_notices(state)
            failed = any(problem['level'] == 'error' for problem in problems)
        except Exception:
            savepoint.close(rollback=True)
            raise
        savepoint.close(rollback=failed or state.dryrun)
        if failed:
            self.env.invalidate_all()
        end = state.window_end
        more = end is not None and end < state.total
        problems.sort(key=lambda problem: (problem['from'] or 0, problem['field'] or ''))
        for problem in problems:
            problem.pop('index')
        return {
            'ids': [] if failed else result.get('ids') or [],
            'messages': [],
            'nextrow': end if more and not failed else 0,
            'binary_filenames': not failed and result.get('binary_filenames') or False,
            'advanced': {
                'problems': problems,
                'complete': complete or not state.dryrun,
                'notices': notices,
                'failed': failed,
                'next': end if more else 0,
                'total': state.total,
                'first_row': state.sheet_rows[skip] if skip < len(state.sheet_rows) else 0,
                'last_row': state.sheet_rows[end - 1] if end else 0,
                'created': 0 if failed else state.created,
                'updated': 0 if failed else state.updated,
                'unchanged': 0 if failed else state.unchanged,
                'skipped': 0 if failed else state.skipped,
            },
        }

    # ------------------------------------------------------------
    # The file
    # ------------------------------------------------------------

    def _read_file(self, options):
        state = get_state(self.env)
        if not state or not state.screen:
            return super()._read_file(options)
        key = repr(sorted(options.get('_html_columns') or ()))
        if key not in state.file_cache:
            length, rows = super()._read_file(options)
            state.file_cache[key] = (length, rows)
        length, rows = state.file_cache[key]
        state.raw_rows = rows
        state.file_length = length
        return length, rows

    def _read_csv(self, options):
        self._advanced_note_reader('csv')
        return super()._read_csv(options)

    def _read_xls(self, options):
        self._advanced_note_reader('xls')
        return super()._read_xls(options)

    def _read_xlsx(self, options):
        self._advanced_note_reader('xlsx')
        return super()._read_xlsx(options)

    def _read_ods(self, options):
        self._advanced_note_reader('ods')
        return super()._read_ods(options)

    def _advanced_note_reader(self, name):
        state = get_state(self.env)
        if state:
            state.reader = name

    def _advanced_content(self):
        return getattr(self.file, 'content', self.file) or b''

    def _advanced_sheet_rows(self, state, options):
        """ The row numbers as Excel shows them, for the rows that aren't blank. """
        count = len(state.raw_rows)
        numbers = None
        if state.reader == 'csv':
            text = self._advanced_content().decode(options['encoding'])
            reader = csv.reader(
                io.StringIO(text), quotechar=options['quoting'], delimiter=options.get('separator') or ',')
            numbers = [number for number, row in enumerate(reader, 1) if not is_blank_row(row)]
        elif state.reader in ('xls', 'xlsx') and state.file_length != count:
            numbers = [
                number for number, row in enumerate(self._advanced_excel_rows(state, options), 1)
                if not is_blank_row(row)
            ]
        if numbers is None or len(numbers) != count:
            numbers = list(range(1, count + 1))
        return numbers

    def _advanced_excel_rows(self, state, options):
        if state.reader == 'xlsx':
            import openpyxl  # noqa: PLC0415
            book = openpyxl.load_workbook(io.BytesIO(self._advanced_content()), data_only=True, read_only=True)
            sheet = book[options.get('sheet') or book.sheetnames[0]]
            return list(sheet.iter_rows(values_only=True))
        import xlrd  # noqa: PLC0415
        book = xlrd.open_workbook(file_contents=self._advanced_content())
        sheet = book.sheet_by_name(options.get('sheet') or book.sheet_names()[0])
        return [sheet.row_values(index) for index in range(sheet.nrows)]

    def _convert_import_data(self, fields, options):
        state = get_state(self.env)
        if not state or not state.screen:
            return super()._convert_import_data(fields, options)
        start = options.get('skip') or 0
        limit = options.get('limit')
        everything, paths = super()._convert_import_data(fields, dict(options, skip=0))
        if not state.sheet_rows:
            self._advanced_prepare(state, fields, options, everything)
        data = [everything[index] for index in state.kept]
        state.total = len(data)
        if not state.references:
            state.references = self._advanced_references(paths, data)
            if len(data) != len(everything):
                state.left_out = self._advanced_references(paths, everything)
        if not start:
            self._advanced_date_notices(state, paths, data, options)

        # A batch, with the lines that belong to its last record. Odoo's own import passes on
        # the rest of the file each time, so a problem in row 9,000 shows in the first batch.
        line_columns, other_columns = self._advanced_line_columns(paths)

        def is_line(row):
            return any(row[i] for i in line_columns) and not any(row[i] for i in other_columns)

        if not state.groups:
            state.groups = self._advanced_groups(state, paths, data, is_line)
        if state.window_end is None:
            end = min(start + limit, len(data)) if limit else len(data)
            while line_columns and end < len(data) and is_line(data[end]):
                end += 1
            state.window_end = end
        rows = [(index, list(data[index])) for index in range(start, state.window_end)]
        rows, paths = self._advanced_match(state, rows, data, paths, is_line)
        state.index_map = [index for index, _row in rows]
        return [row for _index, row in rows], paths

    def _advanced_prepare(self, state, fields, options, data):
        numbers = self._advanced_sheet_rows(state, options)
        rows = state.raw_rows
        if options.get('has_headers'):
            numbers, rows = numbers[1:], rows[1:]
        mapped = [index for index, field in enumerate(fields) if field]
        pairs = [(number, row) for number, row in zip(numbers, rows) if any(row[index] for index in mapped)]
        if len(pairs) != len(data):
            pairs = list(zip(numbers, rows))[:len(data)]
        state.kept = [index for index, (number, _row) in enumerate(pairs) if number not in state.exclude]
        state.sheet_rows = [pairs[index][0] for index in state.kept]
        state.cells = [pairs[index][1] for index in state.kept]

    def _advanced_line_columns(self, paths):
        model = self.env[self.res_model]
        lines, others = [], []
        for index, path in enumerate(paths):
            field = model._fields.get(path.split('/')[0])
            (lines if field is not None and field.type == 'one2many' else others).append(index)
        return lines, others

    def _advanced_groups(self, state, paths, data, is_line):
        """ Which rows make one record: its own row, the lines below it, and any other row
        with the same External ID or key. They are imported together or left out together. """
        groups, by_id = {}, {}
        names = ['id', '.id'] + ([state.match_field] if state.match_action != 'create' else [])
        id_columns = [paths.index(path) for path in names if path in paths]
        group = []
        for index, row in enumerate(data):
            if not group or not is_line(row):
                key = next(((column, row[column]) for column in id_columns if row[column]), None)
                group = by_id.setdefault(key, []) if key else []
            group.append(index)
            groups[index] = group
        return groups

    def _advanced_references(self, paths, data):
        """ Where the file itself makes a record: by External ID and by name. """
        references = {}
        for path, key in (('id', 'id'), (self.env[self.res_model]._rec_name or 'name', None)):
            found = {}
            if path in paths:
                column = paths.index(path)
                for index, row in enumerate(data):
                    if isinstance(row[column], str) and row[column]:
                        found.setdefault(row[column], index)
            references[key] = found
        return references

    # ------------------------------------------------------------
    # Records that are already in Odoo
    # ------------------------------------------------------------

    def _advanced_match(self, state, rows, data, paths, is_line):
        name = state.match_field
        if state.match_action not in ('update', 'skip') or name not in paths:
            return rows, paths
        if name not in self.env[self.res_model].fields_get([name], ['type']):
            return rows, paths  # not a field of this model, or not one for this person
        column = paths.index(name)
        id_columns = [paths.index(path) for path in ('id', '.id') if path in paths]

        def key_of(row):
            value = row[column]
            if not isinstance(value, str) or any(row[index] for index in id_columns):
                return ''
            return ' '.join(value.split()).lower()

        first = {}
        for index, row in enumerate(data):
            key = key_of(row)
            if key and not is_line(row):
                first.setdefault(key, index)
        keys = {key_of(row) for _index, row in rows if not is_line(row)} - {''}
        existing = self._advanced_existing(name, keys, [row[column] for _index, row in rows])
        label = self.env[self.res_model]._fields[name]._description_string(self.env)
        kept, skipping = [], False
        add_id = state.match_action == 'update' and '.id' not in paths
        for index, row in rows:
            if is_line(row):
                if not skipping:
                    kept.append((index, [*row, ''] if add_id else row))
                continue
            skipping = False
            key = key_of(row)
            res_id = ''
            if key and first[key] < index:
                state.cell_problem(
                    len(kept), name, row[column],
                    self.env._("Row %(row)s of the file has the same %(field)s.",
                               row=state.sheet_rows[first[key]], field=label),
                    self.env._("Keep one of the two rows."))
            elif len(existing.get(key, ())) > 1:
                state.cell_problem(
                    len(kept), name, row[column],
                    self.env._("%(count)s records in Odoo have this %(field)s.",
                               count=len(existing[key]), field=label),
                    self.env._("Merge them, or add a column with the External ID."))
            elif existing.get(key):
                if state.match_action == 'skip':
                    skipping = True
                    state.skipped += 1
                    continue
                res_id = str(existing[key][0])
            if add_id:
                row = [*row, res_id]
            elif res_id:
                row[paths.index('.id')] = res_id
            kept.append((index, row))
        return kept, [*paths, '.id'] if add_id else paths

    def _advanced_existing(self, name, keys, raw):
        """ :return: {value in small letters: [ids]} of the records this person can see """
        model = self.env[self.res_model]
        field = model._fields[name]
        found = defaultdict(list)
        if not keys:
            return found
        if field.store and field.type == 'char' and not field.translate and not field.company_dependent:
            model.flush_model([name])
            self.env.cr.execute(
                r"""SELECT id FROM "%s" WHERE lower(regexp_replace(trim("%s"), '\s+', ' ', 'g')) = ANY(%%s)"""
                % (model._table, name), [list(keys)])
            records = model.search([('id', 'in', [res_id for res_id, in self.env.cr.fetchall()])], order='id')
        else:
            values = {value.strip() for value in raw if isinstance(value, str) and value.strip()}
            if field.type == 'integer':
                values = {int(value) for value in values if re.fullmatch(r'-?\d+', value)}
            records = model.search([(name, 'in', list(values))], order='id')
        for record in records:
            found[' '.join(str(record[name]).split()).lower()].append(record.id)
        return found

    # ------------------------------------------------------------
    # Problems
    # ------------------------------------------------------------

    def _parse_date_from_data(self, data, index, name, field_type, options):
        def message(_value):
            pattern = options.get('datetime_format' if field_type == 'datetime' else 'date_format') \
                or options.get('date_format') or '%Y-%m-%d'
            example = datetime.datetime(2026, 12, 31, 14, 30).strftime(pattern)
            return self.env._("This isn't a date that fits the chosen format, like %s.", example)
        self._advanced_parse(
            data, index, name, message,
            lambda lines: super(BaseImport, self)._parse_date_from_data(lines, index, name, field_type, options))

    def _parse_float_from_data(self, data, index, name, options):
        self._advanced_parse(
            data, index, name, lambda _value: self.env._("This isn't a number."),
            lambda lines: super(BaseImport, self)._parse_float_from_data(lines, index, name, options))

    def _advanced_parse(self, data, index, name, message, parse):
        """ Odoo stops at the first bad value of a column. Note each of them instead. """
        state = get_state(self.env)
        if not state or not state.screen:
            return parse(data)
        values = [line[index] for line in data]
        try:
            return parse(data)
        except (ImportValidationError, AttributeError, TypeError, ValueError):
            pass
        for number, (line, value) in enumerate(zip(data, values)):
            line[index] = value
            try:
                parse([line])
            except (ImportValidationError, AttributeError, TypeError, ValueError):
                line[index] = ''
                state.cell_problem(number, name, value, message(value))
        return None

    def _advanced_problems(self, state, result, field_paths, columns, options):
        """ Turn Odoo's messages into problems with the row and column of the sheet.

        :return: (problems, whether Odoo stopped after too many of them)
        """
        problems = []
        interrupted = False
        wrong_rows = set()
        for problem in state.cell_problems:
            wrong_rows.add(problem['index'])
            problems.append(self._advanced_problem(
                state, field_paths, columns, options, problem['index'], problem['index'], problem['field'], 'value',
                message=problem['message'], hint=problem['hint'], value=problem['value']))
        messages = list(result.get('messages') or [])
        for message in messages:
            if message.get('advanced_phase') == 'value' and message.get('rows') and message['type'] == 'error':
                wrong_rows.add(message['rows']['from'])
        saving = [m for m in messages if m.get('rows') and not m.get('advanced_phase') and m['type'] == 'error']
        if len(saving) > 1 and saving[0].get('record') not in state.failed:
            # Odoo also puts the error of the whole batch on its first row
            messages.remove(saving[0])
        for message in messages:
            rows = message.get('rows')
            if not rows:
                if message.get('type') == 'warning':
                    interrupted = True
                    continue
                problems.append(self._advanced_problem(
                    state, field_paths, columns, options, None, None, message.get('field'), 'file',
                    message=message.get('message')))
                continue
            phase = message.get('advanced_phase') or 'save'
            if phase == 'save' and rows['from'] in wrong_rows:
                continue    # a wrong cell was left empty, so this may only follow from it
            path = '/'.join(message['field_path']) if message.get('field_path') else message.get('field')
            problems.append(self._advanced_problem(
                state, field_paths, columns, options, rows['from'], rows['to'], path, phase,
                message=message.get('message'), hint=self._advanced_hint(state, message, rows['from']) if phase == 'value' else '',
                value=message.get('value'), level='warning' if message['type'] == 'warning' else 'error',
                moreinfo=message.get('moreinfo') or False,
                field_type=message.get('field_type') or False))
        return problems, interrupted

    def _advanced_problem(self, state, field_paths, columns, options, first, last, path, phase, *, message, hint='',
                          value=None, level='error', moreinfo=False, field_type=False):
        index = None
        number_from = number_to = 0
        group = []
        if first is not None and state.index_map:
            index = state.index_map[min(first, len(state.index_map) - 1)]
            index_to = state.index_map[min(last, len(state.index_map) - 1)]
            group = state.groups.get(index, [index])
        plain = [field.split('@', 1)[0] if field else field for field in field_paths]
        column = plain.index(path) if path in plain else None
        if column is None and path:
            # Odoo names the field, the column can hold its External ID
            column = next((i for i, field in enumerate(plain) if field and field.split('/')[0] == path), None)
        record_end = index_to if index is not None else -1
        if index is not None:
            last_index = index_to
            if column is not None:
                # Odoo only says which record it is. Find the line with the wrong cell.
                text = str(message)
                for line in range(index, index_to + 1):
                    cell = state.cells[line][column]
                    if cell and (str(cell) == str(value or '') or "'%s'" % cell in text or '"%s"' % cell in text):
                        index = last_index = line
                        value = cell
                        break
            number_from, number_to = state.sheet_rows[index], state.sheet_rows[last_index]
        if value is None and column is not None and index is not None:
            value = state.cells[index][column]
        if isinstance(value, (datetime.date, datetime.datetime)):
            value = str(value)
        header = ''
        if column is not None:
            names = state.raw_rows[0] if options.get('has_headers') else columns
            header = str(names[column] or '') if column < len(names) else ''
        return {
            'index': record_end,
            'rows': [state.sheet_rows[line] for line in group],
            'phase': phase,
            'from': number_from,
            'to': number_to,
            'field': plain[column] if column is not None else False,
            'letter': column_letter(column) if column is not None else '',
            'column': header,
            'value': str(value)[:80] if value not in (None, False) else '',
            'message': self._advanced_text(message),
            'hint': hint or '',
            'level': level,
            'moreinfo': moreinfo,
            'field_type': field_type,
        }

    def _advanced_text(self, message):
        text = str(message or '').strip()
        if len(text) > 1 and text[0] == text[-1] == "'":
            text = text[1:-1]   # Odoo 18 puts quotes around some errors of the database
        return text

    def _advanced_hint(self, state, message, row):
        reference = message.get('advanced_reference')
        if reference:
            model_name, subfield, value = reference
            index = state.references.get(subfield, {}).get(value) if model_name == self.res_model else None
            if index is not None and state.index_map:
                here = state.index_map[min(row, len(state.index_map) - 1)]
                number = state.sheet_rows[index]
                if index > here:
                    return self.env._("Row %s makes this record. Move that row above this one.", number)
                if index < here:
                    return self.env._("Row %s makes this record, but has a problem itself.", number)
            if model_name == self.res_model and value in state.left_out.get(subfield, {}):
                return self.env._("The row that makes this record is left out.")
            return message.get('advanced_hint') or ''
        if message['type'] == 'warning':
            return self.env._("The first one is used.")
        more = message.get('moreinfo')
        if isinstance(more, str):
            return more
        if isinstance(more, (list, tuple)) and more:
            shown = ', '.join(str(value) for value in more[:8])
            return self.env._("Possible values: %s", shown + (', …' if len(more) > 8 else ''))
        return ''

    def _advanced_cleared_notices(self, state):
        model = self.env[self.res_model]
        return [
            self.env._("%(count)s empty cells will clear the field %(field)s of records in Odoo.",
                       count=count, field=model._fields[name]._description_string(self.env))
            for name, count in state.cleared.items()
        ] if state.dryrun else []

    def _advanced_date_notices(self, state, paths, data, options):
        """ 03/04/2026 can be March or April. Say how it is read when no row settles it. """
        pattern = options.get('date_format') or ''
        if not state.dryrun or '%d' not in pattern or '%m' not in pattern \
                or pattern.lower().startswith('%y'):
            return
        swapped = re.sub('%[md]', lambda match: SWAPPED[match.group()], pattern)
        model = self.env[self.res_model]
        for column, path in enumerate(paths):
            field = model._fields.get(path)
            if field is None or field.type not in ('date', 'datetime'):
                continue
            example = None
            for row in data:
                value = row[column].strip() if isinstance(row[column], str) else ''
                if not value:
                    continue
                try:
                    one = datetime.datetime.strptime(value, pattern)
                    other = datetime.datetime.strptime(value, swapped)
                except ValueError:
                    example = None
                    break
                if one != other and not example:
                    example = (value, one)
            if example:
                state.notices.append(self.env._(
                    "%(field)s: %(value)s is read as %(date)s. Choose another date format if that's wrong.",
                    field=field._description_string(self.env), value=example[0],
                    date=format_date(self.env, example[1].date(), date_format='d MMMM y')))

    # ------------------------------------------------------------
    # The rows that stay out
    # ------------------------------------------------------------

    def _get_mapping_suggestion(self, header, *args, **kwargs):
        if header and str(header).strip().lower() == PROBLEM_COLUMN.lower():
            return {}
        return super()._get_mapping_suggestion(header, *args, **kwargs)

    def advanced_problem_rows(self, options, problems):
        """ An Excel file with only these rows, and what is wrong with each in the last column.

        :param problems: list of [row in the sheet, text]
        :return: the file in base64
        """
        self.ensure_one()
        return base64.b64encode(self._advanced_problem_rows(options, problems)).decode()

    def _advanced_problem_rows(self, options, problems):
        import xlsxwriter  # noqa: PLC0415
        state = ImportState(settings={})
        reader = self.with_context(**{CONTEXT_KEY: state})
        options = dict(options)
        reader._read_file(options)
        numbers = reader._advanced_sheet_rows(state, options)
        texts = defaultdict(list)
        for number, text in problems:
            texts[int(number)].append(str(text or ''))
        rows = list(zip(numbers, state.raw_rows))
        header = None
        if options.get('has_headers') and rows:
            header, rows = rows[0][1], rows[1:]
        stream = io.BytesIO()
        with xlsxwriter.Workbook(stream, {'in_memory': True}) as book:
            sheet = book.add_worksheet()
            bold = book.add_format({'bold': True})
            styles = {
                datetime.date: book.add_format({'num_format': 'yyyy-mm-dd'}),
                datetime.datetime: book.add_format({'num_format': 'yyyy-mm-dd hh:mm:ss'}),
            }
            width = max((len(row) for row in state.raw_rows), default=0)
            line = 0
            if header is not None:
                for column, value in enumerate(header):
                    sheet.write_string(0, column, str(value), bold)
                sheet.write_string(0, width, PROBLEM_COLUMN, bold)
                line = 1
            for number, row in rows:
                if number not in texts:
                    continue
                for column, value in enumerate(row):
                    if isinstance(value, (datetime.date, datetime.datetime)):
                        sheet.write_datetime(line, column, value, styles[type(value)])
                    elif value not in (None, ''):
                        sheet.write_string(line, column, str(value))
                sheet.write_string(line, width, ' '.join(text for text in texts[number] if text))
                line += 1
        return stream.getvalue()

    def advanced_keep_problem_rows(self, options, problems):
        """ Keep the rows that weren't imported with the past import. """
        self.ensure_one()
        history = self.advanced_import_id
        if not history or history.user_id != self.env.user:
            raise UserError(self.env._("There is no import to add these rows to."))
        content = self._advanced_problem_rows(options, problems)
        name = (self.file_name or 'file').rsplit('.', 1)[0]
        if type(self.file).__name__ != 'bytes':
            content = history._attachment_raw(content)
        else:
            content = base64.b64encode(content)
        history.sudo().write({
            'left_out_file': content,
            'left_out_name': '%s - %s.xlsx' % (name, self.env._("rows left out")),
        })
        return True

    @api.model
    def advanced_match_fields(self, res_model):
        """ Fields that can tell whether a row is already in Odoo. """
        model = self.env[res_model]
        model.check_access('read')
        return [
            name for name, field in model._fields.items()
            if field.type in ('char', 'integer') and name != 'id' and not name.startswith('_')
            and (field.store or field.search) and field._description_searchable
        ]
