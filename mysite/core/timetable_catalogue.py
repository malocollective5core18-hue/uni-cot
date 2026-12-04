"""Parse student timetable worksheets into a searchable course index."""

from collections import OrderedDict
import re
from xml.etree import ElementTree as ET

from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries


DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
DAY_PREFIX = re.compile(r"^\s*(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b", re.IGNORECASE)
TIME_RANGE = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})(?!\d)")
MODULE_CODE = re.compile(
    r"^([A-Z]{1,8}\s*(?:-\s*)?\d{3,6}[A-Z]?(?:\s*/\s*[A-Z]{1,8}\s*(?:-\s*)?\d{3,6}[A-Z]?)*)\s*[-–—:]?\s*(.*)$",
    re.IGNORECASE,
)
MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


class TimetableCatalogueError(ValueError):
    """The selected student worksheet cannot produce a course catalogue."""

    def __init__(self, message, category='STUDENT_WORKBOOK_PARSE_FAILED'):
        super().__init__(message)
        self.category = category


class TimetableCatalogueStorageError(OSError):
    """The uploaded workbook exists but its backing storage cannot open it."""


def normalize_search(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _cell_text(rows, row, column):
    if row < 0 or column < 0 or row >= len(rows) or column >= len(rows[row]):
        return ""
    value = rows[row][column]
    return str(value).strip() if value is not None else ""


def _split_code_title(raw):
    """Split real module codes while keeping title-only modules searchable."""
    cleaned = re.sub(r"\s+", " ", str(raw or "")).strip()
    match = MODULE_CODE.match(cleaned)
    if match:
        return re.sub(r"\s+", " ", match.group(1)).strip(" -"), match.group(2).strip() or cleaned
    return "", cleaned


def _merge_spans(workbook, sheet):
    """Read merge extents from the worksheet XML without loading Excel styles."""
    spans = {}
    try:
        root = ET.fromstring(workbook._archive.read(sheet._worksheet_path))
    except (AttributeError, KeyError, ET.ParseError):
        return spans
    for merged in root.iter(f"{{{MAIN_NS}}}mergeCell"):
        reference = merged.attrib.get("ref", "")
        try:
            min_col, min_row, max_col, max_row = range_boundaries(reference)
        except ValueError:
            continue
        spans[(min_row - 1, min_col - 1)] = (max_col - min_col + 1, max_row - min_row + 1)
    return spans


def _day_name(value):
    match = DAY_PREFIX.match(str(value or ""))
    if not match:
        return ""
    normalized = match.group(1).casefold()
    return next(day for day in DAYS if day.casefold() == normalized)


def _time_header_columns(row):
    return [index for index, value in enumerate(row) if value is not None and TIME_RANGE.search(str(value))]


def _cohort_label(rows, row):
    """Find a class label in the leading cells preceding a time-header row."""
    candidates = []
    for value in rows[row][: min(5, len(rows[row]))]:
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if not text or "NATIONAL INSTITUTE OF TRANSPORT" in text.upper():
            continue
        if TIME_RANGE.search(text) or _day_name(text):
            continue
        candidates.append(text)
    return candidates[0] if candidates else ""


def _day_block_height(rows, row, merged_height):
    if merged_height > 1:
        return merged_height
    for following in range(row + 1, min(len(rows), row + 7)):
        first = _cell_text(rows, following, 0)
        if _day_name(first) or _time_header_columns(rows[following]):
            return max(1, following - row)
        if "NATIONAL INSTITUTE OF TRANSPORT" in first.upper():
            return max(1, following - row)
    return min(4, max(1, len(rows) - row))


def parse_student_timetable(file_object, sheet_name=""):
    """Return real course/cohort records from common institute timetable layouts.

    Worksheets are read in streaming mode. Cohorts may be in column A or nearby
    leading cells, weekdays may include dates, and the time grid may be wider
    than the original 14-column template.
    """
    try:
        workbook = load_workbook(file_object, read_only=True, data_only=True)
    except Exception as error:
        raise TimetableCatalogueError(
            "The student timetable workbook is invalid or unreadable.",
            category='STUDENT_WORKBOOK_INVALID',
        ) from error

    try:
        if sheet_name and sheet_name not in workbook.sheetnames:
            raise TimetableCatalogueError(
                "The selected student worksheet is missing from the uploaded workbook.",
                category='STUDENT_WORKSHEET_MISSING',
            )
        selected = sheet_name or next((name for name in workbook.sheetnames if "student" in name.casefold()), None)
        if not selected:
            raise TimetableCatalogueError(
                "The workbook does not contain its selected student worksheet.",
                category='STUDENT_WORKSHEET_MISSING',
            )
        sheet = workbook[selected]
        rows = list(sheet.iter_rows(values_only=True))
        if not rows:
            return {"institution_title": "", "courses": []}

        spans = _merge_spans(workbook, sheet)
        courses = OrderedDict()
        current_cohort = ""
        institution_title = ""
        schedule_counter = 0
        slot_columns = []

        row = 0
        while row < len(rows):
            first_cell = _cell_text(rows, row, 0)
            if "NATIONAL INSTITUTE OF TRANSPORT" in first_cell.upper():
                institution_title = first_cell
                if row + 1 < len(rows) and not _time_header_columns(rows[row + 1]):
                    candidate = _cohort_label(rows, row + 1)
                    if candidate:
                        current_cohort = candidate

            # A cohort commonly sits in column A immediately before the time row.
            next_time_columns = _time_header_columns(rows[row + 1]) if row + 1 < len(rows) else []
            if next_time_columns:
                candidate = _cohort_label(rows, row)
                if candidate:
                    current_cohort = candidate
                slot_columns = next_time_columns
                row += 1
                continue

            day = _day_name(first_cell)
            if not day or not current_cohort:
                row += 1
                continue

            day_height = _day_block_height(rows, row, spans.get((row, 0), (1, 1))[1])
            if not slot_columns:
                slot_columns = list(range(1, min(max(len(rows[row]), 2), 65)))
            first_slot_column = min(slot_columns) if slot_columns else 1
            last_slot_column = max(slot_columns) if slot_columns else first_slot_column

            if day == "Sunday" and not any(
                _cell_text(rows, row, column).casefold() not in {"", "---", "-x-", "-"}
                for column in slot_columns
            ):
                row += day_height
                continue

            for column in slot_columns:
                raw_cells = []
                for offset in range(day_height):
                    value = _cell_text(rows, row + offset, column)
                    if value and value.casefold() not in {"---", "-x-", "-", "."} and not value.casefold().startswith("timetable generated with"):
                        raw_cells.append(value)
                if not raw_cells:
                    continue

                # Course codes reliably identify the module even when a row
                # above it contains a cohort/stream note. Keep title-only
                # modules searchable when the timetable has no code.
                module_index = next(
                    (index for index, value in enumerate(raw_cells) if MODULE_CODE.match(value)),
                    0,
                )
                code, title = _split_code_title(raw_cells[module_index])
                if not title:
                    continue

                details = raw_cells[module_index + 1:]
                lecturer = details[0] if details else ""
                venue = details[1] if len(details) > 1 else "TBA"
                col_span = spans.get((row, column), (1, 1))[0]
                duration = min(col_span, last_slot_column - column + 1)
                start_slot = column - first_slot_column
                key = (normalize_search(current_cohort), normalize_search(code), normalize_search(title))
                course = courses.setdefault(key, {
                    "cohort": current_cohort,
                    "code": code,
                    "title": title,
                    "schedules": [],
                })
                schedule_counter += 1
                course["schedules"].append({
                    "id": f"imp-{schedule_counter}",
                    "cohort": current_cohort,
                    "code": code,
                    "title": title,
                    "lecturer": lecturer,
                    "day": day,
                    "startSlot": start_slot,
                    "duration": duration,
                    "venue": venue,
                    "status": None,
                })

            row += day_height

        result = []
        for course in courses.values():
            availability = []
            for schedule in course["schedules"]:
                start = 7 + schedule["startSlot"]
                end = start + schedule["duration"]
                availability.append({
                    "day": schedule["day"],
                    "time": f"{start:02d}:00–{end:02d}:00",
                    "venue": schedule["venue"] or "Venue not set",
                })
            result.append({
                "cohort": course["cohort"],
                "code": course["code"],
                "title": course["title"],
                "availability": availability,
                "schedules": course["schedules"],
            })
        return {"institution_title": institution_title, "courses": result}
    finally:
        workbook.close()
