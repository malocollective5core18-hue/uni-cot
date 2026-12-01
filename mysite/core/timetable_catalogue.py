"""Parse the founder's students-only workbook into a searchable course index."""

from collections import OrderedDict
import re

from openpyxl import load_workbook


DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
CODE_TITLE = re.compile(
    r"^([A-Z]{2,4}\s*\d{4,5}[A-Z]?(?:/[A-Z]{2,4}\s*\d{4,5}[A-Z]?)*)\s+(.+)$",
    re.IGNORECASE,
)


class TimetableCatalogueError(ValueError):
    """The selected student worksheet cannot produce a course catalogue."""

    def __init__(self, message, category='STUDENT_WORKBOOK_PARSE_FAILED'):
        super().__init__(message)
        self.category = category


class TimetableCatalogueStorageError(OSError):
    """The uploaded workbook exists but its backing storage cannot open it."""


def normalize_search(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _text(sheet, row, column):
    value = sheet.cell(row=row + 1, column=column + 1).value
    return str(value).strip() if value is not None else ""


def _split_code_title(raw):
    cleaned = re.sub(r"\s+", " ", str(raw or "")).strip()
    match = CODE_TITLE.match(cleaned)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return cleaned[:14], cleaned


def parse_student_timetable(file_object, sheet_name=""):
    """Return real course/cohort records with schedule availability from one XLSX."""
    try:
        workbook = load_workbook(file_object, read_only=False, data_only=True)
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
        selected = sheet_name if sheet_name else None
        if not selected:
            selected = next((name for name in workbook.sheetnames if "student" in name.casefold()), None)
        if not selected:
            raise TimetableCatalogueError(
                "The workbook does not contain its selected student worksheet.",
                category='STUDENT_WORKSHEET_MISSING',
            )
        sheet = workbook[selected]
        if sheet.max_row < 1 or sheet.max_column < 2:
            return {"institution_title": "", "courses": []}

        spans = {}
        covered_horizontal = set()
        for merged in sheet.merged_cells.ranges:
            min_col, min_row, max_col, max_row = merged.bounds
            row, column = min_row - 1, min_col - 1
            col_span, row_span = max_col - min_col + 1, max_row - min_row + 1
            spans[(row, column)] = (col_span, row_span)
            if col_span > 1:
                for covered_row in range(row, row + row_span):
                    for covered_column in range(column + 1, column + col_span):
                        covered_horizontal.add((covered_row, covered_column))

        courses = OrderedDict()
        current_cohort = ""
        institution_title = ""
        schedule_counter = 0
        row = 0
        last_row = sheet.max_row - 1
        while row <= last_row:
            column_a = _text(sheet, row, 0)
            column_b = _text(sheet, row, 1)
            if "NATIONAL INSTITUTE OF TRANSPORT" in column_a.upper():
                institution_title = column_a
                next_column_b = _text(sheet, row + 1, 1)
                if next_column_b and not next_column_b.startswith("07:00"):
                    current_cohort = next_column_b
                    row += 3
                    continue

            day = next((item for item in DAYS if item.casefold() == column_a.casefold()), "")
            if day and current_cohort:
                _day_col_span, day_height = spans.get((row, 0), (1, 3))
                if day == "Sunday" and column_b.casefold() in {"-x-", "---"}:
                    row += day_height
                    continue

                for column in range(1, 15):
                    if (row, column) in covered_horizontal:
                        continue
                    col_span, _cell_row_span = spans.get((row, column), (1, 1))
                    duration = min(col_span, 15 - column)
                    lines = []
                    for row_offset in range(day_height):
                        value = _text(sheet, row + row_offset, column)
                        if value and value != "---" and value.casefold() != "-x-":
                            lines.append(value)
                    if len(lines) < 2:
                        continue

                    if len(lines) >= 4:
                        raw_module = f"{lines[1]} ({lines[0]})"
                        lecturer, venue = lines[2], lines[3]
                    elif len(lines) == 3:
                        raw_module, lecturer, venue = lines
                    else:
                        raw_module, lecturer, venue = lines[0], lines[1], "TBA"

                    code, title = _split_code_title(raw_module)
                    key = (normalize_search(current_cohort), normalize_search(code), normalize_search(title))
                    course = courses.setdefault(key, {
                        "cohort": current_cohort,
                        "code": code,
                        "title": title,
                        "schedules": [],
                    })
                    schedule_counter += 1
                    start_slot = column - 1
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
                continue
            row += 1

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
