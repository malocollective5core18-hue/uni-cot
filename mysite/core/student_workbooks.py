"""Validate and reduce founder timetable XLSX uploads without rewriting cells."""

from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO
import posixpath
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile


MAX_WORKBOOK_BYTES = 25 * 1024 * 1024
MAX_EXPANDED_WORKBOOK_BYTES = 250 * 1024 * 1024

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
DOC_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
APP_NS = "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
VT_NS = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
ET.register_namespace("", MAIN_NS)
ET.register_namespace("r", DOC_REL_NS)
ET.register_namespace("", PKG_REL_NS)
ET.register_namespace("", CONTENT_NS)


class StudentWorkbookError(ValueError):
    """An XLSX cannot safely produce the selected student timetable artifact."""


@dataclass(frozen=True)
class StudentWorkbookArtifact:
    content: bytes
    sheet_name: str
    original_bytes: int
    reduced_bytes: int
    worksheet_count_before: int
    worksheet_count_after: int = 1

    @property
    def bytes_saved(self):
        return self.original_bytes - self.reduced_bytes

    @property
    def reduction_percent(self):
        if not self.original_bytes:
            return 0.0
        return round(self.bytes_saved * 100 / self.original_bytes, 2)


def _tag(namespace, local_name):
    return f"{{{namespace}}}{local_name}"


def _xml(data, description):
    try:
        for _event, (prefix, namespace) in ET.iterparse(BytesIO(data), events=("start-ns",)):
            ET.register_namespace(prefix, namespace)
        return ET.fromstring(data)
    except ET.ParseError as error:
        raise StudentWorkbookError(f"The workbook has invalid {description} XML.") from error


def _relationship_source(path):
    if path == "_rels/.rels":
        return ""
    marker = "/_rels/"
    if marker not in path or not path.endswith(".rels"):
        return None
    directory, filename = path.split(marker, 1)
    return posixpath.join(directory, filename[:-5])


def _relationship_target(source, target):
    if target.startswith("/"):
        return target.lstrip("/")
    return posixpath.normpath(posixpath.join(posixpath.dirname(source), target))


def _read_relationships(archive, names):
    by_source = {}
    for path in names:
        source = _relationship_source(path)
        if source is None:
            continue
        root = _xml(archive.read(path), f"relationship ({path})")
        relations = []
        for item in root.findall(_tag(PKG_REL_NS, "Relationship")):
            target = item.attrib.get("Target", "")
            if item.attrib.get("TargetMode") != "External" and target:
                target = _relationship_target(source, target)
            else:
                target = None
            relations.append((item.attrib.get("Id"), target, item.attrib.get("Type", "")))
        by_source[source] = (path, root, relations)
    return by_source


def _sheet_reference_pattern(sheet_name):
    escaped = sheet_name.replace("'", "''")
    quoted = rf"'{re.escape(escaped)}'!"
    simple = ""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", sheet_name):
        simple = rf"(?<![A-Za-z0-9_.]){re.escape(sheet_name)}!"
    return re.compile(rf"(?i)(?:{quoted}|{simple})")


def _sheet_candidates(sheet_names):
    named_students = [name for name in sheet_names if "student" in name.casefold()]
    if named_students:
        return named_students, True
    return [name for name in sheet_names if "lecturer" not in name.casefold()], False


def _select_sheet(sheet_names, selected_sheet_name):
    candidates, named_student_sheets_exist = _sheet_candidates(sheet_names)
    if not candidates:
        raise StudentWorkbookError(
            "The workbook has no student worksheet and no non-Lecturer worksheet to review."
        )
    if named_student_sheets_exist:
        if selected_sheet_name in candidates:
            return selected_sheet_name
        if not selected_sheet_name and len(candidates) == 1:
            return candidates[0]
        if not selected_sheet_name:
            raise StudentWorkbookError("Choose one of the student worksheets listed in the workbook.")
        raise StudentWorkbookError("Lecturer and unrelated worksheets cannot be imported as the student timetable.")
    if not selected_sheet_name:
        raise StudentWorkbookError(
            "No worksheet name identifies the student timetable. Review the sheets and explicitly select "
            "the populated student timetable worksheet. Lecturer worksheets are excluded."
        )
    if selected_sheet_name not in candidates:
        if selected_sheet_name in sheet_names:
            raise StudentWorkbookError("Lecturer worksheets cannot be imported as the student timetable.")
        raise StudentWorkbookError("Choose a worksheet that exists in the uploaded workbook.")
    return selected_sheet_name


def _cell_has_data(cell):
    for child in cell:
        if child.tag in {_tag(MAIN_NS, "v"), _tag(MAIN_NS, "f")} and (child.text or "").strip():
            return True
        if child.tag == _tag(MAIN_NS, "is") and any((item.text or "").strip() for item in child.iter()):
            return True
    return False


def _compact_shared_strings(shared_root, worksheet_root):
    shared_cells = [
        cell for cell in worksheet_root.iter(_tag(MAIN_NS, "c"))
        if cell.attrib.get("t") == "s"
    ]
    if not shared_cells:
        if shared_root is not None:
            shared_root.attrib["count"] = "0"
            shared_root.attrib["uniqueCount"] = "0"
        return
    if shared_root is None:
        raise StudentWorkbookError("The selected worksheet references a missing shared-string table.")

    items = shared_root.findall(_tag(MAIN_NS, "si"))
    references = []
    for cell in shared_cells:
        value = cell.find(_tag(MAIN_NS, "v"))
        try:
            index = int(value.text)
        except (AttributeError, TypeError, ValueError) as error:
            raise StudentWorkbookError("The selected worksheet has an invalid shared-string reference.") from error
        if index < 0 or index >= len(items):
            raise StudentWorkbookError("The selected worksheet references a missing shared string.")
        references.append((cell, index))

    used = sorted({index for _cell, index in references})
    new_index = {old: new for new, old in enumerate(used)}
    for item in list(shared_root.findall(_tag(MAIN_NS, "si"))):
        shared_root.remove(item)
    for index in used:
        shared_root.append(deepcopy(items[index]))
    shared_root.set("count", str(len(references)))
    shared_root.set("uniqueCount", str(len(used)))
    for cell, old_index in references:
        cell.find(_tag(MAIN_NS, "v")).text = str(new_index[old_index])


def _prune_application_properties(root, removed_sheet_names):
    titles = root.find(_tag(APP_NS, "TitlesOfParts"))
    vector = titles.find(_tag(VT_NS, "vector")) if titles is not None else None
    if vector is not None:
        for item in list(vector):
            if item.text in removed_sheet_names:
                vector.remove(item)
        vector.set("size", str(len(vector)))

    heading_pairs = root.find(_tag(APP_NS, "HeadingPairs"))
    heading_vector = heading_pairs.find(_tag(VT_NS, "vector")) if heading_pairs is not None else None
    if heading_vector is not None:
        variants = heading_vector.findall(_tag(VT_NS, "variant"))
        for index in range(len(variants) - 1):
            if variants[index].findtext(_tag(VT_NS, "lpstr")) == "Worksheets":
                count_node = variants[index + 1].find(_tag(VT_NS, "i4"))
                if count_node is not None:
                    count_node.text = str(len(vector) if vector is not None else 1)
                break


def _remove_orphaned_parts(names, relationships, removed_sheet_parts, excluded_workbook_rel_ids):
    candidates = set(removed_sheet_parts)
    pending = list(removed_sheet_parts)
    while pending:
        source = pending.pop()
        relationship = relationships.get(source)
        if not relationship:
            continue
        rel_path, _root, items = relationship
        candidates.add(rel_path)
        for _rel_id, target, _rel_type in items:
            if target and target in names and target not in candidates:
                candidates.add(target)
                pending.append(target)

    protected = set()
    for source, (rel_path, _root, items) in relationships.items():
        if rel_path in candidates:
            continue
        excluded_ids = excluded_workbook_rel_ids.get(source, set())
        for rel_id, target, _rel_type in items:
            if rel_id not in excluded_ids and target in candidates:
                protected.add(target)

    pending = list(protected)
    while pending:
        source = pending.pop()
        relationship = relationships.get(source)
        if not relationship:
            continue
        _rel_path, _root, items = relationship
        for _rel_id, target, _rel_type in items:
            if target in candidates and target not in protected:
                protected.add(target)
                pending.append(target)
    return candidates - protected


def _prepare_student_workbook(upload, selected_sheet_name):
    """Return an XLSX package containing only the selected, verified sheet.

    The worksheet XML is retained byte-for-byte except for compacting its
    shared-string indexes. This preserves values, formulas, cached formula
    values, styles, dates, merged cells, dimensions, validations, and worksheet
    relationships without a lossy load/save round trip through a spreadsheet
    library.
    """
    try:
        upload.seek(0)
        content = upload.read(MAX_WORKBOOK_BYTES + 1)
    finally:
        upload.seek(0)
    if len(content) > MAX_WORKBOOK_BYTES:
        raise StudentWorkbookError("Timetable files must be 25 MB or smaller.")
    if not content:
        raise StudentWorkbookError("Choose a valid Excel .xlsx workbook.")

    try:
        source = ZipFile(BytesIO(content))
    except (BadZipFile, OSError) as error:
        raise StudentWorkbookError("The uploaded file is not a valid, readable .xlsx workbook.") from error

    with source as archive:
        if sum(member.file_size for member in archive.infolist()) > MAX_EXPANDED_WORKBOOK_BYTES:
            raise StudentWorkbookError("The expanded workbook is too large to process safely.")
        bad_member = archive.testzip()
        if bad_member:
            raise StudentWorkbookError("The workbook archive is damaged.")
        names = set(archive.namelist())
        required_parts = {"[Content_Types].xml", "xl/workbook.xml", "xl/_rels/workbook.xml.rels"}
        if not required_parts.issubset(names):
            raise StudentWorkbookError("The uploaded file is not a valid, readable .xlsx workbook.")

        workbook_root = _xml(archive.read("xl/workbook.xml"), "workbook")
        workbook_rel_root = _xml(archive.read("xl/_rels/workbook.xml.rels"), "workbook relationship")
        content_types_root = _xml(archive.read("[Content_Types].xml"), "content type")
        relationships = _read_relationships(archive, names)
        workbook_relations = relationships.get("xl/workbook.xml")
        if not workbook_relations:
            raise StudentWorkbookError("The workbook has no worksheet relationship table.")
        relation_by_id = {
            rel_id: target
            for rel_id, target, rel_type in workbook_relations[2]
            if rel_id and target and rel_type.endswith("/worksheet")
        }
        sheets_container = workbook_root.find(_tag(MAIN_NS, "sheets"))
        sheets = list(sheets_container.findall(_tag(MAIN_NS, "sheet"))) if sheets_container is not None else []
        sheet_parts = []
        for sheet in sheets:
            rel_id = sheet.attrib.get(_tag(DOC_REL_NS, "id"))
            part = relation_by_id.get(rel_id)
            if not part or part not in names:
                raise StudentWorkbookError("A worksheet is missing from the workbook package.")
            sheet_parts.append((sheet, sheet.attrib.get("name", ""), rel_id, part))
        if not sheet_parts:
            raise StudentWorkbookError("The workbook does not contain a worksheet.")

        sheet_name = _select_sheet([item[1] for item in sheet_parts], (selected_sheet_name or "").strip())
        selected_sheet, _name, selected_rel_id, selected_sheet_part = next(
            item for item in sheet_parts if item[1] == sheet_name
        )
        removed_sheet_parts = {part for _sheet, name, _rel_id, part in sheet_parts if name != sheet_name}
        removed_relationship_ids = {rel_id for _sheet, name, rel_id, _part in sheet_parts if name != sheet_name}

        worksheet_root = _xml(archive.read(selected_sheet_part), "selected worksheet")
        if not any(_cell_has_data(cell) for cell in worksheet_root.iter(_tag(MAIN_NS, "c"))):
            raise StudentWorkbookError("The selected student worksheet is empty.")

        removed_names = [name for _sheet, name, _rel_id, _part in sheet_parts if name != sheet_name]
        formula_nodes = [
            item for item in worksheet_root.iter()
            if item.tag.rsplit("}", 1)[-1] in {"f", "formula", "formula1", "formula2"}
        ]
        for formula in formula_nodes:
            expression = formula.text or ""
            if any(_sheet_reference_pattern(name).search(expression) for name in removed_names):
                raise StudentWorkbookError(
                    "The selected worksheet contains formulas or validation rules that depend on another "
                    "worksheet. Keep the dependent workbook intact and remove those references before upload."
                )

        shared_strings_part = next(
            (target for rel_id, target, rel_type in workbook_relations[2]
             if rel_type.endswith("/sharedStrings") and target),
            None,
        )
        shared_root = _xml(archive.read(shared_strings_part), "shared-string") if shared_strings_part in names else None
        _compact_shared_strings(shared_root, worksheet_root)

        sheet_index = next(index for index, item in enumerate(sheet_parts) if item[1] == sheet_name)
        defined_names = workbook_root.find(_tag(MAIN_NS, "definedNames"))
        if defined_names is not None:
            removed_defined_names = set()
            for defined_name in list(defined_names.findall(_tag(MAIN_NS, "definedName"))):
                local_index = defined_name.attrib.get("localSheetId")
                expression = defined_name.text or ""
                references_removed_sheet = any(
                    _sheet_reference_pattern(name).search(expression) for name in removed_names
                )
                if references_removed_sheet or (local_index is not None and int(local_index) != sheet_index):
                    removed_defined_names.add(defined_name.attrib.get("name", "").casefold())
                    defined_names.remove(defined_name)
                elif local_index is not None:
                    defined_name.set("localSheetId", "0")
            for formula in formula_nodes:
                expression = formula.text or ""
                if any(re.search(rf"(?i)(?<![A-Za-z0-9_.]){re.escape(name)}(?![A-Za-z0-9_.])", expression)
                       for name in removed_defined_names if name):
                    raise StudentWorkbookError(
                        "The selected worksheet uses a named range belonging to a removed worksheet."
                    )
            if not list(defined_names):
                workbook_root.remove(defined_names)

        sheets_container[:] = [selected_sheet]
        workbook_views = workbook_root.find(_tag(MAIN_NS, "bookViews"))
        if workbook_views is not None:
            for view in workbook_views.findall(_tag(MAIN_NS, "workbookView")):
                view.set("activeTab", "0")
                view.set("firstSheet", "0")
        calc_pr = workbook_root.find(_tag(MAIN_NS, "calcPr"))
        if calc_pr is not None:
            calc_pr.set("fullCalcOnLoad", "1")
            calc_pr.set("forceFullCalc", "1")

        for relation in list(workbook_rel_root.findall(_tag(PKG_REL_NS, "Relationship"))):
            if relation.attrib.get("Id") in removed_relationship_ids:
                workbook_rel_root.remove(relation)
            elif relation.attrib.get("Type", "").endswith("/calcChain"):
                workbook_rel_root.remove(relation)
                target = relation.attrib.get("Target", "")
                calc_part = _relationship_target("xl/workbook.xml", target) if target else None
                if calc_part:
                    removed_sheet_parts.add(calc_part)

        excluded_rel_ids = {"xl/workbook.xml": removed_relationship_ids}
        removed_parts = _remove_orphaned_parts(
            names,
            relationships,
            removed_sheet_parts,
            excluded_rel_ids,
        )

        deleted_overrides = {"/" + part for part in removed_parts}
        for override in list(content_types_root.findall(_tag(CONTENT_NS, "Override"))):
            if override.attrib.get("PartName") in deleted_overrides:
                content_types_root.remove(override)

        changes = {
            "xl/workbook.xml": ET.tostring(workbook_root, encoding="utf-8", xml_declaration=True),
            "xl/_rels/workbook.xml.rels": ET.tostring(workbook_rel_root, encoding="utf-8", xml_declaration=True),
            "[Content_Types].xml": ET.tostring(content_types_root, encoding="utf-8", xml_declaration=True),
            selected_sheet_part: ET.tostring(worksheet_root, encoding="utf-8", xml_declaration=True),
        }
        if shared_root is not None and shared_strings_part:
            changes[shared_strings_part] = ET.tostring(shared_root, encoding="utf-8", xml_declaration=True)
        if "docProps/app.xml" in names:
            app_properties = _xml(archive.read("docProps/app.xml"), "application properties")
            _prune_application_properties(app_properties, set(removed_names))
            changes["docProps/app.xml"] = ET.tostring(app_properties, encoding="utf-8", xml_declaration=True)

        output = BytesIO()
        with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=6) as result:
            for info in archive.infolist():
                if info.filename in removed_parts:
                    continue
                result.writestr(info.filename, changes.get(info.filename, archive.read(info.filename)))
        reduced = output.getvalue()

    try:
        with ZipFile(BytesIO(reduced)) as check:
            if check.testzip():
                raise StudentWorkbookError("The reduced student workbook failed its integrity check.")
            verified_workbook = _xml(check.read("xl/workbook.xml"), "reduced workbook")
            verified_sheets = verified_workbook.find(_tag(MAIN_NS, "sheets"))
            if verified_sheets is None or len(verified_sheets.findall(_tag(MAIN_NS, "sheet"))) != 1:
                raise StudentWorkbookError("The student-only workbook could not be verified.")
    except (BadZipFile, KeyError) as error:
        raise StudentWorkbookError("The reduced student workbook could not be verified.") from error

    return StudentWorkbookArtifact(
        content=reduced,
        sheet_name=sheet_name,
        original_bytes=len(content),
        reduced_bytes=len(reduced),
        worksheet_count_before=len(sheet_parts),
    )


def prepare_student_workbook(upload, selected_sheet_name):
    """Convert malformed or unsupported package failures into safe validation errors."""
    try:
        return _prepare_student_workbook(upload, selected_sheet_name)
    except StudentWorkbookError:
        raise
    except Exception as error:
        raise StudentWorkbookError(
            "The workbook could not be processed safely. Check that it is a valid, supported .xlsx file."
        ) from error
