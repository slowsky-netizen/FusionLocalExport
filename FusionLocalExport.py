# -*- coding: utf-8 -*-
"""Fusion Local Export 1.0.1 - local multi-format exporter for Autodesk Fusion 360.

The add-in writes output files directly to a user-selected local folder.
No Fusion cloud project export or upload is initiated by this add-in.

Notes:
- DXF sketch export currently uses Sketch.saveAsDXF(), which Autodesk marks
  as retired. Its replacement ExportManager.createDXFSketchExportOptions is
  still marked Preview in the Autodesk API docs, so this add-in deliberately
  does not depend on that preview API.
- Body projections use the released Sketch.project2() API.
- PDF files are generated locally from the resulting ASCII DXF geometry.
"""

import adsk.core
import adsk.fusion
import traceback
import os
import re
import math
import time
import datetime


CMD_ID = 'FusionLocalExportCommand'
CMD_NAME = 'Local Export'
CMD_DESC = 'Экспорт CAD, mesh и 2D-геометрии в локальную папку'
WORKSPACE_ID = 'FusionSolidEnvironment'
PANEL_ID = 'SolidScriptsAddinsPanel'

_handlers = []
_app = None
_ui = None


# -----------------------------------------------------------------------------
# General utilities
# -----------------------------------------------------------------------------

def _log_exception(prefix=''):
    try:
        msg = traceback.format_exc()
        if _ui:
            _ui.messageBox((prefix + '\n' if prefix else '') + msg, 'Fusion Local Export')
    except:
        pass


def _safe_name(value):
    value = str(value or 'Export').strip()
    value = re.sub(r'[\\/:*?"<>|]+', '_', value)
    value = re.sub(r'\s+', '_', value)
    value = re.sub(r'[^\w.()\-]+', '_', value, flags=re.UNICODE)
    value = value.strip(' ._')
    return value or 'Export'


def _unique_path(folder, stem, extension, overwrite=False):
    stem = _safe_name(stem)
    extension = extension.lstrip('.').lower()
    first = os.path.join(folder, '{}.{}'.format(stem, extension))
    if overwrite or not os.path.exists(first):
        return first
    index = 2
    while True:
        candidate = os.path.join(folder, '{}_{:02d}.{}'.format(stem, index, extension))
        if not os.path.exists(candidate):
            return candidate
        index += 1


def _get_input(inputs, input_id):
    try:
        return inputs.itemById(input_id)
    except:
        return None


def _input_value(inputs, input_id, default=False):
    item = _get_input(inputs, input_id)
    if item is None:
        return default
    try:
        return item.value
    except:
        return default


def _selection_entities(selection_input):
    result = []
    if not selection_input:
        return result
    try:
        for index in range(selection_input.selectionCount):
            selection = selection_input.selection(index)
            if selection and selection.entity:
                result.append(selection.entity)
    except:
        pass
    return result


def _entity_name(entity):
    try:
        name = entity.name
        if name:
            return name
    except:
        pass
    try:
        return entity.component.name
    except:
        return 'Object'


def _is_occurrence(entity):
    try:
        return entity.objectType == adsk.fusion.Occurrence.classType()
    except:
        return False


def _is_component(entity):
    try:
        return entity.objectType == adsk.fusion.Component.classType()
    except:
        return False


def _is_body(entity):
    try:
        return entity.objectType == adsk.fusion.BRepBody.classType()
    except:
        return False


def _is_sketch(entity):
    try:
        return entity.objectType == adsk.fusion.Sketch.classType()
    except:
        return False


def _is_valid_file(path):
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except:
        return False


def _execute_export(export_manager, options, path):
    if options is None:
        raise RuntimeError('Fusion не смог создать параметры экспорта для {}'.format(path))
    result = export_manager.execute(options)
    # Some export operations return a bool; keep the file check authoritative.
    actual_path = path
    if not _is_valid_file(actual_path):
        root, ext = os.path.splitext(path)
        alternatives = []
        if ext.lower() == '.f3d':
            alternatives.append(root + '.f3z')
        elif ext.lower() == '.usdz':
            alternatives.append(root + '.usd')
        elif ext.lower() == '.usd':
            alternatives.append(root + '.usdz')
        for candidate in alternatives:
            if _is_valid_file(candidate):
                actual_path = candidate
                break
    if result is False and not _is_valid_file(actual_path):
        raise RuntimeError('Fusion вернул False при экспорте: {}'.format(os.path.basename(path)))
    if not _is_valid_file(actual_path):
        raise RuntimeError('Файл не создан или пуст: {}'.format(os.path.basename(path)))
    return actual_path


def _collect_all_bodies(root_component, only_visible=True):
    """Collect root bodies and bodies from all assembly occurrences as proxies."""
    bodies = []
    seen = set()

    def add_body(body, context_key='root'):
        try:
            if only_visible and not body.isVisible:
                return
        except:
            pass
        try:
            token = body.entityToken
        except:
            token = str(id(body))
        unique_key = '{}|{}'.format(context_key, token)
        if unique_key not in seen:
            seen.add(unique_key)
            bodies.append(body)

    try:
        for i in range(root_component.bRepBodies.count):
            add_body(root_component.bRepBodies.item(i), 'root')
    except:
        pass

    try:
        occurrences = root_component.allOccurrences
        for oi in range(occurrences.count):
            occurrence = occurrences.item(oi)
            try:
                occurrence_key = getattr(occurrence, 'entityToken', str(oi))
            except:
                occurrence_key = str(oi)
            try:
                component = occurrence.component
                for bi in range(component.bRepBodies.count):
                    native_body = component.bRepBodies.item(bi)
                    try:
                        proxy = native_body.createForAssemblyContext(occurrence)
                        add_body(proxy if proxy else native_body, occurrence_key)
                    except:
                        add_body(native_body, occurrence_key)
            except:
                continue
    except:
        pass
    return bodies


def _collect_bodies_from_cad_targets(targets, only_visible=True):
    """Collect B-Rep bodies from selected components/occurrences."""
    bodies = []
    seen = set()
    for target_index, target in enumerate(targets):
        occurrence = target if _is_occurrence(target) else None
        component = target.component if occurrence else target
        context_key = getattr(target, 'entityToken', str(target_index))
        try:
            for body_index in range(component.bRepBodies.count):
                native_body = component.bRepBodies.item(body_index)
                try:
                    if only_visible and not native_body.isVisible:
                        continue
                except:
                    pass
                body = native_body
                if occurrence:
                    try:
                        proxy = native_body.createForAssemblyContext(occurrence)
                        if proxy:
                            body = proxy
                    except:
                        pass
                try:
                    token = body.entityToken
                except:
                    token = '{}:{}'.format(context_key, body_index)
                key = '{}|{}'.format(context_key, token)
                if key not in seen:
                    seen.add(key)
                    bodies.append(body)
        except:
            continue
    return bodies


def _collect_all_sketches(root_component):
    """Collect root sketches and occurrence-context sketch proxies."""
    sketches = []
    seen = set()

    def add_sketch(sketch):
        try:
            token = sketch.entityToken
        except:
            token = str(id(sketch))
        if token not in seen:
            seen.add(token)
            sketches.append(sketch)

    try:
        for i in range(root_component.sketches.count):
            add_sketch(root_component.sketches.item(i))
    except:
        pass

    try:
        occurrences = root_component.allOccurrences
        for oi in range(occurrences.count):
            occurrence = occurrences.item(oi)
            try:
                component = occurrence.component
                for si in range(component.sketches.count):
                    native_sketch = component.sketches.item(si)
                    try:
                        proxy = native_sketch.createForAssemblyContext(occurrence)
                        add_sketch(proxy if proxy else native_sketch)
                    except:
                        add_sketch(native_sketch)
            except:
                continue
    except:
        pass
    return sketches


# -----------------------------------------------------------------------------
# Local DXF -> vector PDF conversion (no third-party dependencies)
# -----------------------------------------------------------------------------

def _read_dxf_pairs(path):
    with open(path, 'r', encoding='utf-8-sig', errors='replace') as stream:
        lines = stream.read().splitlines()
    pairs = []
    index = 0
    while index + 1 < len(lines):
        code_text = lines[index].strip()
        value = lines[index + 1].strip()
        try:
            code = int(code_text)
            pairs.append((code, value))
        except:
            pass
        index += 2
    return pairs


def _dxf_entity_records(pairs):
    records = []
    in_entities = False
    current = None
    i = 0
    while i < len(pairs):
        code, value = pairs[i]
        if code == 0 and value == 'SECTION':
            if i + 1 < len(pairs) and pairs[i + 1] == (2, 'ENTITIES'):
                in_entities = True
                current = None
                i += 2
                continue
        if in_entities and code == 0 and value == 'ENDSEC':
            if current:
                records.append(current)
                current = None
            break
        if in_entities and code == 0:
            if current:
                records.append(current)
            current = {'type': value, 'pairs': []}
        elif in_entities and current is not None:
            current['pairs'].append((code, value))
        i += 1
    if current:
        records.append(current)
    return records


def _first_value(pairs, code, default=None):
    for key, value in pairs:
        if key == code:
            try:
                return float(value)
            except:
                return default
    return default


def _values(pairs, code):
    result = []
    for key, value in pairs:
        if key == code:
            try:
                result.append(float(value))
            except:
                pass
    return result


def _lwpolyline_points(pairs):
    points = []
    current_x = None
    for code, value in pairs:
        if code == 10:
            try:
                current_x = float(value)
            except:
                current_x = None
        elif code == 20 and current_x is not None:
            try:
                points.append((current_x, float(value)))
            except:
                pass
            current_x = None
    return points


def _sample_arc(cx, cy, radius, start_deg, end_deg, segments=None):
    start = math.radians(start_deg)
    end = math.radians(end_deg)
    while end < start:
        end += 2.0 * math.pi
    span = end - start
    count = segments or max(12, int(abs(span) / (math.pi / 24.0)))
    count = min(max(count, 4), 240)
    return [
        (cx + radius * math.cos(start + span * i / float(count)),
         cy + radius * math.sin(start + span * i / float(count)))
        for i in range(count + 1)
    ]


def _sample_ellipse(pairs):
    cx = _first_value(pairs, 10, 0.0)
    cy = _first_value(pairs, 20, 0.0)
    mx = _first_value(pairs, 11, 1.0)
    my = _first_value(pairs, 21, 0.0)
    ratio = _first_value(pairs, 40, 1.0)
    start = _first_value(pairs, 41, 0.0)
    end = _first_value(pairs, 42, 2.0 * math.pi)
    while end < start:
        end += 2.0 * math.pi
    length = max(0.0, end - start)
    count = min(max(int(length / (math.pi / 32.0)), 24), 240)
    points = []
    for i in range(count + 1):
        t = start + length * i / float(count)
        # DXF major-axis vector and perpendicular minor-axis vector.
        x = cx + mx * math.cos(t) - my * ratio * math.sin(t)
        y = cy + my * math.cos(t) + mx * ratio * math.sin(t)
        points.append((x, y))
    return points


def _record_to_paths(record):
    kind = record['type'].upper()
    pairs = record['pairs']
    paths = []

    if kind == 'LINE':
        x1, y1 = _first_value(pairs, 10), _first_value(pairs, 20)
        x2, y2 = _first_value(pairs, 11), _first_value(pairs, 21)
        if None not in (x1, y1, x2, y2):
            paths.append([(x1, y1), (x2, y2)])

    elif kind == 'CIRCLE':
        cx, cy = _first_value(pairs, 10), _first_value(pairs, 20)
        radius = _first_value(pairs, 40)
        if None not in (cx, cy, radius) and radius > 0:
            points = _sample_arc(cx, cy, radius, 0.0, 360.0, 96)
            points[-1] = points[0]
            paths.append(points)

    elif kind == 'ARC':
        cx, cy = _first_value(pairs, 10), _first_value(pairs, 20)
        radius = _first_value(pairs, 40)
        start = _first_value(pairs, 50)
        end = _first_value(pairs, 51)
        if None not in (cx, cy, radius, start, end) and radius > 0:
            paths.append(_sample_arc(cx, cy, radius, start, end))

    elif kind == 'LWPOLYLINE':
        points = _lwpolyline_points(pairs)
        if len(points) >= 2:
            flags = int(_first_value(pairs, 70, 0) or 0)
            if flags & 1 and points[0] != points[-1]:
                points.append(points[0])
            paths.append(points)

    elif kind == 'ELLIPSE':
        points = _sample_ellipse(pairs)
        if len(points) >= 2:
            paths.append(points)

    elif kind == 'SPLINE':
        xs = _values(pairs, 10)
        ys = _values(pairs, 20)
        points = list(zip(xs, ys))
        # Control polygon is a conservative fallback; exact spline data remains in DXF.
        if len(points) >= 2:
            paths.append(points)

    elif kind == 'POINT':
        x, y = _first_value(pairs, 10), _first_value(pairs, 20)
        if None not in (x, y):
            paths.append([(x - 0.1, y), (x + 0.1, y)])
            paths.append([(x, y - 0.1), (x, y + 0.1)])

    return paths


def _extract_dxf_paths(path):
    pairs = _read_dxf_pairs(path)
    records = _dxf_entity_records(pairs)
    paths = []
    i = 0
    while i < len(records):
        record = records[i]
        kind = record['type'].upper()
        if kind == 'POLYLINE':
            # Classic POLYLINE is followed by VERTEX records and SEQEND.
            points = []
            flags = int(_first_value(record['pairs'], 70, 0) or 0)
            j = i + 1
            while j < len(records) and records[j]['type'].upper() == 'VERTEX':
                vp = records[j]['pairs']
                x = _first_value(vp, 10)
                y = _first_value(vp, 20)
                if x is not None and y is not None:
                    points.append((x, y))
                j += 1
            if len(points) >= 2:
                if flags & 1 and points[0] != points[-1]:
                    points.append(points[0])
                paths.append(points)
            i = j
            if i < len(records) and records[i]['type'].upper() == 'SEQEND':
                i += 1
            continue
        if kind not in ('VERTEX', 'SEQEND'):
            paths.extend(_record_to_paths(record))
        i += 1
    return [path_points for path_points in paths if len(path_points) >= 2]


def _pdf_escape(text):
    return str(text).replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')


def _write_minimal_pdf(pdf_path, paths, paper='A4'):
    if not paths:
        raise RuntimeError('В DXF не найдена геометрия для PDF.')

    all_points = [point for path_points in paths for point in path_points]
    xs = [p[0] for p in all_points]
    ys = [p[1] for p in all_points]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(max_x - min_x, 1e-6)
    span_y = max(max_y - min_y, 1e-6)

    page_map = {
        'A4': (595.276, 841.890),
        'A3': (841.890, 1190.551),
        'Letter': (612.0, 792.0),
    }
    page_w, page_h = page_map.get(paper, page_map['A4'])
    margin = 36.0
    usable_w = page_w - 2.0 * margin
    usable_h = page_h - 2.0 * margin
    scale = min(usable_w / span_x, usable_h / span_y)
    draw_w = span_x * scale
    draw_h = span_y * scale
    offset_x = (page_w - draw_w) / 2.0
    offset_y = (page_h - draw_h) / 2.0

    commands = ['q', '0.55 w', '0 G']
    for path_points in paths:
        if len(path_points) < 2:
            continue
        first = path_points[0]
        x = offset_x + (first[0] - min_x) * scale
        y = offset_y + (first[1] - min_y) * scale
        commands.append('{:.3f} {:.3f} m'.format(x, y))
        for point in path_points[1:]:
            x = offset_x + (point[0] - min_x) * scale
            y = offset_y + (point[1] - min_y) * scale
            commands.append('{:.3f} {:.3f} l'.format(x, y))
        commands.append('S')
    commands.append('Q')
    # Small footer; geometry itself remains vector paths.
    commands.extend([
        'BT', '/F1 8 Tf', '36 18 Td',
        '(' + _pdf_escape('Fusion Local Export - fit to page; no dimensions') + ') Tj',
        'ET'
    ])
    content = ('\n'.join(commands) + '\n').encode('ascii', errors='replace')

    objects = []
    objects.append(b'<< /Type /Catalog /Pages 2 0 R >>')
    objects.append(b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>')
    page_obj = (
        '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {:.3f} {:.3f}] '
        '/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>'
    ).format(page_w, page_h).encode('ascii')
    objects.append(page_obj)
    stream_obj = ('<< /Length {} >>\nstream\n'.format(len(content))).encode('ascii') + content + b'endstream'
    objects.append(stream_obj)
    objects.append(b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>')

    with open(pdf_path, 'wb') as output:
        output.write(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n')
        offsets = [0]
        for number, body in enumerate(objects, 1):
            offsets.append(output.tell())
            output.write('{} 0 obj\n'.format(number).encode('ascii'))
            output.write(body)
            output.write(b'\nendobj\n')
        xref_offset = output.tell()
        output.write('xref\n0 {}\n'.format(len(objects) + 1).encode('ascii'))
        output.write(b'0000000000 65535 f \n')
        for offset in offsets[1:]:
            output.write('{:010d} 00000 n \n'.format(offset).encode('ascii'))
        output.write(
            'trailer\n<< /Size {} /Root 1 0 R >>\nstartxref\n{}\n%%EOF\n'.format(
                len(objects) + 1, xref_offset
            ).encode('ascii')
        )


def _dxf_to_pdf(dxf_path, pdf_path, paper):
    paths = _extract_dxf_paths(dxf_path)
    _write_minimal_pdf(pdf_path, paths, paper)


# -----------------------------------------------------------------------------
# Fusion export operations
# -----------------------------------------------------------------------------

def _run_model_export(export_manager, method_name, filename, geometry=None, geometry_first=False):
    creator = getattr(export_manager, method_name, None)
    if creator is None:
        raise RuntimeError('В установленной версии Fusion отсутствует API-метод ' + method_name)
    if geometry_first:
        options = creator(geometry, filename)
    elif geometry is not None:
        options = creator(filename, geometry)
    else:
        options = creator(filename)
    return _execute_export(export_manager, options, filename)


def _run_mesh_export(export_manager, format_id, geometry, filename):
    if format_id == 'stl':
        options = export_manager.createSTLExportOptions(geometry, filename)
    elif format_id == 'obj':
        options = export_manager.createOBJExportOptions(geometry, filename)
    elif format_id == '3mf':
        options = export_manager.createC3MFExportOptions(geometry, filename)
    else:
        raise RuntimeError('Неизвестный mesh-формат: ' + format_id)
    return _execute_export(export_manager, options, filename)


def _export_dxf_legacy(sketch, filename):
    """Use the still-exposed legacy Sketch.saveAsDXF API; no Preview API used."""
    save_method = getattr(sketch, 'saveAsDXF', None)
    if save_method is None:
        raise RuntimeError(
            'В этой сборке Fusion отсутствует Sketch.saveAsDXF. '
            'Новый ExportManager.createDXFSketchExportOptions пока помечен Autodesk как Preview.'
        )
    result = save_method(filename)
    if result is False or not _is_valid_file(filename):
        raise RuntimeError('Fusion не смог сохранить скетч в DXF: ' + _entity_name(sketch))


def _export_sketches(folder, base_name, sketches, export_dxf, export_pdf, paper, overwrite, report):
    for sketch_index, sketch in enumerate(sketches, 1):
        name = _safe_name(_entity_name(sketch))
        stem = '{}_SKETCH_{:02d}_{}'.format(base_name, sketch_index, name)
        dxf_path = _unique_path(folder, stem, 'dxf', overwrite)
        pdf_path = _unique_path(folder, stem, 'pdf', overwrite) if export_pdf else None
        try:
            _export_dxf_legacy(sketch, dxf_path)
            if export_dxf:
                report['success'].append(os.path.basename(dxf_path))
            if export_pdf and pdf_path:
                _dxf_to_pdf(dxf_path, pdf_path, paper)
                report['success'].append(os.path.basename(pdf_path))
            if not export_dxf:
                try:
                    os.remove(dxf_path)
                except:
                    pass
        except Exception as exc:
            report['errors'].append('Скетч {}: {}'.format(name, str(exc)))
            if os.path.exists(dxf_path) and not export_dxf:
                try:
                    os.remove(dxf_path)
                except:
                    pass


def _export_projection(app, design, folder, base_name, bodies, axis_name,
                       export_dxf, export_pdf, paper, overwrite, report):
    root = design.rootComponent
    plane_map = {
        'Z': root.xYConstructionPlane,
        'Y': root.xZConstructionPlane,
        'X': root.yZConstructionPlane,
    }
    axis = axis_name[0].upper() if axis_name else 'Z'
    plane = plane_map.get(axis, root.xYConstructionPlane)
    temp_sketch = None
    dxf_path = _unique_path(folder, '{}_PROJECTION_{}'.format(base_name, axis), 'dxf', overwrite)
    pdf_path = _unique_path(folder, '{}_PROJECTION_{}'.format(base_name, axis), 'pdf', overwrite) if export_pdf else None

    try:
        temp_sketch = root.sketches.add(plane)
        temp_sketch.name = '_FLE_TEMP_PROJECTION_{}'.format(int(time.time()))
        projected = temp_sketch.project2(bodies, False)
        if not projected or len(projected) == 0:
            raise RuntimeError('Проекция не создала кривых. Проверьте тела и выбранную ось.')
        _export_dxf_legacy(temp_sketch, dxf_path)
        if export_dxf:
            report['success'].append(os.path.basename(dxf_path))
        if export_pdf and pdf_path:
            _dxf_to_pdf(dxf_path, pdf_path, paper)
            report['success'].append(os.path.basename(pdf_path))
        if not export_dxf:
            try:
                os.remove(dxf_path)
            except:
                pass
    except Exception as exc:
        report['errors'].append('Проекция {}: {}'.format(axis, str(exc)))
        if os.path.exists(dxf_path) and not export_dxf:
            try:
                os.remove(dxf_path)
            except:
                pass
    finally:
        if temp_sketch:
            try:
                temp_sketch.deleteMe()
            except:
                report['errors'].append('Не удалось удалить временный эскиз проекции из модели.')


def _format_stem(base_name, geometry, multiple, index=None):
    if not multiple:
        return base_name
    suffix = _safe_name(_entity_name(geometry))
    if index is not None:
        return '{}_{:02d}_{}'.format(base_name, index, suffix)
    return '{}_{}'.format(base_name, suffix)


def _perform_exports(inputs, app, ui):
    design = adsk.fusion.Design.cast(app.activeProduct)
    if not design:
        raise RuntimeError('Откройте документ в рабочем пространстве Design.')

    root = design.rootComponent
    export_manager = design.exportManager
    document = app.activeDocument
    doc_name = 'FusionDesign'
    try:
        doc_name = os.path.splitext(document.name)[0]
    except:
        pass

    base_name = _safe_name(_input_value(inputs, 'baseName', doc_name)) or _safe_name(doc_name)
    folder = str(_input_value(inputs, 'folder', '') or '').strip()
    if not folder:
        raise RuntimeError('Не указана папка экспорта.')
    if not os.path.isdir(folder):
        os.makedirs(folder)

    overwrite = bool(_input_value(inputs, 'overwrite', False))
    only_selected = bool(_input_value(inputs, 'onlySelected', False))
    selected_cad = _selection_entities(_get_input(inputs, 'cadSelection')) if only_selected else []
    selected_bodies = _selection_entities(_get_input(inputs, 'bodySelection')) if only_selected else []
    selected_sketches = _selection_entities(_get_input(inputs, 'sketchSelection')) if only_selected else []
    selected_cad = [obj for obj in selected_cad if _is_occurrence(obj) or _is_component(obj)]
    selected_bodies = [obj for obj in selected_bodies if _is_body(obj)]
    selected_sketches = [obj for obj in selected_sketches if _is_sketch(obj)]

    report = {'success': [], 'errors': [], 'notes': []}

    cad_formats = {
        'step': ('exportSTEP', 'createSTEPExportOptions', 'step'),
        'iges': ('exportIGES', 'createIGESExportOptions', 'igs'),
        'sat': ('exportSAT', 'createSATExportOptions', 'sat'),
        'smt': ('exportSMT', 'createSMTExportOptions', 'smt'),
    }
    cad_targets = selected_cad if only_selected else [root]
    if only_selected and not selected_cad and any(
            _input_value(inputs, key, False) for key in ('fmtSTEP', 'fmtIGES', 'fmtSAT', 'fmtSMT')):
        report['errors'].append('Для CAD-экспорта включён режим выбора, но не выбраны компоненты/вхождения.')

    step_extension = 'step'
    try:
        step_extension = _get_input(inputs, 'stepExtension').selectedItem.name.lstrip('.').lower()
    except:
        pass

    for input_key, method_name, extension in [
        ('fmtSTEP', 'createSTEPExportOptions', step_extension),
        ('fmtIGES', 'createIGESExportOptions', 'igs'),
        ('fmtSAT', 'createSATExportOptions', 'sat'),
        ('fmtSMT', 'createSMTExportOptions', 'smt'),
    ]:
        if not _input_value(inputs, input_key, False):
            continue
        if not cad_targets:
            continue
        multiple = only_selected and len(cad_targets) > 1
        for geometry_index, geometry in enumerate(cad_targets, 1):
            stem = _format_stem(base_name, geometry, multiple, geometry_index if multiple else None)
            path = _unique_path(folder, stem, extension, overwrite)
            try:
                export_geometry = geometry.component if _is_occurrence(geometry) else geometry
                actual_path = _run_model_export(export_manager, method_name, path, export_geometry)
                report['success'].append(os.path.basename(actual_path))
            except Exception as exc:
                report['errors'].append('{}.{}: {}'.format(_entity_name(geometry), extension, str(exc)))

    if _input_value(inputs, 'fmtF3D', False):
        path = _unique_path(folder, base_name, 'f3d', overwrite)
        try:
            actual_path = _run_model_export(export_manager, 'createFusionArchiveExportOptions', path)
            report['success'].append(os.path.basename(actual_path))
            if only_selected:
                report['notes'].append('F3D/F3Z всегда сохраняет весь активный документ, выбор объектов на него не влияет.')
        except Exception as exc:
            report['errors'].append('F3D/F3Z: ' + str(exc))

    mesh_targets = []
    one_per_body = bool(_input_value(inputs, 'onePerBody', False))
    if only_selected:
        if selected_bodies:
            mesh_targets = selected_bodies
        elif selected_cad:
            mesh_targets = (_collect_bodies_from_cad_targets(selected_cad) if one_per_body else selected_cad)
        elif any(_input_value(inputs, key, False) for key in ('fmtSTL', 'fmtOBJ', 'fmt3MF')):
            report['errors'].append('Для mesh-экспорта включён режим выбора, но не выбраны тела/компоненты.')
        if one_per_body and selected_cad and not selected_bodies and not mesh_targets:
            report['errors'].append('В выбранных компонентах не найдены B-Rep-тела.')
    else:
        mesh_targets = _collect_all_bodies(root) if one_per_body else [root]
        if one_per_body and not mesh_targets:
            report['errors'].append('В активной модели не найдено B-Rep-тел для mesh-экспорта.')

    for input_key, format_id, extension in [
        ('fmtSTL', 'stl', 'stl'),
        ('fmtOBJ', 'obj', 'obj'),
        ('fmt3MF', '3mf', '3mf'),
    ]:
        if not _input_value(inputs, input_key, False):
            continue
        multiple = len(mesh_targets) > 1 or (one_per_body and not only_selected)
        for geometry_index, geometry in enumerate(mesh_targets, 1):
            stem = _format_stem(base_name, geometry, multiple, geometry_index if multiple else None)
            path = _unique_path(folder, stem, extension, overwrite)
            try:
                actual_path = _run_mesh_export(export_manager, format_id, geometry, path)
                report['success'].append(os.path.basename(actual_path))
            except Exception as exc:
                report['errors'].append('{}.{}: {}'.format(_entity_name(geometry), extension, str(exc)))

    if _input_value(inputs, 'fmtUSD', False):
        usd_targets = selected_cad if only_selected and selected_cad else [root]
        multiple = len(usd_targets) > 1
        for geometry_index, geometry in enumerate(usd_targets, 1):
            # The USD exporter documents Component geometry. For an occurrence,
            # export its referenced component; other formats can retain occurrence context.
            if _is_occurrence(geometry):
                geometry = geometry.component
            stem = _format_stem(base_name, geometry, multiple or only_selected,
                                geometry_index if (multiple or only_selected) else None)
            path = _unique_path(folder, stem, 'usdz', overwrite)
            try:
                actual_path = _run_model_export(export_manager, 'createUSDExportOptions', path, geometry)
                report['success'].append(os.path.basename(actual_path))
            except Exception as exc:
                report['errors'].append('USD/USdz: ' + str(exc))

    # 2D: body silhouette projections.
    if _input_value(inputs, 'doProjection', False):
        projection_bodies = selected_bodies if only_selected else _collect_all_bodies(root)
        if only_selected and not selected_bodies:
            report['errors'].append('Для 2D-проекции включён режим выбора, но тела не выбраны.')
        elif not projection_bodies:
            report['errors'].append('Не найдено видимых B-Rep-тел для проекции.')
        else:
            axis_dropdown = _get_input(inputs, 'projectionAxis')
            axis_label = 'Z'
            try:
                axis_label = axis_dropdown.selectedItem.name[0].upper()
            except:
                pass
            projection_dxf = bool(_input_value(inputs, 'projectionDXF', True))
            projection_pdf = bool(_input_value(inputs, 'projectionPDF', False))
            paper = 'A4'
            try:
                paper = _get_input(inputs, 'paperSize').selectedItem.name
            except:
                pass
            _export_projection(app, design, folder, base_name, projection_bodies,
                               axis_label, projection_dxf, projection_pdf,
                               paper, overwrite, report)

    # 2D: existing sketches.
    if _input_value(inputs, 'exportSketches', False):
        sketches = selected_sketches if only_selected else _collect_all_sketches(root)
        if only_selected and not selected_sketches:
            report['errors'].append('Для экспорта скетчей включён режим выбора, но скетчи не выбраны.')
        elif not sketches:
            report['errors'].append('В документе не найдено скетчей.')
        else:
            sketch_dxf = bool(_input_value(inputs, 'sketchDXF', True))
            sketch_pdf = bool(_input_value(inputs, 'sketchPDF', False))
            paper = 'A4'
            try:
                paper = _get_input(inputs, 'paperSize').selectedItem.name
            except:
                pass
            _export_sketches(folder, base_name, sketches, sketch_dxf,
                             sketch_pdf, paper, overwrite, report)

    # Write a local report file to make batch results auditable.
    try:
        report_path = _unique_path(folder, base_name + '_export_report', 'txt', overwrite)
        with open(report_path, 'w', encoding='utf-8') as stream:
            stream.write('Fusion Local Export\n')
            stream.write('Дата: {}\n'.format(datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
            stream.write('Документ: {}\n\n'.format(doc_name))
            stream.write('Успешно создано:\n')
            for name in report['success']:
                stream.write('  + {}\n'.format(name))
            stream.write('\nОшибки:\n')
            for error in report['errors']:
                stream.write('  - {}\n'.format(error))
            stream.write('\nПримечания:\n')
            for note in report['notes']:
                stream.write('  * {}\n'.format(note))
        report['success'].append(os.path.basename(report_path))
    except Exception as exc:
        report['errors'].append('Не удалось записать отчёт: ' + str(exc))

    return report


# -----------------------------------------------------------------------------
# UI event handlers
# -----------------------------------------------------------------------------

class CommandCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            command = args.command
            inputs = command.commandInputs

            # Attach handlers before building the form. This prevents a problem
            # in an individual input from leaving a visible but inert dialog.
            on_input = CommandInputChangedHandler()
            command.inputChanged.add(on_input)
            _handlers.append(on_input)

            on_validate = CommandValidateInputsHandler()
            command.validateInputs.add(on_validate)
            _handlers.append(on_validate)

            on_execute = CommandExecuteHandler()
            command.execute.add(on_execute)
            _handlers.append(on_execute)

            # Output
            default_folder = os.path.join(os.path.expanduser('~'), 'Documents', 'FusionLocalExport')
            if not os.path.isdir(default_folder):
                try:
                    os.makedirs(default_folder)
                except:
                    default_folder = os.path.expanduser('~')

            default_name = 'FusionDesign'
            try:
                default_name = os.path.splitext(_app.activeDocument.name)[0]
            except:
                pass

            inputs.addStringValueInput('folder', 'Локальная папка', default_folder)
            inputs.addBoolValueInput('browseFolder', 'Выбрать папку…', False, '', False)
            inputs.addStringValueInput('baseName', 'Имя файлов', _safe_name(default_name))
            inputs.addBoolValueInput('overwrite', 'Перезаписывать существующие файлы', True, '', False)

            # Scope
            scope_group = inputs.addGroupCommandInput('scopeGroup', 'Область экспорта')
            scope_group.isExpanded = True
            scope_group.children.addBoolValueInput(
                'onlySelected', 'Экспортировать только выбранные объекты', True, '', False
            )
            cad_sel = scope_group.children.addSelectionInput(
                'cadSelection', 'CAD-компоненты / вхождения',
                'Выберите компоненты или вхождения для STEP / IGES / SAT / SMT.'
            )
            # Fusion API selection filters do not include "Components".
            # Assemblies are selected as Occurrences; the root component uses
            # the valid RootComponents filter.
            cad_sel.addSelectionFilter('Occurrences')
            cad_sel.addSelectionFilter('RootComponents')
            cad_sel.setSelectionLimits(0, 0)

            body_sel = scope_group.children.addSelectionInput(
                'bodySelection', 'B-Rep-тела',
                'Выберите тела для STL / OBJ / 3MF и 2D-проекции.'
            )
            body_sel.addSelectionFilter('Bodies')
            body_sel.setSelectionLimits(0, 0)

            sketch_sel = scope_group.children.addSelectionInput(
                'sketchSelection', 'Скетчи',
                'Выберите скетчи для 2D-экспорта. Пустой выбор при отключённом режиме выбора означает все скетчи.'
            )
            sketch_sel.addSelectionFilter('Sketches')
            sketch_sel.setSelectionLimits(0, 0)

            # CAD group
            cad_group = inputs.addGroupCommandInput('cadGroup', 'CAD / точная геометрия')
            cad_group.isExpanded = True
            cad_group.children.addBoolValueInput('fmtSTEP', 'STEP', True, '', True)
            step_ext = cad_group.children.addDropDownCommandInput(
                'stepExtension', 'Расширение STEP', adsk.core.DropDownStyles.TextListDropDownStyle
            )
            step_ext.listItems.add('.step', True, '')
            step_ext.listItems.add('.stp', False, '')
            cad_group.children.addBoolValueInput('fmtIGES', 'IGES (.igs)', True, '', False)
            cad_group.children.addBoolValueInput('fmtSAT', 'ACIS SAT (.sat)', True, '', False)
            cad_group.children.addBoolValueInput('fmtSMT', 'Autodesk Shape Manager (.smt)', True, '', False)
            cad_group.children.addBoolValueInput('fmtF3D', 'Fusion Archive (.f3d / .f3z)', True, '', False)

            # Mesh group
            mesh_group = inputs.addGroupCommandInput('meshGroup', 'Полигональные форматы / 3D-печать')
            mesh_group.isExpanded = True
            mesh_group.children.addBoolValueInput('fmtSTL', 'STL (.stl)', True, '', True)
            mesh_group.children.addBoolValueInput('fmtOBJ', 'Wavefront OBJ (.obj)', True, '', False)
            mesh_group.children.addBoolValueInput('fmt3MF', '3D Manufacturing Format (.3mf)', True, '', False)
            mesh_group.children.addBoolValueInput('fmtUSD', 'Universal Scene Description (.usdz)', True, '', False)
            mesh_group.children.addBoolValueInput(
                'onePerBody', 'Отдельный файл для каждого тела (STL / OBJ / 3MF)', True, '', False
            )

            # 2D group
            two_d_group = inputs.addGroupCommandInput('twoDGroup', '2D / проекции и скетчи')
            two_d_group.isExpanded = True
            two_d_group.children.addBoolValueInput('doProjection', 'Создать ортогональную проекцию тел', True, '', False)
            axis = two_d_group.children.addDropDownCommandInput(
                'projectionAxis', 'Ось просмотра', adsk.core.DropDownStyles.TextListDropDownStyle
            )
            axis.listItems.add('Z — плоскость XY (вид сверху)', True, '')
            axis.listItems.add('Y — плоскость XZ (вид спереди)', False, '')
            axis.listItems.add('X — плоскость YZ (вид справа)', False, '')
            two_d_group.children.addBoolValueInput('projectionDXF', 'Проекция: DXF', True, '', True)
            two_d_group.children.addBoolValueInput('projectionPDF', 'Проекция: PDF (векторный, fit-to-page)', True, '', False)
            two_d_group.children.addBoolValueInput('exportSketches', 'Экспортировать существующие скетчи', True, '', False)
            two_d_group.children.addBoolValueInput('sketchDXF', 'Скетчи: DXF', True, '', True)
            two_d_group.children.addBoolValueInput('sketchPDF', 'Скетчи: PDF (векторный, fit-to-page)', True, '', False)
            paper = two_d_group.children.addDropDownCommandInput(
                'paperSize', 'Лист для PDF', adsk.core.DropDownStyles.TextListDropDownStyle
            )
            paper.listItems.add('A4', True, '')
            paper.listItems.add('A3', False, '')
            paper.listItems.add('Letter', False, '')

            note = inputs.addTextBoxCommandInput(
                'formatNote', 'Ограничения API',
                'DWG и FBX не включены: для общей геометрии Fusion не предоставляет стабильный публичный API-экспорт. '
                'PDF создаётся локально из DXF и вписывается в лист; размеры и основная надпись не добавляются.',
                3, True
            )

            # Existing selections are routed by Fusion to matching selection
            # inputs. Do not call SelectionCommandInput.addSelection() here:
            # Autodesk documents it as invalid during commandCreated.

        except:
            _log_exception('Не удалось создать окно Local Export.')


class CommandInputChangedHandler(adsk.core.InputChangedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            changed = args.input
            if changed.id == 'browseFolder':
                dialog = _ui.createFolderDialog()
                dialog.title = 'Выберите локальную папку экспорта'

                folder_input = _get_input(args.inputs, 'folder')
                current_folder = str(folder_input.value or '').strip() if folder_input else ''
                start_folder = current_folder if current_folder and os.path.isdir(current_folder) else os.path.expanduser('~')
                try:
                    dialog.initialDirectory = start_folder
                except:
                    pass

                result = dialog.showDialog()
                if result == adsk.core.DialogResults.DialogOK and dialog.folder:
                    if folder_input:
                        folder_input.value = os.path.normpath(dialog.folder)
                # BoolValue input is configured as a push button, not a checkbox.
                changed.value = False
        except:
            _log_exception('Ошибка выбора папки.')


class CommandValidateInputsHandler(adsk.core.ValidateInputsEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            inputs = args.inputs
            folder = str(_input_value(inputs, 'folder', '') or '').strip()
            if not folder:
                args.areInputsValid = False
                args.validationMessage = 'Укажите папку экспорта.'
                return

            any_output = any([
                _input_value(inputs, 'fmtSTEP', False),
                _input_value(inputs, 'fmtIGES', False),
                _input_value(inputs, 'fmtSAT', False),
                _input_value(inputs, 'fmtSMT', False),
                _input_value(inputs, 'fmtF3D', False),
                _input_value(inputs, 'fmtSTL', False),
                _input_value(inputs, 'fmtOBJ', False),
                _input_value(inputs, 'fmt3MF', False),
                _input_value(inputs, 'fmtUSD', False),
                _input_value(inputs, 'doProjection', False),
                _input_value(inputs, 'exportSketches', False),
            ])
            if not any_output:
                args.areInputsValid = False
                args.validationMessage = 'Выберите хотя бы один формат экспорта.'
                return

            if _input_value(inputs, 'exportSketches', False):
                if not _input_value(inputs, 'sketchDXF', False) and not _input_value(inputs, 'sketchPDF', False):
                    args.areInputsValid = False
                    args.validationMessage = 'Для экспорта скетчей включите DXF и/или PDF.'
                    return

            if _input_value(inputs, 'doProjection', False):
                if not _input_value(inputs, 'projectionDXF', False) and not _input_value(inputs, 'projectionPDF', False):
                    args.areInputsValid = False
                    args.validationMessage = 'Для проекции включите DXF и/или PDF.'
                    return

            args.areInputsValid = True
        except:
            args.areInputsValid = True


class CommandExecuteHandler(adsk.core.CommandEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            report = _perform_exports(args.command.commandInputs, _app, _ui)
            lines = []
            lines.append('Готово. Успешно создано файлов: {}'.format(len(report['success'])))
            if report['success']:
                lines.append('')
                lines.append('Создано:')
                for name in report['success'][:25]:
                    lines.append('  • ' + name)
                if len(report['success']) > 25:
                    lines.append('  … и ещё {}'.format(len(report['success']) - 25))
            if report['errors']:
                lines.append('')
                lines.append('Ошибки:')
                for error in report['errors'][:12]:
                    lines.append('  • ' + error)
                if len(report['errors']) > 12:
                    lines.append('  … и ещё {}'.format(len(report['errors']) - 12))
            if report['notes']:
                lines.append('')
                lines.append('Примечания:')
                for note in report['notes']:
                    lines.append('  • ' + note)
            _ui.messageBox('\n'.join(lines), 'Fusion Local Export')
        except:
            _log_exception('Ошибка во время экспорта.')


# -----------------------------------------------------------------------------
# Add-in lifecycle
# -----------------------------------------------------------------------------

def run(context):
    global _app, _ui
    try:
        _app = adsk.core.Application.get()
        _ui = _app.userInterface

        command_definitions = _ui.commandDefinitions
        command_definition = command_definitions.itemById(CMD_ID)
        if not command_definition:
            icon_folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'icons')
            command_definition = command_definitions.addButtonDefinition(
                CMD_ID, CMD_NAME, CMD_DESC, icon_folder
            )

        on_created = CommandCreatedHandler()
        command_definition.commandCreated.add(on_created)
        _handlers.append(on_created)

        workspace = _ui.workspaces.itemById(WORKSPACE_ID)
        if not workspace:
            raise RuntimeError('Не найдено рабочее пространство Fusion Design.')
        panel = workspace.toolbarPanels.itemById(PANEL_ID)
        if not panel:
            raise RuntimeError('Не найдена панель Scripts and Add-Ins.')

        control = panel.controls.itemById(CMD_ID)
        if not control:
            control = panel.controls.addCommand(command_definition)
        control.isPromoted = True

    except:
        _log_exception('Fusion Local Export не удалось запустить.')


def stop(context):
    global _app, _ui
    try:
        if _ui:
            workspace = _ui.workspaces.itemById(WORKSPACE_ID)
            if workspace:
                panel = workspace.toolbarPanels.itemById(PANEL_ID)
                if panel:
                    control = panel.controls.itemById(CMD_ID)
                    if control:
                        control.deleteMe()
            command_definition = _ui.commandDefinitions.itemById(CMD_ID)
            if command_definition:
                command_definition.deleteMe()
        _handlers.clear()
    except:
        _log_exception('Ошибка при остановке Fusion Local Export.')
