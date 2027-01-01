"""Strict, reusable examination workbook parsing and PDF rendering."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time
from io import BytesIO
import base64
import hashlib
import re
import shutil
import subprocess
import unicodedata
import zlib
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from django.conf import settings
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries

from .models import FounderExamTimetableSource


EXAM_LABELS = dict(FounderExamTimetableSource.TYPE_CHOICES)
EXAM_TYPES = frozenset(EXAM_LABELS)


class ExamTimetableError(ValueError):
    """A safe, user-facing examination timetable validation error."""


class ExamCohortNotFound(ExamTimetableError):
    pass


class ExamCohortAmbiguous(ExamTimetableError):
    pass


@dataclass(frozen=True)
class ExamRecord:
    exam_date: date
    day: str
    start_time: time
    end_time: time
    course_code: str
    course_name: str
    venue: str


@dataclass(frozen=True)
class ExamGridCell:
    course: str = ''
    venue: str = ''
    blocked: bool = False
    marker: str = ''
    cohorts: str = ''
    notes: str = ''


@dataclass(frozen=True)
class ExamGridDay:
    label: str
    cells: tuple[ExamGridCell, ...]


@dataclass(frozen=True)
class ExamGrid:
    title: str
    cohort: str
    time_slots: tuple[str, ...]
    days: tuple[ExamGridDay, ...]
    subtitle: str = ''


HEADER_ALIASES = {
    'cohort': {'cohort', 'cohort code', 'class', 'class group', 'programme', 'program', 'programme group', 'program group', 'student group'},
    'date': {'date', 'exam date', 'date of exam', 'examination date', 'date of examination', 'paper date'},
    'day': {'day', 'exam day', 'examination day'},
    'time': {'time', 'exam time', 'time of exam', 'examination time', 'time slot'},
    'start': {'start', 'start time', 'exam start', 'from'},
    'end': {'end', 'end time', 'exam end', 'to'},
    'code': {'code', 'course code', 'subject code', 'module code', 'paper code'},
    'name': {'course', 'course name', 'subject name', 'module name', 'paper', 'course title', 'subject'},
    'venue': {'venue', 'room', 'room venue', 'exam venue', 'examination venue', 'hall'},
}
SHEET_NOISE = re.compile(r'\b(TEST\s*[12]|UE|EXAMINATIONS?|TIMETABLE|SCHEDULE)\b', re.I)
TIME_RANGE = re.compile(
    r'^\s*(\d{1,2}(?::\d{2})?\s*(?:AM|PM)?)\s*(?:-|–|—|\bto\b)\s*'
    r'(\d{1,2}(?::\d{2})?\s*(?:AM|PM)?)\s*$', re.I,
)
COURSE_LINE_RE = re.compile(
    r'^[A-Z]{1,6}\s*-?\s*\d{3,6}[A-Z]?(?=\s|/|,|$)', re.I,
)
VENUE_START_RE = re.compile(
    r'^(workshop|hall|laboratory|lab|room|class|studio|carpentry|building|block|centre|center)\b',
    re.I,
)
VENUE_CAPACITY_RE = re.compile(r'\(\s*\d+\s*\)\s*$')
DATE_ISO_RE = re.compile(r'(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)')
DATE_DMY_RE = re.compile(r'(?<!\d)(\d{1,2})[/. -](\d{1,2})[/. -](\d{2,4})(?!\d)')
DATE_MONTH_RE = re.compile(
    r'(?<!\d)(\d{1,2})(?:st|nd|rd|th)?[\s,/-]+([A-Za-z]{3,9})[\s,/-]+(\d{2,4})(?!\d)',
    re.I,
)
VENUE_WORDS_RE = re.compile(
    r'\b(workshop|hall|laboratory|lab|room|class|studio|carpentry|building|block|centre|center)\b',
    re.I,
)
MONTH_INDEX = {
    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6,
    'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12,
}


def exam_sources_metadata():
    sources = {source.type: source for source in FounderExamTimetableSource.objects.all()}
    result = {}
    for source_type, _label in FounderExamTimetableSource.TYPE_CHOICES:
        source = sources.get(source_type)
        has_file = bool(source and source.file and source.file.name)
        result[source_type] = {
            'type': source_type,
            'filename': source.original_filename if has_file else None,
            'version': source.version if source else 0,
            'uploaded_at': source.uploaded_at.isoformat() if source and source.uploaded_at else None,
            'has_file': has_file,
        }
    return result


def normalize_cohort(value):
    """Normalize case, punctuation, whitespace, and a trailing student count."""
    if value is None:
        return ''
    value = unicodedata.normalize('NFKC', str(value)).strip().upper()
    value = re.sub(r'\s*\(\s*\d+\s*\)\s*$', '', value)
    value = re.sub(r'(?<=[A-Z])\.(?=[A-Z])', '', value)
    value = re.sub(r'[^A-Z0-9]+', ' ', value)
    return ' '.join(value.split())


def _cohort_identity(value):
    """Normalize a cohort label while retaining a trailing class-size key."""
    if value is None:
        return ''
    value = unicodedata.normalize('NFKC', str(value)).strip().upper()
    value = re.sub(r'(?<=[A-Z])\.(?=[A-Z])', '', value)
    value = re.sub(r'[^A-Z0-9()]+', ' ', value)
    return ' '.join(value.split())


def _cell_text(value):
    if value is None:
        return ''
    return ' '.join(str(value).replace('\u00a0', ' ').split())


def _header_field(value):
    text = normalize_cohort(value)
    for field, aliases in HEADER_ALIASES.items():
        if text in {normalize_cohort(alias) for alias in aliases}:
            return field
    return None


def _load_exam_workbook(file_bytes, *, read_only=False):
    max_sheets = max(1, int(getattr(settings, 'EXAM_PDF_MAX_WORKSHEETS', 50)))
    max_rows = max(1, int(getattr(settings, 'EXAM_PDF_MAX_WORKSHEET_ROWS', 50000)))
    max_columns = max(1, int(getattr(settings, 'EXAM_PDF_MAX_WORKSHEET_COLUMNS', 512)))
    max_cells = max(1, int(getattr(settings, 'EXAM_PDF_MAX_WORKSHEET_CELLS', 2000000)))
    try:
        with ZipFile(BytesIO(file_bytes)) as archive:
            names = set(archive.namelist())
            if 'xl/workbook.xml' not in names or '[Content_Types].xml' not in names:
                raise ExamTimetableError('Upload a valid .xlsx examination workbook.')
            if sum(item.file_size for item in archive.infolist()) > 120 * 1024 * 1024:
                raise ExamTimetableError('The expanded workbook is too large to process safely.')
            worksheet_names = sorted(
                name for name in names
                if re.fullmatch(r'xl/worksheets/sheet\d+\.xml', name)
            )
            if len(worksheet_names) > max_sheets:
                raise ExamTimetableError(
                    f'The workbook has more than {max_sheets} worksheets; split it into smaller workbooks.'
                )
            for worksheet_name in worksheet_names:
                try:
                    with archive.open(worksheet_name) as worksheet_xml:
                        for _event, element in ElementTree.iterparse(worksheet_xml, events=('start',)):
                            if element.tag.rsplit('}', 1)[-1] != 'dimension':
                                continue
                            dimension = element.attrib.get('ref')
                            if dimension:
                                _min_col, _min_row, max_col, max_row = range_boundaries(dimension)
                                if (
                                    (max_row or 0) > max_rows
                                    or (max_col or 0) > max_columns
                                    or (max_row or 0) * (max_col or 0) > max_cells
                                ):
                                    raise ExamTimetableError(
                                        f'Worksheet {worksheet_name} exceeds the configured processing limit '
                                        f'({max_rows} rows, {max_columns} columns, {max_cells} cells).'
                                    )
                            break
                except ElementTree.ParseError as exc:
                    raise ExamTimetableError(
                        'The uploaded .xlsx workbook is damaged or unsupported.'
                    ) from exc
        workbook = load_workbook(BytesIO(file_bytes), read_only=read_only, data_only=True)
    except ExamTimetableError:
        raise
    except (BadZipFile, OSError, ValueError, KeyError) as exc:
        raise ExamTimetableError('The uploaded .xlsx workbook is damaged or unsupported.') from exc
    if not workbook.worksheets:
        raise ExamTimetableError('The workbook does not contain a worksheet.')
    if len(workbook.worksheets) > max_sheets:
        workbook.close()
        raise ExamTimetableError(
            f'The workbook has more than {max_sheets} worksheets; split it into smaller workbooks.'
        )
    for sheet in workbook.worksheets:
        if (
            (sheet.max_row or 0) > max_rows
            or (sheet.max_column or 0) > max_columns
            or (sheet.max_row or 0) * (sheet.max_column or 0) > max_cells
        ):
            workbook.close()
            raise ExamTimetableError(
                f'Worksheet {sheet.title} exceeds the configured processing limit '
                f'({max_rows} rows, {max_columns} columns, {max_cells} cells).'
            )
    return workbook


def inspect_exam_workbook(file_bytes):
    """Reject workbooks without both an exam table and a supported cohort key."""
    if _find_grid_sections(file_bytes):
        return
    workbook = _load_exam_workbook(file_bytes)
    supported_table = any(
        'cohort' in columns or _sheet_cohort(sheet.title)
        for sheet in workbook.worksheets
        for _header_index, columns in _find_header_rows(sheet)
    )
    if not supported_table:
        raise ExamTimetableError(
            'No supported examination table and cohort key were found. Include columns for cohort, date, '
            'course code or course name, and exam time, or name each worksheet for its cohort.'
        )


def _grid_times(row):
    """Return a full row of time labels only when it looks like a timetable header."""
    if not row or len(row) < 2:
        return ()
    values = [_cell_text(value) for value in row[1:]]
    while values and not values[-1]:
        values.pop()
    if sum(bool(TIME_RANGE.match(value)) for value in values) < 4:
        return ()
    return tuple(values)


def _normalize_year(value):
    text = str(value).strip()
    if len(text) == 2:
        number = int(text)
        return 2000 + number if number < 70 else 1900 + number
    return int(text)


def _safe_date(year, month, day):
    try:
        return date(int(year), int(month), int(day))
    except (TypeError, ValueError):
        return None


def _extract_date_from_text(value):
    text = unicodedata.normalize('NFKC', _cell_text(value))
    if not text:
        return None
    match = DATE_ISO_RE.search(text)
    if match:
        parsed = _safe_date(match.group(1), match.group(2), match.group(3))
        if parsed:
            return parsed
    match = DATE_DMY_RE.search(text)
    if match:
        day, month, year = match.groups()
        parsed = _safe_date(_normalize_year(year), month, day)
        if parsed:
            return parsed
        parsed = _safe_date(_normalize_year(year), day, month)
        if parsed:
            return parsed
    match = DATE_MONTH_RE.search(text)
    if match:
        day, month_name, year = match.groups()
        month = MONTH_INDEX.get(month_name.lower()[:3])
        if month:
            parsed = _safe_date(_normalize_year(year), month, day)
            if parsed:
                return parsed
    return None


def _excel_date_value(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if not 20000 <= float(value) <= 80000:
        return None
    try:
        from openpyxl.utils.datetime import from_excel
        parsed = from_excel(value)
    except (ImportError, ValueError, TypeError, OverflowError):
        return None
    if isinstance(parsed, datetime):
        return parsed.date()
    if isinstance(parsed, date):
        return parsed
    return None


def _format_grid_day(value_date):
    return value_date.strftime('%A %d/%m/%Y')


def _grid_day_label(value):
    if isinstance(value, datetime):
        return _format_grid_day(value.date())
    if isinstance(value, date):
        return _format_grid_day(value)
    excel_date = _excel_date_value(value)
    if excel_date:
        return _format_grid_day(excel_date)
    text = _cell_text(value)
    if not text:
        return None
    if _extract_date_from_text(text):
        return text
    if re.match(
        r'^(?:MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY|'
        r'MON|TUE|WED|THU|FRI|SAT|SUN)\b',
        text, re.I,
    ):
        return text
    return None


def _is_exam_day(value):
    return _grid_day_label(value) is not None


def _is_footer_row(row):
    joined = ' '.join(_cell_text(value).casefold() for value in (row or ()))
    return 'timetable generated' in joined or 'back to the top' in joined


def _row_has_content(row):
    return any(_cell_text(value) for value in (row or ()))


def _looks_like_course_line(value):
    text = _cell_text(value)
    if not text:
        return False
    if not COURSE_LINE_RE.match(text):
        return False
    # Room names such as "CLASS 201 - CIVIL BUILDING (36)" can resemble a
    # course code because of the leading room number; keep them as venues.
    if VENUE_START_RE.match(text) and VENUE_CAPACITY_RE.search(text):
        return False
    return True


def _looks_like_shared_cohort_line(value):
    text = _cell_text(value)
    if not text or _looks_like_course_line(text):
        return False
    if VENUE_START_RE.match(text):
        return False
    if '(' in text and ')' in text and re.search(r'\([^)]*\d[^)]*\)', text):
        if ',' in text:
            return True
        if re.match(r'^[A-Z][A-Z0-9. ]*\s*\(\s*\d+\s*\)$', text):
            return True
    return False


def _normalize_content_line(value):
    return ' '.join(_cell_text(value).casefold().split())


def _cell_value_lines(value):
    if value is None:
        return []
    text = str(value).replace('\r\n', '\n').replace('\r', '\n')
    return [line for line in (_cell_text(part) for part in text.split('\n')) if line]


def _parse_grid_cell(raw_values):
    raw_lines = []
    for value in raw_values:
        raw_lines.extend(_cell_value_lines(value))
    markers = [line for line in raw_lines if line.upper() in {'-X-', 'X'}]
    data_lines = []
    seen = set()
    for line in raw_lines:
        upper = line.upper()
        if upper in {'---', '-X-', 'X'} or re.fullmatch(r'-{2,}', line):
            continue
        key = _normalize_content_line(line)
        if key in seen:
            continue
        seen.add(key)
        data_lines.append(line)
    if not data_lines:
        if markers:
            return ExamGridCell(blocked=True, marker=markers[0])
        return ExamGridCell()

    course_indices = [
        index for index, line in enumerate(data_lines)
        if _looks_like_course_line(line)
    ]
    cohorts = []
    notes = []
    venues = []
    if course_indices:
        first_course = course_indices[0]
        for line in data_lines[:first_course]:
            if _looks_like_shared_cohort_line(line):
                cohorts.append(line)
            else:
                notes.append(line)
        for index, line in enumerate(data_lines):
            if index in course_indices:
                continue
            if index < first_course:
                continue
            venues.append(line)
        course_lines = [data_lines[index] for index in course_indices]
    else:
        remaining = list(data_lines)
        if len(remaining) >= 2 and _looks_like_shared_cohort_line(remaining[0]):
            cohorts.append(remaining.pop(0))
        course_lines = [remaining[0]] if remaining else []
        venues = remaining[1:]
    return ExamGridCell(
        course='\n'.join(course_lines),
        venue='\n'.join(venues),
        cohorts='\n'.join(cohorts),
        notes='\n'.join(notes),
    )


def _build_grid_day(day_label, rows, slot_count):
    cells = []
    for column_index in range(slot_count):
        source_column = column_index + 1
        raw_values = [
            row[source_column] if source_column < len(row or ()) else None
            for row in rows
        ]
        cells.append(_parse_grid_cell(raw_values))
    return ExamGridDay(day_label, tuple(cells))


def _find_grid_sections(file_bytes):
    """Stream timetable-shaped sheets without expanding worksheet rows or merges."""
    workbook = _load_exam_workbook(file_bytes, read_only=True)
    sections = []
    try:
        for sheet in workbook.worksheets:
            previous_rows = []
            current = None
            day_block = None

            def flush_day_block():
                nonlocal day_block
                if current is not None and day_block is not None:
                    day = _build_grid_day(
                        day_block['label'], day_block['rows'], len(current['time_slots']),
                    )
                    if day not in current['days']:
                        current['days'].append(day)
                day_block = None

            def finish_current():
                nonlocal current
                flush_day_block()
                if current is not None and current['days'] and any(
                    cell.course for day in current['days'] for cell in day.cells
                ):
                    sections.append({
                        'cohort': current['cohort'],
                        'title': current['title'],
                        'time_slots': current['time_slots'],
                        'days': tuple(current['days']),
                    })
                current = None

            for row in sheet.iter_rows(values_only=True):
                columns = _grid_times(row)
                if columns:
                    finish_current()
                    cohort_row = previous_rows[-1] if previous_rows else ()
                    cohort_b = _cell_text(cohort_row[1] if len(cohort_row) > 1 else '')
                    cohort_a = _cell_text(cohort_row[0] if cohort_row else '')
                    cohort = cohort_b or cohort_a
                    if not normalize_cohort(cohort):
                        cohort = _sheet_cohort(sheet.title)
                        if re.fullmatch(r'SHEET\s*\d*', cohort):
                            cohort = ''
                    title_row = previous_rows[-2] if len(previous_rows) > 1 else ()
                    current = {
                        'cohort': cohort,
                        'title': _cell_text(title_row[0] if title_row else ''),
                        'time_slots': columns,
                        'days': [],
                    } if normalize_cohort(cohort) else None
                    day_block = None
                elif current is not None:
                    label = _grid_day_label(row[0] if row else None)
                    if label is not None:
                        flush_day_block()
                        day_block = {'label': label, 'rows': [row]}
                    elif _is_footer_row(row):
                        finish_current()
                    elif day_block is not None:
                        if _cell_text(row[0] if row else ''):
                            finish_current()
                        elif _row_has_content(row):
                            day_block['rows'].append(row)
                        else:
                            flush_day_block()
                    else:
                        pass
                previous_rows.append(row)
                if len(previous_rows) > 2:
                    previous_rows.pop(0)
            finish_current()
    finally:
        workbook.close()
    return sections

def extract_exam_timetable(file_bytes, cohort, diagnostic_callback=None):
    """Extract either the workbook's timetable grid or its row-oriented exam table."""
    if diagnostic_callback:
        diagnostic_callback('EXAM_PDF_WORKBOOK_VALIDATION')
        diagnostic_callback('EXAM_PDF_WORKSHEET_SCAN')
    sections = _find_grid_sections(file_bytes)
    if sections:
        if diagnostic_callback:
            diagnostic_callback('EXAM_PDF_COURSE_MATCHING')
        selected_label = _resolve_target(cohort, [section['cohort'] for section in sections])
        matches = [section for section in sections if _cohort_identity(section['cohort']) == selected_label]
        if len(matches) != 1:
            raise ExamCohortAmbiguous(
                f'The cohort {cohort} appears in multiple examination timetable sections.'
            )
        section = matches[0]
        if diagnostic_callback:
            diagnostic_callback('EXAM_PDF_EXAM_EXTRACTION')
        return ExamGrid(
            title=section['title'], cohort=section['cohort'],
            time_slots=section['time_slots'], days=section['days'],
        )
    return extract_cohort_records(file_bytes, cohort, diagnostic_callback=diagnostic_callback)


def _expanded_rows(sheet):
    rows = [[cell.value for cell in row] for row in sheet.iter_rows()]
    for merged in sheet.merged_cells.ranges:
        value = sheet.cell(merged.min_row, merged.min_col).value
        for row_index in range(merged.min_row - 1, merged.max_row):
            for col_index in range(merged.min_col - 1, merged.max_col):
                while len(rows) <= row_index:
                    rows.append([])
                while len(rows[row_index]) <= col_index:
                    rows[row_index].append(None)
                rows[row_index][col_index] = value
    return rows


def _find_header_rows(sheet, rows=None):
    result = []
    for row_index, row in enumerate(_expanded_rows(sheet) if rows is None else rows):
        columns = {}
        for column_index, value in enumerate(row):
            field = _header_field(value)
            if field and field not in columns:
                columns[field] = column_index
        if 'date' in columns and ('code' in columns or 'name' in columns) and (
            'time' in columns or ('start' in columns and 'end' in columns)
        ):
            result.append((row_index, columns))
    return result


def _sheet_cohort(sheet_title):
    title = SHEET_NOISE.sub(' ', unicodedata.normalize('NFKC', sheet_title))
    return _cohort_identity(title)


def _resolve_target(cohort, candidates):
    target = _cohort_identity(cohort)
    if not target:
        raise ExamTimetableError('This tenant has no saved cohort in its class timetable.')
    labels = sorted({_cohort_identity(value) for value in candidates if _cohort_identity(value)})
    exact = [label for label in labels if label == target]
    if exact:
        return exact[0]
    target_base = normalize_cohort(target)
    same_base = [label for label in labels if normalize_cohort(label) == target_base]
    if len(same_base) == 1:
        return same_base[0]
    if len(same_base) > 1:
        raise ExamCohortAmbiguous(
            f'The cohort {cohort} matches multiple examination sections: {", ".join(same_base)}.'
        )
    related_sections = [
        label for label in labels
        if label.startswith(target + ' ') or normalize_cohort(label).startswith(target_base + ' ')
    ]
    related_sections = sorted(set(related_sections))
    if len(related_sections) > 1:
        raise ExamCohortAmbiguous(
            f'The cohort {cohort} matches multiple examination sections: {", ".join(related_sections)}.'
        )
    raise ExamCohortNotFound(f'No examination timetable section matches cohort {cohort}.')


def _parse_date(value, row_number):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    excel_date = _excel_date_value(value)
    if excel_date:
        return excel_date
    parsed = _extract_date_from_text(value)
    if parsed:
        return parsed
    raise ExamTimetableError(f'Row {row_number} has an invalid or missing examination date.')


def _parse_time(value, row_number):
    if isinstance(value, datetime):
        return value.time().replace(second=0, microsecond=0)
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0)
    text = _cell_text(value).upper().replace('.', ':')
    for pattern in ('%H:%M', '%H%M', '%I:%M %p', '%I %p', '%I:%M%p'):
        try:
            return datetime.strptime(text, pattern).time()
        except ValueError:
            continue
    raise ExamTimetableError(f'Row {row_number} has an invalid examination time.')


def _time_values(row, columns, row_number):
    if 'start' in columns and 'end' in columns:
        return (
            _parse_time(row[columns['start']] if columns['start'] < len(row) else None, row_number),
            _parse_time(row[columns['end']] if columns['end'] < len(row) else None, row_number),
        )
    raw = row[columns['time']] if columns['time'] < len(row) else None
    if isinstance(raw, (time, datetime)):
        start = _parse_time(raw, row_number)
        return start, start
    match = TIME_RANGE.match(_cell_text(raw))
    if not match:
        raise ExamTimetableError(f'Row {row_number} must contain a start and end exam time.')
    return _parse_time(match.group(1), row_number), _parse_time(match.group(2), row_number)


def extract_cohort_records(file_bytes, cohort, diagnostic_callback=None):
    """Extract strict row-oriented tables with a cohort column or cohort sheet."""
    if diagnostic_callback:
        diagnostic_callback('EXAM_PDF_WORKBOOK_VALIDATION')
    workbook = _load_exam_workbook(file_bytes)
    if diagnostic_callback:
        diagnostic_callback('EXAM_PDF_WORKSHEET_SCAN')
    tables = []
    for sheet in workbook.worksheets:
        rows = _expanded_rows(sheet)
        tables.append((sheet, rows, _find_header_rows(sheet, rows)))
    candidates = []
    for sheet, rows, headers in tables:
        candidates.append(_sheet_cohort(sheet.title))
        for _header_row, columns in headers:
            if 'cohort' in columns:
                candidates.extend(
                    row[columns['cohort']]
                    for row in rows
                    if columns['cohort'] < len(row) and _cell_text(row[columns['cohort']])
                )
    if diagnostic_callback:
        diagnostic_callback('EXAM_PDF_COURSE_MATCHING')
    selected = _resolve_target(cohort, candidates)
    if diagnostic_callback:
        diagnostic_callback('EXAM_PDF_EXAM_EXTRACTION')
    records = []
    for sheet, rows, headers in tables:
        title_match = _sheet_cohort(sheet.title) == selected
        for header_index, columns in headers:
            row_cohort = None
            last_exam_date = None
            last_start_time = None
            last_end_time = None
            if 'cohort' not in columns and not title_match:
                continue
            for row_index in range(header_index + 1, len(rows)):
                row = rows[row_index]
                if _row_repeats_header(row, columns):
                    continue
                if 'cohort' in columns:
                    raw_cohort = row[columns['cohort']] if columns['cohort'] < len(row) else None
                    if _cell_text(raw_cohort):
                        next_cohort = _cohort_identity(raw_cohort)
                        if next_cohort != row_cohort:
                            last_exam_date = None
                            last_start_time = None
                            last_end_time = None
                        row_cohort = next_cohort
                    if row_cohort != selected:
                        continue
                values = [row[index] if index < len(row) else None for index in columns.values()]
                if not any(_cell_text(value) for value in values):
                    continue
                code = _column_text(row, columns, 'code')
                name = _column_text(row, columns, 'name')
                if not code and not name:
                    raise ExamTimetableError(
                        f'{sheet.title}, row {row_index + 1} has timetable data but no course code or name.'
                    )
                date_value = row[columns['date']] if columns['date'] < len(row) else None
                if _cell_text(date_value):
                    exam_date = _parse_date(date_value, row_index + 1)
                    last_exam_date = exam_date
                elif last_exam_date is not None:
                    exam_date = last_exam_date
                else:
                    raise ExamTimetableError(
                        f'{sheet.title}, row {row_index + 1} has an invalid or missing examination date.'
                    )
                time_present = False
                if 'start' in columns and 'end' in columns:
                    time_present = any(
                        _cell_text(row[columns[field]]) if columns[field] < len(row) else ''
                        for field in ('start', 'end')
                    )
                elif 'time' in columns:
                    time_present = _cell_text(
                        row[columns['time']] if columns['time'] < len(row) else None
                    )
                if time_present or last_start_time is None:
                    start_time, end_time = _time_values(row, columns, row_index + 1)
                    last_start_time, last_end_time = start_time, end_time
                else:
                    start_time, end_time = last_start_time, last_end_time
                if end_time < start_time:
                    raise ExamTimetableError(f'{sheet.title}, row {row_index + 1} ends before it starts.')
                day_value = _column_text(row, columns, 'day')
                records.append(ExamRecord(
                    exam_date=exam_date,
                    day=day_value or exam_date.strftime('%A'),
                    start_time=start_time,
                    end_time=end_time,
                    course_code=code,
                    course_name=name,
                    venue=_column_text(row, columns, 'venue'),
                ))
    if records:
        unique_records = []
        seen_records = set()
        for record in records:
            key = (
                record.exam_date, record.day, record.start_time, record.end_time,
                record.course_code.casefold(), record.course_name.casefold(),
                record.venue.casefold(),
            )
            if key in seen_records:
                continue
            seen_records.add(key)
            unique_records.append(record)
        records = unique_records
    if not records:
        if candidates:
            raise ExamTimetableError(f'No examination records were found for cohort {cohort}.')
        raise ExamTimetableError('No supported examination timetable layout was found.')
    return sorted(records, key=lambda item: (item.exam_date, item.start_time, item.course_code, item.course_name))


def _row_repeats_header(row, columns):
    return sum(
        1 for field, index in columns.items()
        if index < len(row) and _header_field(row[index]) == field
    ) >= 2


def _column_text(row, columns, field):
    index = columns.get(field)
    return _cell_text(row[index]) if index is not None and index < len(row) else ''


def build_exam_pdf(records, cohort, exam_type, version):
    """Render a paginated, portrait A4 PDF with a repeated table header."""
    if not records:
        raise ExamTimetableError('No examination records are available for this cohort.')
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_LEFT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, TableStyle
    except ImportError as exc:
        raise RuntimeError('PDF generation is unavailable because ReportLab is not installed.') from exc

    exam_label = EXAM_LABELS.get(exam_type, 'Examination')
    page_size = A4
    output = BytesIO()
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('ExamTitle', parent=styles['Title'], fontName='Helvetica-Bold', fontSize=17, leading=20, textColor=colors.HexColor('#123047'), alignment=TA_LEFT, spaceAfter=3)
    subtitle_style = ParagraphStyle('ExamSubtitle', parent=styles['Normal'], fontName='Helvetica', fontSize=9, leading=12, textColor=colors.HexColor('#496276'))
    cell_style = ParagraphStyle('ExamCell', parent=styles['Normal'], fontName='Helvetica', fontSize=7.5, leading=9, wordWrap='CJK')
    header_style = ParagraphStyle('ExamHeader', parent=cell_style, fontName='Helvetica-Bold', textColor=colors.white)
    document = SimpleDocTemplate(
        output, pagesize=page_size, leftMargin=12 * mm, rightMargin=12 * mm,
        topMargin=14 * mm, bottomMargin=13 * mm,
        title=f'{cohort} {exam_label} examination timetable',
        author='UNI-COT',
    )
    story = [
        Paragraph('UNI-COT', ParagraphStyle('Brand', parent=title_style, fontSize=10, leading=12, textColor=colors.HexColor('#0f766e'))),
        Paragraph(f'{exam_label} Examination Timetable', title_style),
        Paragraph(f'Cohort: {_escape_pdf(cohort)} &nbsp;&nbsp; | &nbsp;&nbsp; Source version: {version} &nbsp;&nbsp; | &nbsp;&nbsp; Generated: {timezone.localdate():%d %B %Y}', subtitle_style),
        Spacer(1, 7 * mm),
    ]
    headers = ['Date', 'Day', 'Time', 'Course code', 'Course name', 'Venue']
    data = [[Paragraph(value, header_style) for value in headers]]
    for record in records:
        values = [
            record.exam_date.strftime('%d %b %Y'),
            record.day,
            f'{record.start_time:%H:%M}' + (f' - {record.end_time:%H:%M}' if record.end_time != record.start_time else ''),
            record.course_code,
            record.course_name,
            record.venue,
        ]
        data.append([Paragraph(_escape_pdf(value), cell_style) for value in values])
    widths = [18 * mm, 15 * mm, 24 * mm, 28 * mm, 54 * mm, 47 * mm]
    table = LongTable(
        data, colWidths=widths, repeatRows=1, hAlign='LEFT',
        splitByRow=1, splitInRow=1,
    )
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#123047')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), 0.35, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f1f7f8')]),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    story.append(table)

    def draw_page(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.HexColor('#64748b'))
        canvas.drawRightString(page_size[0] - 12 * mm, 7 * mm, f'Page {doc.page}')
        canvas.restoreState()

    document.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    return output.getvalue()


def build_exam_grid_pdf(timetable, exam_type, version):
    """Render the complete compact timetable grid on landscape A4 pages."""
    if not timetable.days or not timetable.time_slots:
        raise ExamTimetableError('No examination timetable grid is available for this cohort.')
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_LEFT
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle
    except ImportError as exc:
        raise RuntimeError('PDF generation is unavailable because ReportLab is not installed.') from exc

    label = EXAM_LABELS.get(exam_type, 'Examination')
    visible_slots = tuple(range(len(timetable.time_slots)))
    cell_font_size = 6
    page_size = landscape(A4)
    output = BytesIO()
    margin = 5 * mm
    document = SimpleDocTemplate(
        output, pagesize=page_size, leftMargin=margin, rightMargin=margin,
        topMargin=margin, bottomMargin=margin,
        title=f'{timetable.cohort} {label} examination timetable', author='UNI-COT',
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'ExamGridTitle', parent=styles['Title'], fontName='Helvetica-Bold',
        fontSize=11.5, leading=13, textColor=colors.HexColor('#123047'),
        alignment=TA_LEFT, spaceAfter=2,
    )
    sub_style = ParagraphStyle(
        'ExamGridSubtitle', parent=styles['Normal'], fontName='Helvetica',
        fontSize=7, leading=8, textColor=colors.HexColor('#334155'), spaceAfter=2,
    )
    sample_heading_style = ParagraphStyle(
        'ExamGridSampleHeading', parent=sub_style, fontName='Helvetica-Bold',
        fontSize=8, leading=9, textColor=colors.HexColor('#164e63'), spaceAfter=2,
    )
    header_style = ParagraphStyle(
        'ExamGridHeader', parent=styles['Normal'], fontName='Helvetica-Bold',
        fontSize=cell_font_size, leading=cell_font_size + 1, textColor=colors.HexColor('#123047'), alignment=TA_LEFT,
    )
    day_style = ParagraphStyle(
        'ExamGridDay', parent=header_style, fontSize=cell_font_size + 0.5, leading=cell_font_size + 1.5,
    )
    cell_style = ParagraphStyle(
        'ExamGridCell', parent=styles['Normal'], fontName='Helvetica',
        fontSize=cell_font_size, leading=cell_font_size + 1.4,
        textColor=colors.HexColor('#10232e'),
    )

    version_label = 'Sample preview' if version == 'SAMPLE PREVIEW' else f'Source version: {version}'
    content_width = page_size[0] - document.leftMargin - document.rightMargin
    day_width = 18 * mm
    story = []
    office_title, office_subtitle = _office_exam_heading(timetable.title, exam_type)

    if office_title:
        story.append(Paragraph(_escape_pdf(office_title), title_style))
    else:
        story.append(Paragraph(f'{label} Examination Timetable', title_style))
    subtitle = timetable.subtitle or office_subtitle
    if subtitle:
        story.append(Paragraph(subtitle, sample_heading_style))
    story.append(Paragraph(
        f'{label} &nbsp; • &nbsp; Cohort: {_escape_pdf(timetable.cohort)}'
        f' &nbsp; • &nbsp; {_escape_pdf(version_label)}', sub_style,
    ))
    table_data = [[Paragraph('DAY / DATE', header_style)]]
    for slot_index in visible_slots:
        slot = timetable.time_slots[slot_index]
        start_end = TIME_RANGE.match(slot)
        display = f'{start_end.group(1)}<br/>{start_end.group(2)}' if start_end else _escape_pdf(slot)
        table_data[0].append(Paragraph(display, header_style))
    for day in timetable.days:
        row = [Paragraph(_compact_day_label(day.label), day_style)]
        for slot_index in visible_slots:
            cell = day.cells[slot_index] if slot_index < len(day.cells) else ExamGridCell()
            if cell.course:
                row.append(Paragraph(_grid_cell_pdf_text(cell, cell_font_size), cell_style))
            elif cell.blocked:
                row.append(cell.marker or 'X')
            else:
                row.append('')
        table_data.append(row)

    durations = [_time_slot_minutes(timetable.time_slots[index]) for index in visible_slots]
    duration_total = sum(durations) or len(durations)
    slot_widths = [(content_width - day_width) * duration / duration_total for duration in durations]
    table = LongTable(
        table_data, colWidths=[day_width, *slot_widths],
        repeatRows=1,
        hAlign='LEFT', splitByRow=1, splitInRow=1,
    )
    commands = [
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e8eef2')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.HexColor('#123047')),
        ('BACKGROUND', (0, 1), (0, -1), colors.HexColor('#edf3f7')),
        ('GRID', (0, 0), (-1, -1), 0.35, colors.HexColor('#a6b4c0')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), cell_font_size),
        ('LEFTPADDING', (0, 0), (-1, -1), 2),
        ('RIGHTPADDING', (0, 0), (-1, -1), 2),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]
    for day_index, day in enumerate(timetable.days, start=1):
        for column_index, slot_index in enumerate(visible_slots, start=1):
            cell = day.cells[slot_index] if slot_index < len(day.cells) else ExamGridCell()
            if cell.course:
                commands.append(('BACKGROUND', (column_index, day_index), (column_index, day_index), colors.HexColor('#def4e9')))
                commands.append(('BOX', (column_index, day_index), (column_index, day_index), 0.65, colors.HexColor('#16875a')))
            elif cell.blocked:
                commands.append(('BACKGROUND', (column_index, day_index), (column_index, day_index), colors.HexColor('#e5e7eb')))
    table.setStyle(TableStyle(commands))
    story.extend((Spacer(1, 1 * mm), table))

    def draw_page(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#64748b'))
        canvas.drawRightString(page_size[0] - margin, 2.5 * mm, f'Page {doc.page}')
        canvas.restoreState()

    document.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    return output.getvalue()


def _grid_cell_pdf_text(cell, cell_font_size):
    parts = []
    small_size = max(cell_font_size - 0.8, 4.5)
    if cell.cohorts:
        parts.append(f'<font size="{small_size}">{_escape_pdf(cell.cohorts)}</font>')
    if cell.notes:
        parts.append(f'<font size="{small_size}">{_escape_pdf(cell.notes)}</font>')
    if cell.course:
        parts.append(f'<b>{_escape_pdf(cell.course)}</b>')
    if cell.venue:
        parts.append(_escape_pdf(cell.venue))
    return '<br/>'.join(parts)


def _office_exam_heading(title, exam_type):
    """Split standard source workbook headings into a clean office title and line."""
    source_title = _cell_text(title)
    semester = re.search(r'\b(FIRST|SECOND|THIRD|1ST|2ND|3RD)\s+SEMESTER\b', source_title, re.I)
    year = re.search(r'\b(?:ACADEMIC\s+)?YEAR\s+(\d{4})[_/-](\d{4})\b', source_title, re.I)
    if not semester or not year:
        return source_title, ''

    institution = source_title[:semester.start()].strip(' -:|')
    if not institution:
        return source_title, ''
    test = re.search(r'\bTEST\s*(IV|III|II|I|\d+)\b', source_title, re.I)
    exam_label = f'TEST {test.group(1).upper()}' if test else {
        'ue': 'UE',
        'supplementary': EXAM_LABELS.get('supplementary', 'Supplementary'),
    }.get(exam_type, 'EXAMINATION')
    semester_label = f'{semester.group(1).upper()} SEMESTER'
    academic_year = f'YEAR {year.group(1)}/{year.group(2)}'
    subtitle = f'{_escape_pdf(semester_label)} &nbsp;&nbsp;&nbsp; {_escape_pdf(exam_label)} &nbsp;&nbsp;&nbsp; {_escape_pdf(academic_year)}'
    return institution, subtitle


def _compact_day_label(value):
    match = re.match(r'^(\w+)\s+(\d{1,2})/(\d{1,2})/(\d{4})$', _cell_text(value))
    if not match:
        return _escape_pdf(value)
    day, date_day, month, year = match.groups()
    return f'{_escape_pdf(day)}<br/>{date_day}/{month}/{year}'


def _time_slot_minutes(value):
    match = TIME_RANGE.match(_cell_text(value))
    if not match:
        return 60
    start = _parse_time(match.group(1), 0)
    end = _parse_time(match.group(2), 0)
    minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    return minutes if minutes > 0 else 60


def _escape_pdf(value):
    from xml.sax.saxutils import escape

    return escape(str(value or '')).replace('\n', '<br/>')

def _cell_content_lines(cell):
    lines = []
    for field in (cell.cohorts, cell.notes, cell.course, cell.venue):
        if field:
            lines.extend(
                line for line in str(field).split('\n')
                if _cell_text(line)
            )
    return lines


def _raw_grid_cell_parts(values):
    raw_lines = []
    for value in values:
        raw_lines.extend(_cell_value_lines(value))
    markers = [line for line in raw_lines if line.upper() in {'-X-', 'X'}]
    data_lines = []
    seen = set()
    duplicates = 0
    for line in raw_lines:
        upper = line.upper()
        if upper in {'---', '-X-', 'X'} or re.fullmatch(r'-{2,}', line):
            continue
        key = _normalize_content_line(line)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        data_lines.append(line)
    return data_lines, markers, duplicates


def _scan_raw_grid_sections(file_bytes):
    """Scan timetable grids without classifying course/venue semantics.

    This is deliberately separate from the production grid parser so validation
    can detect days, cells, or lines that the parser failed to carry forward.
    """
    workbook = _load_exam_workbook(file_bytes, read_only=True)
    sections = []
    try:
        for sheet in workbook.worksheets:
            previous_rows = []
            current = None
            day_block = None

            def flush_day():
                nonlocal day_block
                if current is not None and day_block is not None:
                    cells = []
                    for column_index in range(len(current['time_slots'])):
                        source_column = column_index + 1
                        values = [
                            row[source_column] if source_column < len(row or ()) else None
                            for row in day_block['rows']
                        ]
                        data_lines, markers, duplicates = _raw_grid_cell_parts(values)
                        cells.append({
                            'lines': tuple(data_lines),
                            'markers': tuple(markers),
                            'blocked': bool(markers) and not data_lines,
                            'duplicates': duplicates,
                        })
                    day = {
                        'label': day_block['label'],
                        'date': day_block['date'],
                        'cells': tuple(cells),
                    }
                    signature = (
                        day['label'], day['date'],
                        tuple((cell['lines'], cell['markers']) for cell in day['cells']),
                    )
                    seen = current.setdefault('_day_signatures', set())
                    if signature in seen:
                        current['duplicate_days'] = current.get('duplicate_days', 0) + 1
                    else:
                        seen.add(signature)
                        current['days'].append(day)
                day_block = None

            def finish():
                nonlocal current
                flush_day()
                if current is not None:
                    current.pop('_day_signatures', None)
                    sections.append(current)
                current = None

            row_iterator = iter(sheet.iter_rows(values_only=True))
            buffered_rows = []

            def next_row():
                if buffered_rows:
                    return buffered_rows.pop(0)
                return next(row_iterator, None)

            def upcoming_grid_header():
                first = next_row()
                if first is None:
                    return False
                if _grid_times(first):
                    buffered_rows.insert(0, first)
                    return True
                second = next_row()
                if second is None:
                    buffered_rows.insert(0, first)
                    return False
                starts_section = bool(_grid_times(second))
                buffered_rows.insert(0, second)
                buffered_rows.insert(0, first)
                return starts_section

            while True:
                row = next_row()
                if row is None:
                    break
                columns = _grid_times(row)
                if columns:
                    finish()
                    cohort_row = previous_rows[-1] if previous_rows else ()
                    cohort_b = _cell_text(cohort_row[1] if len(cohort_row) > 1 else '')
                    cohort_a = _cell_text(cohort_row[0] if cohort_row else '')
                    cohort = cohort_b or cohort_a
                    if not normalize_cohort(cohort):
                        cohort = _sheet_cohort(sheet.title)
                        if re.fullmatch(r'SHEET\s*\d*', cohort):
                            cohort = ''
                    title_row = previous_rows[-2] if len(previous_rows) > 1 else ()
                    current = {
                        'cohort': cohort,
                        'title': _cell_text(title_row[0] if title_row else ''),
                        'time_slots': columns,
                        'days': [],
                        'duplicate_days': 0,
                        'orphan_rows': [],
                    } if normalize_cohort(cohort) else None
                    day_block = None
                elif current is not None:
                    first_value = row[0] if row else None
                    label = _grid_day_label(first_value)
                    if label is not None:
                        flush_day()
                        day_date = _extract_date_from_text(first_value)
                        if not day_date:
                            day_date = _excel_date_value(first_value)
                        day_block = {'label': label, 'date': day_date, 'rows': [row]}
                    elif _is_footer_row(row):
                        finish()
                    elif day_block is not None:
                        if _cell_text(first_value):
                            if upcoming_grid_header():
                                finish()
                            else:
                                if _row_has_content(row):
                                    current['orphan_rows'].append(
                                        ' | '.join(_cell_text(row_text) for row_text in (row or ()) if _cell_text(row_text))
                                    )
                                finish()
                        elif _row_has_content(row):
                            day_block['rows'].append(row)
                        else:
                            flush_day()
                    elif _row_has_content(row):
                        if upcoming_grid_header():
                            finish()
                        else:
                            current.setdefault('orphan_rows', []).append(
                                ' | '.join(_cell_text(value) for value in (row or ()) if _cell_text(value))
                            )
                previous_rows.append(row)
                if len(previous_rows) > 2:
                    previous_rows.pop(0)
            finish()
    finally:
        workbook.close()
    return sections


def _day_identity(label):
    parsed = _extract_date_from_text(label)
    if parsed:
        return parsed.isoformat()
    return _normalize_content_line(label)


def _grid_entry_fingerprint(timetable):
    rows = []
    for day in timetable.days:
        day_key = _day_identity(day.label)
        for slot_index, cell in enumerate(day.cells):
            if cell.course or cell.venue or cell.blocked:
                rows.append('|'.join((
                    _cohort_identity(timetable.cohort),
                    day_key,
                    str(slot_index),
                    _normalize_content_line(cell.cohorts),
                    _normalize_content_line(cell.course),
                    _normalize_content_line(cell.venue),
                    _normalize_content_line(cell.notes),
                    'blocked' if cell.blocked else '',
                    _normalize_content_line(cell.marker),
                )))
    return hashlib.sha256('\n'.join(rows).encode('utf-8')).hexdigest()


def _record_fingerprint(records):
    rows = [
        '|'.join((
            record.exam_date.isoformat(),
            _normalize_content_line(record.day),
            record.start_time.isoformat(),
            record.end_time.isoformat(),
            _normalize_content_line(record.course_code),
            _normalize_content_line(record.course_name),
            _normalize_content_line(record.venue),
        ))
        for record in records
    ]
    return hashlib.sha256('\n'.join(rows).encode('utf-8')).hexdigest()


def _pdf_issue(code, message, *, severity='error', cohort='', day='', time_slot=''):
    issue = {
        'severity': severity,
        'code': code,
        'message': message,
    }
    if cohort:
        issue['cohort'] = cohort
    if day:
        issue['day'] = day
    if time_slot:
        issue['time_slot'] = time_slot
    return issue


def _decode_pdf_literal(token):
    data = token[1:-1]
    out = bytearray()
    escapes = {
        ord('n'): 10, ord('r'): 13, ord('t'): 9, ord('b'): 8,
        ord('f'): 12, ord('('): 40, ord(')'): 41, ord('\\'): 92,
    }
    index = 0
    while index < len(data):
        char = data[index]
        if char != 92:
            out.append(char)
            index += 1
            continue
        index += 1
        if index >= len(data):
            break
        following = data[index]
        if 48 <= following <= 55:
            digits = bytes((following,))
            index += 1
            for _ in range(2):
                if index < len(data) and 48 <= data[index] <= 55:
                    digits += bytes((data[index],))
                    index += 1
                else:
                    break
            out.append(int(digits, 8) & 0xff)
            continue
        if following in (10, 13):
            if following == 13 and index + 1 < len(data) and data[index + 1] == 10:
                index += 2
            else:
                index += 1
            continue
        out.append(escapes.get(following, following))
        index += 1
    return out.decode('cp1252', errors='replace')


def _extract_pdf_content_stream_text(stream):
    chunks = []
    for text_block in re.finditer(rb'BT\b(.*?)\bET\b', stream, re.S):
        block = text_block.group(1)
        for match in re.finditer(rb'\((?:\\.|[^\\()])*\)', block, re.S):
            chunks.append(_decode_pdf_literal(match.group(0)))
        for match in re.finditer(rb'<([0-9A-Fa-f\s]+)>', block):
            try:
                chunks.append(bytes.fromhex(match.group(1).decode('ascii')).decode('cp1252', errors='replace'))
            except (ValueError, UnicodeDecodeError):
                continue
    return ' '.join(chunk for chunk in chunks if chunk)


def _builtin_pdf_text(pdf_bytes):
    chunks = []
    for match in re.finditer(rb'stream\r?\n(.*?)endstream', pdf_bytes, re.S):
        raw = match.group(1).strip(b'\r\n')
        decoded = None
        if raw.endswith(b'~>'):
            try:
                decoded = zlib.decompress(base64.a85decode(raw, adobe=True))
            except Exception:
                decoded = None
        if decoded is None:
            for candidate in (raw, raw.strip()):
                try:
                    decoded = zlib.decompress(candidate)
                    break
                except Exception:
                    continue
        if decoded is None:
            try:
                decoded = base64.a85decode(raw, adobe=True)
            except Exception:
                decoded = None
        if decoded:
            chunk = _extract_pdf_content_stream_text(decoded)
            if chunk:
                chunks.append(chunk)
    return ' '.join(chunks)


def _extract_pdf_text(pdf_bytes):
    text = _builtin_pdf_text(pdf_bytes)
    if text and len(_compact_pdf_token(text)) >= 8:
        return text
    executable = shutil.which('pdftotext')
    if not executable:
        return text or None
    try:
        result = subprocess.run(
            [executable, '-layout', '-', '-'], input=pdf_bytes,
            capture_output=True, check=False, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return text or None
    if result.returncode == 0:
        extracted = result.stdout.decode('utf-8', errors='replace')
        if extracted.strip():
            return extracted
    return text or None


def _compact_pdf_token(value):
    normalized = unicodedata.normalize('NFKC', str(value or '')).upper()
    return re.sub(r'[^A-Z0-9]+', '', normalized)


def _strip_grid_pdf_page_furniture(text, timetable):
    cleaned = re.sub(r'\bPage\s+\d+\b', ' ', text, flags=re.I)
    cleaned = re.sub(r'\bDAY\s*/\s*DATE\b', ' ', cleaned, flags=re.I)
    for slot in timetable.time_slots:
        match = TIME_RANGE.match(slot)
        tokens = (match.group(1), match.group(2)) if match else (slot,)
        for token in tokens:
            cleaned = re.sub(
                r'(?<![A-Za-z0-9])' + re.escape(token) + r'(?![A-Za-z0-9])',
                ' ', cleaned, flags=re.I,
            )
    for day in timetable.days:
        cleaned = re.sub(re.escape(day.label), ' ', cleaned, flags=re.I)
    return cleaned


def validate_grid_pdf_completeness(timetable, pdf_bytes):
    issues = []
    if not isinstance(pdf_bytes, bytes) or not pdf_bytes.startswith(b'%PDF-'):
        return [_pdf_issue(
            'PDF_SIGNATURE_INVALID',
            f'{timetable.cohort}: rendered output is not a valid PDF.',
            cohort=timetable.cohort,
        )]
    text = _extract_pdf_text(pdf_bytes)
    if not text:
        return [_pdf_issue(
            'PDF_TEXT_UNAVAILABLE',
            f'{timetable.cohort}: PDF text could not be read for completeness verification.',
            severity='warning', cohort=timetable.cohort,
        )]
    compact_pdf = _compact_pdf_token(text)
    content_compact = _compact_pdf_token(_strip_grid_pdf_page_furniture(text, timetable))

    def require(value, code, message, *, day='', time_slot='', content=False):
        token = _compact_pdf_token(value)
        haystack = content_compact if content else compact_pdf
        if token and token not in haystack:
            issues.append(_pdf_issue(
                code, message, cohort=timetable.cohort, day=day, time_slot=time_slot,
            ))

    for slot in timetable.time_slots:
        require(
            slot, 'PDF_TIME_SLOT_MISSING',
            f'{timetable.cohort}: time column {slot} is missing from the PDF.',
            time_slot=slot,
        )
    for day in timetable.days:
        require(
            day.label, 'PDF_DAY_MISSING',
            f'{timetable.cohort}: date row {day.label} is missing from the PDF.',
            day=day.label,
        )
        for slot_index, cell in enumerate(day.cells):
            slot_label = timetable.time_slots[slot_index] if slot_index < len(timetable.time_slots) else str(slot_index)
            if cell.cohorts:
                require(
                    cell.cohorts, 'PDF_COHORT_LABEL_MISSING',
                    f'{timetable.cohort} {day.label} {slot_label}: shared cohort label is missing from the PDF.',
                    day=day.label, time_slot=slot_label, content=True,
                )
            if cell.notes:
                require(
                    cell.notes, 'PDF_CELL_NOTE_MISSING',
                    f'{timetable.cohort} {day.label} {slot_label}: cell note is missing from the PDF.',
                    day=day.label, time_slot=slot_label, content=True,
                )
            if cell.course:
                require(
                    cell.course, 'PDF_COURSE_MISSING',
                    f'{timetable.cohort} {day.label} {slot_label}: course {cell.course} is missing from the PDF.',
                    day=day.label, time_slot=slot_label, content=True,
                )
            if cell.venue:
                require(
                    cell.venue, 'PDF_VENUE_MISSING',
                    f'{timetable.cohort} {day.label} {slot_label}: venue {cell.venue} is missing from the PDF.',
                    day=day.label, time_slot=slot_label, content=True,
                )
            if cell.blocked and cell.marker:
                require(
                    cell.marker, 'PDF_MARKER_MISSING',
                    f'{timetable.cohort} {day.label} {slot_label}: unavailable marker {cell.marker} is missing from the PDF.',
                    day=day.label, time_slot=slot_label, content=True,
                )
    return issues


def validate_records_pdf_completeness(records, cohort, pdf_bytes):
    if not isinstance(pdf_bytes, bytes) or not pdf_bytes.startswith(b'%PDF-'):
        return [_pdf_issue(
            'PDF_SIGNATURE_INVALID',
            f'{cohort}: rendered output is not a valid PDF.', cohort=cohort,
        )]
    text = _extract_pdf_text(pdf_bytes)
    if not text:
        return [_pdf_issue(
            'PDF_TEXT_UNAVAILABLE',
            f'{cohort}: PDF text could not be read for completeness verification.',
            severity='warning', cohort=cohort,
        )]
    compact_pdf = _compact_pdf_token(text)
    issues = []

    def require(value, code, message):
        token = _compact_pdf_token(value)
        if token and token not in compact_pdf:
            issues.append(_pdf_issue(code, message, cohort=cohort))

    for record in records:
        location = f'{record.exam_date:%d/%m/%Y} {record.start_time:%H:%M}'
        require(record.exam_date.strftime('%d %b %Y'), 'PDF_DATE_MISSING', f'{cohort} {location}: date missing from PDF.')
        require(record.day, 'PDF_DAY_MISSING', f'{cohort} {location}: day missing from PDF.')
        if record.start_time == record.end_time:
            require(
                f'{record.start_time:%H:%M}',
                'PDF_TIME_MISSING', f'{cohort} {location}: time missing from PDF.',
            )
        else:
            require(
                f'{record.start_time:%H:%M}{record.end_time:%H:%M}',
                'PDF_TIME_MISSING', f'{cohort} {location}: time missing from PDF.',
            )
        require(record.course_code, 'PDF_COURSE_CODE_MISSING', f'{cohort} {location}: course code {record.course_code} missing from PDF.')
        require(record.course_name, 'PDF_COURSE_MISSING', f'{cohort} {location}: course {record.course_name} missing from PDF.')
        require(record.venue, 'PDF_VENUE_MISSING', f'{cohort} {location}: venue {record.venue} missing from PDF.')
    return issues


def validate_rendered_exam_pdf(timetable, pdf_bytes, cohort=''):
    if isinstance(timetable, ExamGrid):
        return validate_grid_pdf_completeness(timetable, pdf_bytes)
    if isinstance(timetable, (list, tuple)):
        resolved_cohort = cohort or (getattr(timetable[0], 'cohort', '') if timetable else '')
        return validate_records_pdf_completeness(timetable, resolved_cohort, pdf_bytes)
    return []


def validate_grid_against_source(file_bytes, timetable_or_sections, *, cohort=None):
    """Compare a parsed grid (or sections) with an independent raw workbook scan."""
    if isinstance(timetable_or_sections, ExamGrid):
        parsed_sections = [{
            'cohort': timetable_or_sections.cohort,
            'title': timetable_or_sections.title,
            'time_slots': timetable_or_sections.time_slots,
            'days': timetable_or_sections.days,
        }]
    else:
        parsed_sections = list(timetable_or_sections)
    raw_sections = _scan_raw_grid_sections(file_bytes)
    issues = []
    if cohort:
        target_identity = _cohort_identity(cohort)
        raw_sections = [section for section in raw_sections if _cohort_identity(section['cohort']) == target_identity]
        parsed_sections = [section for section in parsed_sections if _cohort_identity(section['cohort']) == target_identity]

    parsed_by_cohort = {}
    for section in parsed_sections:
        parsed_by_cohort.setdefault(_cohort_identity(section['cohort']), []).append(section)
    used_parsed = set()
    expected_entries = 0
    blocked_cells = 0
    days_count = 0

    for raw in raw_sections:
        cohort_name = raw['cohort']
        if raw.get('orphan_rows'):
            issues.append(_pdf_issue(
                'ORPHAN_GRID_ROW',
                f'{cohort_name}: workbook row with timetable data but no valid dated day row: {raw["orphan_rows"][0][:160]}',
                cohort=cohort_name,
            ))
        raw_has_data = any(
            cell['lines']
            for day in raw['days'] for cell in day['cells']
        )
        for day in raw['days']:
            for cell in day['cells']:
                if cell['lines']:
                    expected_entries += 1
                elif cell['blocked']:
                    blocked_cells += 1
                if cell.get('duplicates'):
                    issues.append(_pdf_issue(
                        'SOURCE_DUPLICATE_LINE_REMOVED',
                        f'{cohort_name} {day["label"]}: removed {cell["duplicates"]} duplicate source line(s) in one cell.',
                        severity='warning', cohort=cohort_name, day=day['label'],
                    ))
        if raw.get('duplicate_days'):
            issues.append(_pdf_issue(
                'SOURCE_DUPLICATE_DAY_REMOVED',
                f'{cohort_name}: removed {raw["duplicate_days"]} exact duplicate day row(s).',
                severity='warning', cohort=cohort_name,
            ))
        if not raw_has_data:
            continue
        days_count += len(raw['days'])
        candidates = parsed_by_cohort.get(_cohort_identity(cohort_name), [])
        parsed = None
        for candidate in candidates:
            if id(candidate) not in used_parsed:
                parsed = candidate
                used_parsed.add(id(candidate))
                break
        if parsed is None:
            issues.append(_pdf_issue(
                'SOURCE_SECTION_MISSING',
                f'{cohort_name}: source section has examination entries but no extracted section was produced.',
                cohort=cohort_name,
            ))
            continue
        raw_slots = tuple(_normalize_content_line(slot) for slot in raw['time_slots'])
        parsed_slots = tuple(_normalize_content_line(slot) for slot in parsed['time_slots'])
        if raw_slots != parsed_slots:
            issues.append(_pdf_issue(
                'TIME_AXIS_MISMATCH',
                f'{cohort_name}: source time axis differs from extracted time axis.',
                cohort=cohort_name,
            ))
        raw_days = raw['days']
        parsed_days = list(parsed['days'])
        if len(raw_days) != len(parsed_days):
            if len(raw_days) > len(parsed_days):
                for missing in raw_days[len(parsed_days):]:
                    issues.append(_pdf_issue(
                        'SOURCE_DAY_MISSING',
                        f'{cohort_name}: dated day row {missing["label"]} is missing from extracted timetable.',
                        cohort=cohort_name, day=missing['label'],
                    ))
            else:
                for extra in parsed_days[len(raw_days):]:
                    issues.append(_pdf_issue(
                        'UNEXPECTED_DAY',
                        f'{cohort_name}: extracted timetable has day row {extra.label} absent from source.',
                        cohort=cohort_name, day=extra.label,
                    ))
        for day_index, raw_day in enumerate(raw_days[:len(parsed_days)]):
            parsed_day = parsed_days[day_index]
            raw_date = raw_day['date']
            parsed_date = _extract_date_from_text(parsed_day.label)
            if raw_date and parsed_date and raw_date != parsed_date:
                issues.append(_pdf_issue(
                    'DAY_DATE_MISMATCH',
                    f'{cohort_name}: source day {raw_day["label"]} parsed as {parsed_date.isoformat()}.',
                    cohort=cohort_name, day=raw_day['label'],
                ))
            elif raw_date and not parsed_date:
                issues.append(_pdf_issue(
                    'DAY_DATE_UNPARSED',
                    f'{cohort_name}: extracted day label {parsed_day.label} has no readable date.',
                    cohort=cohort_name, day=raw_day['label'],
                ))
            elif not raw_date and _normalize_content_line(raw_day['label']) != _normalize_content_line(parsed_day.label):
                issues.append(_pdf_issue(
                    'DAY_LABEL_MISMATCH',
                    f'{cohort_name}: source day label {raw_day["label"]} became {parsed_day.label}.',
                    cohort=cohort_name, day=raw_day['label'],
                ))
            for slot_index in range(max(len(raw_day['cells']), len(parsed_day.cells))):
                raw_cell = raw_day['cells'][slot_index] if slot_index < len(raw_day['cells']) else {'lines': (), 'blocked': False, 'markers': ()}
                parsed_cell = parsed_day.cells[slot_index] if slot_index < len(parsed_day.cells) else ExamGridCell()
                slot_label = raw['time_slots'][slot_index] if slot_index < len(raw['time_slots']) else str(slot_index)
                raw_counter = Counter(_normalize_content_line(line) for line in raw_cell['lines'])
                parsed_counter = Counter(
                    _normalize_content_line(line) for line in _cell_content_lines(parsed_cell)
                )
                missing_lines = list((raw_counter - parsed_counter).elements())
                extra_lines = list((parsed_counter - raw_counter).elements())
                if missing_lines:
                    issues.append(_pdf_issue(
                        'SOURCE_CELL_CONTENT_MISSING',
                        f'{cohort_name} {raw_day["label"]} {slot_label}: missing source content: {", ".join(missing_lines)[:240]}',
                        cohort=cohort_name, day=raw_day['label'], time_slot=slot_label,
                    ))
                if extra_lines:
                    issues.append(_pdf_issue(
                        'UNEXPECTED_CELL_CONTENT',
                        f'{cohort_name} {raw_day["label"]} {slot_label}: extracted content not found in source: {", ".join(extra_lines)[:240]}',
                        cohort=cohort_name, day=raw_day['label'], time_slot=slot_label,
                    ))
                if raw_cell['lines'] and parsed_cell.blocked and not parsed_cell.course:
                    issues.append(_pdf_issue(
                        'SOURCE_CELL_LOST_TO_MARKER',
                        f'{cohort_name} {raw_day["label"]} {slot_label}: source content was treated as unavailable.',
                        cohort=cohort_name, day=raw_day['label'], time_slot=slot_label,
                    ))
                if not raw_cell['lines'] and raw_cell['blocked'] and not parsed_cell.blocked:
                    issues.append(_pdf_issue(
                        'SOURCE_BLOCK_MARKER_MISSING',
                        f'{cohort_name} {raw_day["label"]} {slot_label}: unavailable marker was lost.',
                        cohort=cohort_name, day=raw_day['label'], time_slot=slot_label,
                    ))
    for section in parsed_sections:
        if id(section) not in used_parsed and not cohort:
            issues.append(_pdf_issue(
                'UNEXPECTED_SECTION',
                f'{section["cohort"]}: extracted section is not present in the source workbook.',
                cohort=section['cohort'],
            ))
    return {
        'issues': issues,
        'entries': expected_entries,
        'blocked': blocked_cells,
        'days': days_count,
    }


def _validate_row_workbook(file_bytes, exam_type, render_pdf):
    issues = []
    workbook = _load_exam_workbook(file_bytes)
    candidates = []
    seen = set()
    raw_rows_by_candidate = {}
    table_count = 0
    try:
        for sheet in workbook.worksheets:
            rows = _expanded_rows(sheet)
            headers = _find_header_rows(sheet, rows)
            sheet_candidate = _sheet_cohort(sheet.title)
            if (
                sheet_candidate
                and not re.fullmatch(r'SHEET\s*\d*', sheet_candidate)
                and not any('cohort' in columns for _header_index, columns in headers)
                and sheet_candidate not in seen
            ):
                candidates.append((sheet_candidate, sheet_candidate))
                seen.add(sheet_candidate)
            for header_index, columns in headers:
                table_count += 1
                header_candidates = []
                if sheet_candidate and 'cohort' not in columns:
                    header_candidates.append((sheet_candidate, sheet_candidate))
                if 'cohort' in columns:
                    for row in rows[header_index + 1:]:
                        raw = row[columns['cohort']] if columns['cohort'] < len(row) else None
                        if _cell_text(raw):
                            identity = _cohort_identity(raw)
                            if identity and identity not in seen:
                                header_candidates.append((identity, identity))
                                seen.add(identity)
                                candidates.append((identity, identity))
                for candidate, identity in header_candidates:
                    title_match = _sheet_cohort(sheet.title) == _cohort_identity(candidate)
                    row_cohort = None
                    for row in rows[header_index + 1:]:
                        if _row_repeats_header(row, columns):
                            continue
                        if 'cohort' in columns:
                            raw_cohort = row[columns['cohort']] if columns['cohort'] < len(row) else None
                            if _cell_text(raw_cohort):
                                row_cohort = _cohort_identity(raw_cohort)
                            if row_cohort != _cohort_identity(candidate):
                                continue
                        elif not title_match:
                            continue
                        values = [row[index] if index < len(row) else None for index in columns.values()]
                        if not any(_cell_text(value) for value in values):
                            continue
                        raw_rows_by_candidate.setdefault(identity, []).append([
                            _cell_text(value) for value in values if _cell_text(value)
                        ])
    finally:
        workbook.close()
    if table_count == 0:
        return {
            'issues': [_pdf_issue(
                'UNSUPPORTED_LAYOUT',
                'No supported row-oriented examination table was found.',
            )],
            'entries': 0, 'sections': 0, 'pdf_sections_checked': 0, 'fingerprint': '',
        }
    pdf_sections_checked = 0
    all_records = []
    for candidate, identity in candidates:
        try:
            records = extract_cohort_records(file_bytes, candidate)
        except ExamTimetableError as exc:
            issues.append(_pdf_issue(
                'ROW_EXTRACTION_FAILED',
                f'{candidate}: {exc}', cohort=candidate,
            ))
            continue
        all_records.extend(records)
        raw_rows = raw_rows_by_candidate.get(identity, [])
        raw_text = _compact_pdf_token(' '.join(' '.join(row) for row in raw_rows))
        for record in records:
            for value in (record.course_code, record.course_name, record.venue):
                token = _compact_pdf_token(value)
                if token and token not in raw_text:
                    issues.append(_pdf_issue(
                        'ROW_RECORD_NOT_IN_SOURCE',
                        f'{candidate}: extracted record value {value} was not found in source rows.',
                        cohort=candidate,
                    ))
        if render_pdf:
            try:
                pdf = build_exam_pdf(records, candidate, exam_type, 'VALIDATION')
                issues.extend(validate_records_pdf_completeness(records, candidate, pdf))
                pdf_sections_checked += 1
            except Exception as exc:
                issues.append(_pdf_issue(
                    'PDF_RENDER_FAILED',
                    f'{candidate}: could not render validation PDF ({type(exc).__name__}).',
                    cohort=candidate,
                ))
    return {
        'issues': issues,
        'entries': len(all_records),
        'sections': len(candidates),
        'pdf_sections_checked': pdf_sections_checked,
        'fingerprint': _record_fingerprint(all_records) if all_records else '',
    }


def validate_exam_workbook(file_bytes, exam_type='test1', *, render_pdf=True):
    """Validate workbook -> extracted timetable -> PDF completeness.

    Returns a JSON-safe summary with GREEN, AMBER, or RED status and an
    actionable list of issues. It never depends solely on record counts.
    """
    issues = []
    if exam_type not in EXAM_TYPES:
        exam_type = 'test1'
    sections = []
    parse_error = None
    try:
        sections = _find_grid_sections(file_bytes)
    except ExamTimetableError as exc:
        parse_error = str(exc)
    except Exception as exc:
        parse_error = f'Workbook validation failed ({type(exc).__name__}).'
    if parse_error:
        issues.append(_pdf_issue('WORKBOOK_PARSE_FAILED', parse_error))
        return {
            'status': 'RED',
            'summary': f'RED — publication blocked: {parse_error}',
            'issues': issues,
            'counts': {
                'sections': 0, 'days': 0, 'entries': 0, 'blocked_cells': 0,
                'pdf_sections_checked': 0, 'errors': 1, 'warnings': 0,
            },
            'fingerprint': '',
            'pdf_verified': False,
        }

    if sections:
        comparison = validate_grid_against_source(file_bytes, sections)
        issues.extend(comparison['issues'])
        entries = comparison['entries']
        blocked = comparison['blocked']
        days = comparison['days']
        section_count = len(sections)
        pdf_sections_checked = 0
        fingerprints = []
        for section in sections:
            timetable = ExamGrid(
                title=section['title'], cohort=section['cohort'],
                time_slots=section['time_slots'], days=section['days'],
            )
            fingerprints.append(_grid_entry_fingerprint(timetable))
            if render_pdf:
                try:
                    pdf = build_exam_grid_pdf(timetable, exam_type, 'VALIDATION')
                    issues.extend(validate_grid_pdf_completeness(timetable, pdf))
                    pdf_sections_checked += 1
                except Exception as exc:
                    issues.append(_pdf_issue(
                        'PDF_RENDER_FAILED',
                        f'{section["cohort"]}: could not render validation PDF ({type(exc).__name__}).',
                        cohort=section['cohort'],
                    ))
        fingerprint = hashlib.sha256('\n'.join(fingerprints).encode('utf-8')).hexdigest()
        pdf_verified = render_pdf and pdf_sections_checked == len(sections) and not any(
            issue['code'] in {'PDF_TEXT_UNAVAILABLE', 'PDF_RENDER_FAILED'}
            for issue in issues
        )
    else:
        raw_grid_issues = []
        try:
            raw_grid_issues = validate_grid_against_source(file_bytes, [])['issues']
        except Exception:
            raw_grid_issues = []
        if raw_grid_issues:
            issues.extend(raw_grid_issues)
            row_result = {
                'issues': [], 'entries': 0, 'sections': 0,
                'pdf_sections_checked': 0, 'fingerprint': '',
            }
        else:
            try:
                row_result = _validate_row_workbook(file_bytes, exam_type, render_pdf)
            except ExamTimetableError as exc:
                issues.append(_pdf_issue('WORKBOOK_PARSE_FAILED', str(exc)))
                row_result = {
                    'issues': [], 'entries': 0, 'sections': 0,
                    'pdf_sections_checked': 0, 'fingerprint': '',
                }
            except Exception as exc:
                issues.append(_pdf_issue(
                    'WORKBOOK_PARSE_FAILED',
                    f'Workbook validation failed ({type(exc).__name__}).',
                ))
                row_result = {
                    'issues': [], 'entries': 0, 'sections': 0,
                    'pdf_sections_checked': 0, 'fingerprint': '',
                }
        issues.extend(row_result['issues'])
        entries = row_result['entries']
        blocked = 0
        days = 0
        section_count = row_result['sections']
        pdf_sections_checked = row_result['pdf_sections_checked']
        fingerprint = row_result['fingerprint']
        pdf_verified = (
            render_pdf and section_count > 0
            and pdf_sections_checked == section_count
            and not any(
                issue['code'] in {'PDF_TEXT_UNAVAILABLE', 'PDF_RENDER_FAILED'}
                for issue in issues
            )
        )

    errors = [issue for issue in issues if issue.get('severity') == 'error']
    warnings = [issue for issue in issues if issue.get('severity') == 'warning']
    status = 'RED' if errors else ('AMBER' if warnings else 'GREEN')
    if status == 'RED':
        summary = (
            f'RED — publication blocked: {len(errors)} integrity error(s) found. '
            f'First issue: {errors[0]["message"]}'
        )
    elif status == 'AMBER':
        summary = (
            f'AMBER — review before publishing: {len(warnings)} warning(s) found. '
            f'First warning: {warnings[0]["message"]}'
        )
    else:
        verified = (
            'workbook, extraction and PDF completeness validation.'
            if pdf_verified else
            'workbook and extraction validation (PDF rendering was not checked).'
        )
        summary = (
            f'GREEN — {section_count} section(s) and {entries} examination entries passed '
            f'{verified}'
        )
    return {
        'status': status,
        'summary': summary,
        'issues': issues[:200],
        'counts': {
            'sections': section_count,
            'days': days,
            'entries': entries,
            'blocked_cells': blocked,
            'pdf_sections_checked': pdf_sections_checked,
            'errors': len(errors),
            'warnings': len(warnings),
        },
        'fingerprint': fingerprint,
        'pdf_verified': bool(pdf_verified),
    }
