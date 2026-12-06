#!/usr/bin/env python3
"""MOS-NDAP desktop and isolated schematic checker. Start with root GUI.py."""
import io
import sys
from contextlib import redirect_stdout, redirect_stderr
from GUI.runtime.paths import APP_ROOT, ROOT, RUNTIME, GUI_LOG_DIR, bootstrap, worker_arguments
from GUI.runtime.settings import picker_directory

_CHECKER_MODE = __name__ == '__main__' and len(sys.argv) > 1 and sys.argv[1] == '--check-circuit'
_checker_boot_log = io.StringIO() if _CHECKER_MODE else None
# Keep startup diagnostics inside the worker's JSON log, not on its stdout.
if _CHECKER_MODE:
    with redirect_stdout(_checker_boot_log), redirect_stderr(_checker_boot_log):
        bootstrap()
else:
    bootstrap()

import hashlib
from pathlib import Path
import sys
import tempfile

from PySide6.QtCore import QFileSystemWatcher, QObject, QProcess, QProcessEnvironment, QTemporaryDir, QTimer, Signal


def schematic_token(path):
    if not path:
        return None
    path = Path(path).resolve()
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        digest = None
    return str(path), digest


def create_schematic(path):
    from SLiCAP.schematic.schematic_data import DocumentProperties, SchematicData
    document = SchematicData()
    document.properties = DocumentProperties.new()
    document.properties.title = Path(path).stem
    document.save(Path(path))


class SchematicPreview(QObject):
    ready = Signal(str, str)
    failed = Signal(str, str)
    changed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.source = ''
        self._token = None
        self._generation = 0
        self._job = None
        self._pending = False
        self._closed = False
        self._cache = QTemporaryDir(str(RUNTIME/'cache'/'mos-schematic-XXXXXX'))
        self._watcher = QFileSystemWatcher(self)
        self._watcher.fileChanged.connect(self._schedule)
        self._watcher.directoryChanged.connect(self._schedule)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(250)
        self._debounce.timeout.connect(self._refresh)
        self._process = QProcess(self)
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert('QT_QPA_PLATFORM', 'offscreen')
        self._process.setProcessEnvironment(environment)
        self._process.finished.connect(self._finished)
        self._process.errorOccurred.connect(self._process_error)
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.setInterval(60000)
        self._timeout.timeout.connect(self._timed_out)

    def set_source(self, path):
        source = str(Path(path).resolve()) if path else ''
        if source == self.source:
            return
        self._generation += 1
        self.source = source
        self._token = schematic_token(source)
        self._watch()
        self._schedule()

    def _watch(self):
        paths = self._watcher.files()+self._watcher.directories()
        if paths:
            self._watcher.removePaths(paths)
        if not self.source:
            return
        source = Path(self.source)
        paths = [source, source.parent, Path(self.source+'.ini'), Path(self.source+'.symbols')]
        symbols = Path(self.source+'.symbols')
        if symbols.is_dir():
            paths.extend(symbols.glob('*'))
        self._watcher.addPaths([str(path) for path in paths if path.exists()])

    def _schedule(self, *_):
        if not self._closed:
            self._generation += 1
            self._debounce.start()

    def _refresh(self):
        if self._closed or not self.source:
            return
        token = schematic_token(self.source)
        if token != self._token:
            self._token = token
            self.changed.emit(self.source)
        self._watch()  # Atomic saves replace the file and drop its file watch.
        if token[1] is None:
            self.failed.emit(self.source, 'Schematic file is unavailable.')
            return
        if self._process.state() != QProcess.NotRunning:
            self._pending = True
            return
        output = str(Path(self._cache.path())/f'preview-{self._generation}.svg')
        self._job = self._generation, self.source, output, token
        self._pending = False
        self._process.setWorkingDirectory(str(Path(self.source).parent))
        self._process.start(sys.executable, worker_arguments('SLiCAP.schematic.cli', 'svg', self.source, '-o', output))
        self._timeout.start()

    def _finished(self, exit_code, exit_status):
        self._timeout.stop()
        job, self._job = self._job, None
        stderr = bytes(self._process.readAllStandardError()).decode('utf-8', errors='replace').strip()
        stdout = bytes(self._process.readAllStandardOutput()).decode('utf-8', errors='replace').strip()
        if self._closed or job is None:
            return
        generation, source, output, token = job
        current = (generation == self._generation and source == self.source and
                   token == schematic_token(source))
        if current:
            if exit_code == 0 and exit_status == QProcess.NormalExit and Path(output).is_file():
                self.ready.emit(source, output)
            else:
                self.failed.emit(source, stderr or stdout or 'Schematic rendering failed.')
        if self._pending or not current:
            self._debounce.start()

    def _process_error(self, error):
        if error == QProcess.FailedToStart:
            self._timeout.stop()
            self._job = None
            self.failed.emit(self.source, self._process.errorString())

    def _timed_out(self):
        job, self._job = self._job, None
        self._process.kill()
        if job and job[1] == self.source:
            self.failed.emit(self.source, 'Schematic rendering timed out; save the file and try again.')

    def close(self):
        self._closed = True
        self._debounce.stop()
        self._timeout.stop()
        if self._process.state() != QProcess.NotRunning:
            self._process.kill()
            self._process.waitForFinished(1500)
        self._cache.remove()


from collections import Counter, defaultdict
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import traceback



def issue(code, target, message, action):
    return dict(code=code, target=target, message=message, action=action, severity='Error')


def selected_analysis(data):
    blocks = data.get('analysis_items', [])
    active = [block for block in blocks if block.get('source') or block.get('detector')]
    block = active[0] if active else {}
    return dict(source=block.get('source', []), detector=block.get('detector', []), nullor='')


def candidate_document(data, edits, selection):
    data = deepcopy(data)
    definitions = {}
    for block in data.get('parameters', []):
        for name, value in block.get('params', []):
            definitions[name] = value
    for key, value in (edits or {}).items():
        if key.startswith('param:'):
            name = key[6:]
            if value.strip():
                definitions[name] = value.strip()
            else:
                definitions.pop(name, None)
        elif key.startswith('value:'):
            for component in data.get('components', []):
                if component.get('instance_id') == key[6:]:
                    component.setdefault('params', {})['value'] = value.strip()
        elif key.startswith('noise:'):
            component = next((item for item in data.get('components', [])
                              if item.get('instance_id') == key[6:]), None)
            if component is None:
                raise ValueError('Unknown noise component: '+key[6:])
            params = component.setdefault('params', {})
            kind = key[6:7].upper()
            if kind == 'R':
                if value not in ('Yes', 'No'):
                    raise ValueError('Resistor noise must be Yes or No.')
                temperature = str(params.get('noisetemp') or '').strip()
                params['noisetemp'] = (temperature if resistor_noise_enabled(temperature) else 'T') if value == 'Yes' else '0'
            else:
                raise ValueError('Only resistor noise generation can be edited here.')
    if edits:
        existing = set()
        for block in data.get('parameters', []):
            names = [pair[0] for pair in block.get('params', [])]
            block['params'] = [[name, definitions[name]] for name in names if name in definitions]
            existing.update(names)
        new = [[name, value] for name, value in definitions.items() if name not in existing]
        if new:
            if not data.get('parameters'):
                data['parameters'] = [dict(x=150., y=-60., params=[], preamble_path='',
                    display_width=71, display_height=108, show=True, latex_scale='default')]
            data['parameters'][0]['params'].extend(new)
    if selection is not None:
        blocks = data.setdefault('analysis_items', [])
        if not blocks:
            blocks.append(dict(x=150., y=60., source=[], detector=[], lgref=[], show=True, latex_scale='default'))
        for block in blocks:
            block['source'], block['detector'] = [], []
        blocks[0]['source'] = selection.get('source', [])
        blocks[0]['detector'] = selection.get('detector', [])
    return data


def write_configuration(path, data, expected_token):
    path = Path(path).resolve()
    if list(schematic_token(path)) != list(expected_token):
        raise ValueError('The schematic changed on disk. Reload it before saving panel changes.')
    text = json.dumps(data, ensure_ascii=False, indent=2)+'\n'
    if json.loads(path.read_text(encoding='utf-8-sig')) == data:
        return schematic_token(path)
    backup = path.with_name(path.name+'.mosdesign-backup')
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     prefix=path.name+'.', suffix='.saving', delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        if list(schematic_token(path)) != list(expected_token):
            raise ValueError('The schematic changed while saving. Reload it before saving changes.')
        shutil.copy2(path, backup)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return schematic_token(path)


def _expression(text):
    from SLiCAP.SLiCAPmath import _checkExpression
    text = str(text).strip()
    if text.startswith('{') and text.endswith('}'):
        text = text[1:-1]
    if not text or not re.fullmatch(r'[\w\s.+*/^(),{}\-]+', text):
        raise ValueError('Enter a numeric value or a SLiCAP parameter expression.')
    expression = _checkExpression(text)
    if expression is None:
        raise ValueError('Invalid SLiCAP expression.')
    return expression


def numeric_value(text, unit=''):
    """Read a case-sensitive SLiCAP literal; display units never enter netlists."""
    from SLiCAP.SLiCAPlex import _scale_float
    text = str(text).strip()
    if unit and text.endswith(unit):
        text = text[:-len(unit)].strip()
    number = _scale_float(text)
    if not math.isfinite(number):
        raise ValueError('Enter a finite numeric value, e.g. 1p, 1m, 1u, 1k or 1M.')
    return text


def resolved_value(text, definitions):
    """Resolve definitions without changing symbolic component bindings."""
    expr = _expression(text)
    seen = set()
    for _ in range(len(definitions)+1):
        signature = str(expr)
        if signature in seen:
            break
        seen.add(signature)
        replacement = {symbol: _expression(definitions[str(symbol)]) for symbol in expr.free_symbols
                       if str(symbol) in definitions and str(definitions[str(symbol)]).strip()}
        if not replacement:
            break
        expr = expr.subs(replacement, simultaneous=True)
    if expr.free_symbols:
        raise ValueError('Unresolved parameters: '+', '.join(sorted(map(str, expr.free_symbols))))
    return numeric_value(str(float(expr)))


def resistor_noise_enabled(temperature):
    temperature = str(temperature or '').strip()
    return bool(temperature) and _expression(temperature).is_zero is not True


def component_rows(data, definitions):
    rows = []
    for component in data.get('components', []):
        ref = component.get('instance_id', '')
        kind = ref[:1].upper()
        params = component.get('params', {})
        if component.get('symbol_name') in ('0', 'port') or ('value' not in params and kind not in ('R', 'C', 'L', 'V', 'I')):
            continue
        raw = str(params.get('value', '')).strip().strip('{}')
        unit = {'R': 'Ohm', 'C': 'F', 'L': 'H', 'V': 'V', 'I': 'A', 'G': 'S', 'H': 'Ohm'}.get(kind, '')
        expression, value, state, key = '', '', 'Valid', 'value:'+ref
        try:
            if not raw and kind in ('V', 'I'):
                value, state = '0', 'Default 0'
            elif not raw:
                state = 'Missing'
            else:
                parsed = _expression(raw)
                if parsed.free_symbols:
                    expression = raw
                    key = 'param:'+raw if re.fullmatch(r'[A-Za-z_]\w*', raw) else ''
                value = resolved_value(raw, definitions)
        except Exception as exc:
            state = 'Missing' if not raw or 'Unresolved parameters:' in str(exc) else 'Error'
        noise_kind = 'resistor' if kind == 'R' else 'none'
        noise_params = {name: str(params.get(name) or '') for name in ('noisetemp', 'noiseflow', 'noise')}
        try:
            noise = ('Yes' if resistor_noise_enabled(noise_params['noisetemp']) else 'No') if kind == 'R' else '/'
        except ValueError:
            noise, state = 'Yes', 'Error'
        rows.append(dict(ref=ref, expression=expression, value=value, unit=unit, key=key, state=state,
                         noise_kind=noise_kind, noise=noise, noise_parameters=noise_params))
    order = {'R': 0, 'C': 1, 'L': 2, 'V': 3, 'I': 4}
    return sorted(rows, key=lambda row: (order.get(row['ref'][:1].upper(), 5), row['ref']))


def compiler_errors(output):
    lines = [line.strip() for line in output.splitlines()
             if re.search(r'(?i)error|unknown|undefined|missing|could not|invalid|syntax', line)
             and not line.lstrip().lower().startswith('warning:')]
    return '\n'.join(dict.fromkeys(lines))


def check_analysis(compiled, sources, detectors, issues):
    from SLiCAP.SLiCAPinstruction import instruction
    check = instruction()
    check.circuit = compiled
    for field, values in (('Source', sources), ('Detector', detectors)):
        before = check.errors
        output = io.StringIO()
        try:
            with redirect_stdout(output), redirect_stderr(output):
                if field == 'Source':
                    check.setSource(values[0] if len(values) == 1 else values)
                else:
                    native = [None if kind == 'V' and ref == '0' else kind+'_'+ref for kind, ref in values]
                    check.setDetector(native[0] if len(native) == 1 else native)
        except Exception as exc:
            check.errors += 1
            output.write(str(exc))
        if check.errors > before:
            issues.append(issue('NATIVE_ANALYSIS', field, compiler_errors(output.getvalue()) or
                f'SLiCAP rejected the {field.lower()} configuration.', 'Select a valid native analysis configuration.'))
            # Validate both choices independently rather than skipping the second after an error.
            check.errors = 0


def _check_parameters(data, builtins, issues):
    definitions, uses, expressions = {}, defaultdict(set), []
    for block in data.get('parameters', []):
        for name, value in block.get('params', []):
            if name in definitions:
                issues.append(issue('DUPLICATE_PARAMETER', name, 'Parameter is defined more than once.', 'Keep one definition.'))
            definitions[name] = str(value)
    for component in data.get('components', []):
        ref, params = component.get('instance_id', ''), component.get('params', {})
        if component.get('symbol_name') in ('0', 'port'):
            continue
        if 'value' in params or ref[:1].upper() in ('R', 'C', 'L', 'V', 'I'):
            value = str(params.get('value', ''))
            source = ref[:1].upper() in ('V', 'I')
            if not value.strip() and not source:
                issues.append(issue('MISSING_VALUE', ref+'.value', 'Component value is empty.', 'Enter a value or parameter reference.'))
        for field, value in params.items():
            if str(value).strip() and not field.startswith('_'):
                expressions.append((ref+'.'+field, str(value)))
    expressions.extend((name, value) for name, value in definitions.items())
    dependencies = {}
    for target, value in expressions:
        try:
            expr = _expression(value)
            symbols = {str(symbol) for symbol in expr.free_symbols}
            if target in definitions:
                dependencies[target] = symbols & definitions.keys()
            for name in symbols-builtins:
                uses[name].add(target)
            if not symbols:
                number = complex(expr.evalf())
                if not (math.isfinite(number.real) and math.isfinite(number.imag)):
                    raise ValueError('Value is not finite.')
        except Exception as exc:
            issues.append(issue('INVALID_EXPRESSION', target, str(exc), 'Correct the expression.'))
    visiting, visited = set(), set()

    def visit(name):
        if name in visiting:
            issues.append(issue('CYCLIC_PARAMETER', name, 'Parameter definitions form a cycle.', 'Remove the circular reference.'))
            return
        if name in visited:
            return
        visiting.add(name)
        for child in dependencies.get(name, []):
            visit(child)
        visiting.remove(name)
        visited.add(name)
    for name in definitions:
        visit(name)
    for name in sorted(definitions.keys() | uses.keys()):
        value = definitions.get(name, '')
        missing = not value.strip() and name not in builtins
        if missing:
            issues.append(issue('UNDEFINED_PARAMETER', name, 'No parameter definition; used by '+', '.join(sorted(uses[name]))+'.', 'Define this parameter.'))


def _inspect_circuit(path, *, edits=None, selection=None, nullor=''):
    import SLiCAP as sl
    from PySide6.QtCore import QPointF
    from SLiCAP.schematic.cli import _qt_app, netlist_for
    from SLiCAP.schematic.schematic_data import SchematicData
    from SLiCAP.schematic.symbol_library import build_library
    from SLiCAP.schematic.canvas import SchematicScene
    from SLiCAP.schematic.component_item import ComponentItem
    from SLiCAP.schematic.wire_item import WireItem
    from SLiCAP.schematic.connectivity import resolve_nets, _rpt, net_name_conflicts
    from SLiCAP.schematic.config import Style
    from SLiCAP.schematic import project
    from SLiCAP.SLiCAPyacc import _checkCircuit
    import SLiCAP.SLiCAPyacc as yacc

    path = Path(path).resolve()
    original_token = schematic_token(path)
    raw = json.loads(path.read_text(encoding='utf-8-sig'))
    active = dict(selected_analysis(raw), nullor=nullor)
    if selection is not None:
        active.update(selection)
    data = candidate_document(raw, edits, selection)
    issues, rows = [], []
    report = dict(path=str(path), token=original_token, ready=False, compiled=False, saved=False,
                  issues=issues, rows=rows, sources=[], nodes=[], currents=[], nullors=[], selection=active,
                  netlist='', terminals={}, source_values={}, definitions={})
    app = _qt_app()
    yacc._initializeParser()
    project.set_current(path)
    document = SchematicData.from_json(json.dumps(data))
    library = build_library(path, sch_type='slicap')
    scene = SchematicScene()
    scene.sch_type = 'slicap'
    scene.style = Style(project.ini_path_for(path))
    scene.cache_dir = project.cache_path_for(path)
    missing = scene.load_file_data(document, library)
    for name in missing:
        issues.append(issue('MISSING_SYMBOL', name, 'Symbol definition is unavailable.', 'Restore the symbol library.'))
    items = scene.items()
    components = [item for item in items if isinstance(item, ComponentItem)]
    wires = [item for item in items if isinstance(item, WireItem)]
    nets = resolve_nets(components, wires)
    pins, external = defaultdict(list), set()
    identifiers = Counter(c.get('instance_id', '').casefold() for c in data.get('components', []))
    for ref, count in identifiers.items():
        if not ref or count > 1:
            issues.append(issue('INVALID_REFDES', ref or '(empty)', 'Missing or duplicate component reference.', 'Assign unique component references.'))
    for component in components:
        connected = [nets.get(_rpt(component.mapToScene(QPointF(x, y)))) for x, y in component.pin_positions()]
        if component.symbol_name in ('0', 'port'):
            external.update(connected)
            continue
        ref = component.instance_id
        report['terminals'][ref] = [dict(pin=index, net=node,
            x=component.mapToScene(QPointF(*component.pin_positions()[index-1])).x(),
            y=component.mapToScene(QPointF(*component.pin_positions()[index-1])).y())
            for index, node in enumerate(connected, 1)]
        for index, node in enumerate(connected, 1):
            pins[node].append((ref, index))
        if ref[:1].upper() in ('R', 'C', 'L') and len(connected) == 2 and connected[0] == connected[1]:
            issues.append(issue('SHORTED_PASSIVE', ref, 'Both terminals connect to net '+str(connected[0])+'.', 'Separate the terminals in the schematic editor.'))
        if ref[:1].upper() in ('V', 'I'):
            report['sources'].append(ref)
        if component.model == 'N' or component.symbol_name in ('N', 'O'):
            report['nullors'].append(ref)
    for node, terminals in pins.items():
        if len(terminals) == 1 and node not in external:
            ref, index = terminals[0]
            issues.append(issue('DANGLING_PIN', f'{ref}.pin{index}', 'Terminal is electrically unconnected (net '+str(node)+').', 'Connect the terminal or declare an external port.'))
    for conflict in net_name_conflicts(components, wires):
        issues.append(issue('NET_NAME_CONFLICT', ', '.join(conflict), 'One net has several names.', 'Resolve the conflicting net labels in the editor.'))
    report['nodes'] = sorted(set(nets.values())-{'0'})
    for key in ('sources', 'nullors'):
        report[key].sort()
    compiled = None
    old_cwd = Path.cwd()
    try:
        text, _, _ = netlist_for(path, scene, document.properties, document.properties.title or path.stem)
        report['netlist'] = text
        # Compile in an isolated project; no images, noise analysis or ngspice.
        with tempfile.TemporaryDirectory(prefix='mos-circuit-check-', dir=RUNTIME/'cache') as folder:
            previous_cir, previous_lib = sl.ini.cir_path, sl.ini.user_lib_path
            try:
                os.chdir(folder)
                sl.ini.cir_path = str(Path(folder)/'cir')+'/'
                sl.initProject('Schematic check', report_dirs=False)
                sl.ini.user_lib_path = str(project.root_for(path)/'lib').replace('\\', '/')+'/'
                Path('cir/check.cir').write_text(text, encoding='utf-8')
                compile_output = io.StringIO()
                with redirect_stdout(compile_output), redirect_stderr(compile_output):
                    compiled = _checkCircuit('check.cir')
                report['compiled'] = compiled.errors == 0 and not missing
                if compiled.errors:
                    issues.append(issue('COMPILE_ERROR', path.name, compiler_errors(compile_output.getvalue()) or
                        f'SLiCAP reported {compiled.errors} compilation errors.', 'Correct the netlist and check again.'))
            finally:
                sl.ini.cir_path, sl.ini.user_lib_path = previous_cir, previous_lib
                os.chdir(old_cwd)
    except Exception as exc:
        details = getattr(exc, 'errors', [str(exc)])
        for detail in details:
            issues.append(issue('NETLIST_ERROR', path.name, str(detail), 'Correct the schematic and check again.'))
    builtins = {'s', 'f'} | set(map(str, getattr(yacc, '_SLiCAPPARAMS', {})))
    if compiled is not None and not compiled.errors:
        report['source_values'] = {ref: str(compiled.elements[ref].params.get('value'))
                                  for ref in report['sources'] if ref in compiled.elements}
        report['currents'] = sorted(str(v)[2:] for v in compiled.depVars() if str(v).startswith('I_'))
        report['nullors'] = sorted(ref for ref, element in compiled.elements.items() if element.model == 'N')
        builtins |= set(map(str, compiled.parDefs))-{
            name for block in data.get('parameters', []) for name, _ in block.get('params', [])}
    _check_parameters(data, builtins, issues)
    definitions = {str(key): str(value) for key, value in getattr(compiled, 'parDefs', {}).items()}
    definitions.update({name: str(value) for block in data.get('parameters', []) for name, value in block.get('params', [])})
    report['definitions'] = definitions
    rows.extend(component_rows(data, definitions))
    for row in rows:
        if row['state'] == 'Error':
            issues.append(issue('VALUE_RESOLUTION', row['ref'], 'Invalid component value or noise parameters.',
                                'Correct the value, noise PSD or parameter definitions.'))
    sources, detectors = active.get('source', []), active.get('detector', [])
    if not sources or len(sources) > 2 or len(sources) != len(set(sources)) or any(ref not in report['sources'] for ref in sources):
        issues.append(issue('SOURCE_SELECTION', 'Source', 'Select one source or a valid differential source pair.', 'Choose existing independent V/I sources.'))
    if not detectors or len(detectors) > 2:
        issues.append(issue('DETECTOR_SELECTION', 'Detector', 'No valid detector is selected.', 'Choose a voltage node or available branch current.'))
    else:
        for kind, ref in detectors:
            if kind not in ('V', 'I') or ref not in (report['nodes']+['0'] if kind == 'V' else report['currents']):
                issues.append(issue('DETECTOR_SELECTION', 'Detector', f'Invalid {kind} detector {ref}.', 'Choose an available node or branch.'))
        if len(detectors) == 2 and (any(kind != 'V' for kind, _ in detectors) or detectors[0] == detectors[1]):
            issues.append(issue('DETECTOR_SELECTION', 'Detector', 'Differential detection requires two different voltage nodes.', 'Use a valid voltage pair or one current detector.'))
    if active.get('nullor') not in report['nullors']:
        issues.append(issue('NULLOR_SELECTION', 'Target nullor', 'Select one existing nullor.', 'Choose the single target to replace with a noisy nullor.'))
    if report['compiled'] and not any(item['code'] in ('SOURCE_SELECTION', 'DETECTOR_SELECTION') for item in issues):
        check_analysis(compiled, sources, detectors, issues)
    if len([b for b in raw.get('analysis_items', []) if b.get('source') or b.get('detector')]) > 1 and selection is None:
        issues.append(issue('MULTIPLE_ANALYSIS', 'Analysis blocks', 'Several active analysis definitions exist.', 'Select one source/detector configuration and save it.'))
    report['ready'] = report['compiled'] and not issues
    return report


def _failed_report(path, code, message):
    return dict(path=str(Path(path).resolve()), token=schematic_token(path), ready=False, compiled=False,
        saved=False, rows=[], sources=[], nodes=[], currents=[], nullors=[], selection={}, definitions={},
        issues=[issue(code, Path(path).name, message, 'Correct the issue and use Save and check again.')])


def inspect_circuit(path, *, save=False, expected_token=None, **kwargs):
    saved_token = None
    try:
        if save:
            try:
                token = expected_token or schematic_token(path)
                original = json.loads(Path(path).read_text(encoding='utf-8-sig'))
                selected = kwargs.get('selection')
                data = candidate_document(original, kwargs.get('edits'), selected)
                saved_token = write_configuration(path, data, token)
                kwargs = dict(nullor=(selected or {}).get('nullor', kwargs.get('nullor', '')))
            except (OSError, ValueError) as exc:
                return _failed_report(path, 'WRITE_FAILED', str(exc))
        try:
            # After a save, inspect the actual file rather than the old candidate.
            report = _inspect_circuit(path, **kwargs)
        except Exception as exc:
            if not save:
                raise
            report = _failed_report(path, 'CHECK_FAILED', f'{type(exc).__name__}: {exc}')
            report['selection']['nullor'] = kwargs.get('nullor', '')
        if saved_token is not None:
            report['saved'] = True
            report['token'] = saved_token
            if schematic_token(path) != saved_token:
                report['ready'] = False
                report['issues'].append(issue('FILE_CHANGED', Path(path).name,
                    'The schematic changed during checking.', 'Reload the latest file before continuing.'))
        return report
    finally:
        from SLiCAP.schematic import logfile
        logfile.set_log_path(None)


def _circuit_check_main():
    request = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))
    buffer = _checker_boot_log or io.StringIO()
    report = None
    try:
        with redirect_stdout(buffer), redirect_stderr(buffer):
            report = inspect_circuit(**request)
    except BaseException as exc:
        report = dict(path=request.get('path', ''), ready=False, compiled=False, saved=False, rows=[],
            sources=[], nodes=[], currents=[], nullors=[], selection={}, token=schematic_token(request.get('path')),
            issues=[issue('CHECK_FAILED', 'Schematic', f'Circuit checking could not complete: {type(exc).__name__}: {exc}',
                          'Correct the schematic or restore its required symbol/model libraries.')])
        buffer.write(traceback.format_exc())
    report['log'] = buffer.getvalue()
    print(json.dumps(report, ensure_ascii=True, default=str))



# Exit before importing desktop/backend modules; SLiCAP parser state stays isolated.
if _CHECKER_MODE:
    if len(sys.argv) != 3:
        raise SystemExit('Usage: python -m GUI.MOSdesign_GUI --check-circuit REQUEST.json')
    _circuit_check_main()
    raise SystemExit(0)

import json
from pathlib import Path
import sys
import tempfile
import textwrap

from PySide6.QtCore import QProcess, QProcessEnvironment, QRect, QSignalBlocker, QTemporaryDir, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (QCheckBox, QComboBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QHeaderView, QMessageBox, QPlainTextEdit, QPushButton, QTabWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget, QStyledItemDelegate, QStyle, QStyleOptionViewItem, QApplication,
    QStyleOptionComboBox, QStylePainter)



def wrapped_tooltip(text):
    return '\n'.join(textwrap.fill(line, width=64) for line in text.splitlines())


class CenteredNoiseComboBox(QComboBox):
    """Center the selected label in the complete cell, including arrow space."""

    def paintEvent(self, event):
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        option.currentText = ''
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.CC_ComboBox, option)
        painter.drawItemText(self.rect(), Qt.AlignCenter, option.palette,
                             self.isEnabled(), self.currentText(), QPalette.ButtonText)


class ValueUnitDelegate(QStyledItemDelegate):
    """Center one numeric/unit block with a common unit anchor across rows."""

    def value_rects(self, option, index):
        model = index.model()
        samples = []
        for row in range(model.rowCount()):
            entry = model.index(row, 0).data(Qt.UserRole) or {}
            text = model.index(row, index.column()).data() or ''
            unit = entry.get('unit', '')
            if unit and text.endswith(' '+unit):
                samples.append((text[:-len(unit)].strip(), unit))
        metrics = option.fontMetrics
        unit_width = max((metrics.horizontalAdvance(unit) for _, unit in samples), default=0)
        number_width = max((metrics.horizontalAdvance(number) for number, _ in samples), default=0)
        gap = 6
        number_width = min(number_width, max(0, option.rect.width()-unit_width-gap-12))
        left = option.rect.x()+(option.rect.width()-number_width-unit_width-gap)//2
        number = QRect(left, option.rect.y(), number_width, option.rect.height())
        unit = QRect(left+number_width+gap, option.rect.y(), unit_width, option.rect.height())
        return number, unit

    def paint(self, painter, option, index):
        entry = index.model().index(index.row(), 0).data(Qt.UserRole) or {}
        unit = entry.get('unit', '')
        text = index.data() or ''
        if not unit or not text.endswith(' '+unit):
            return super().paint(painter, option, index)
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ''
        widget = opt.widget
        (widget.style() if widget else QApplication.style()).drawControl(QStyle.CE_ItemViewItem, opt, painter, widget)
        number_rect, unit_rect = self.value_rects(opt, index)
        painter.save()
        painter.setFont(opt.font)
        painter.setPen(opt.palette.color(QPalette.HighlightedText if opt.state & QStyle.State_Selected else QPalette.Text))
        number = opt.fontMetrics.elidedText(text[:-len(unit)].strip(), Qt.ElideLeft, number_rect.width())
        painter.drawText(number_rect, Qt.AlignRight | Qt.AlignVCenter, number)
        painter.drawText(unit_rect, Qt.AlignLeft | Qt.AlignVCenter, unit)
        painter.restore()


class CircuitPanel(QGroupBox):
    applied = Signal(str, str)
    visibility_changed = Signal(bool)
    detector_units_changed = Signal(str)
    ROOT = ROOT

    def __init__(self, parent=None):
        super().__init__('Schematic configurations', parent)
        self.source, self.report, self._token = '', None, None
        self._dirty, self._conflict = False, False
        self._process, self._callback = None, None
        self._saving = False
        self._editors = {}
        self._draft, self._definitions, self._raw_values, self._input_errors = {}, {}, {}, {}
        self._noise_properties, self._noise_temperatures, self._noise_errors = {}, {}, {}
        self._cache = QTemporaryDir(str(RUNTIME/'cache'/'mos-circuit-panel-XXXXXX'))
        self._request_number = 0
        layout = QVBoxLayout(self)
        status = QHBoxLayout()
        self.status = QLabel('Not checked')
        self.status.setMinimumWidth(140)
        status.addWidget(self.status)
        status.addStretch()
        layout.addLayout(status)
        self.tabs = QTabWidget()
        configuration = QWidget()
        content = QVBoxLayout(configuration)
        self.parameters = QTableWidget(0, 5)
        self.parameters.setHorizontalHeaderLabels(['Ref', 'Expression', 'Value', 'Noise generation', 'State'])
        self.parameters.verticalHeader().hide()
        header = self.parameters.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignCenter)
        header.setMinimumSectionSize(48)
        for column in (0, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.Interactive)
        header.resizeSection(3, 156)
        for column in (1, 2):
            header.setSectionResizeMode(column, QHeaderView.Stretch)
        self.parameters.setItemDelegateForColumn(2, ValueUnitDelegate(self.parameters))
        for column in (1, 2):
            self.parameters.horizontalHeaderItem(column).setToolTip(wrapped_tooltip(
                'Values accept case-sensitive SI prefixes: p, n, u, m, k, M, G.\n'
                'Units are added automatically.\nChanging a shared parameter updates all components that use it.'))
        self.parameters.itemChanged.connect(self._parameter_edited)
        content.addWidget(self.parameters, 1)
        grid = QGridLayout()
        content.addLayout(grid)
        self.source_plus, self.source_minus = QComboBox(), QComboBox()
        self.detector_plus, self.detector_minus = QComboBox(), QComboBox()
        self.nullor = QComboBox()
        self.differential_source = QCheckBox('Enable differential source')
        self.differential_source.setToolTip(wrapped_tooltip(
            'Use two distinct independent sources of the same type for differential excitation.\n'
            'This is independent of the input-stage device count.\n'
            'Disabled: use one signal source and its schematic polarity.\n'
            'Existing connections are not changed.'))
        self.differential_detector = QCheckBox('Enable differential detector')
        self.differential_detector.setToolTip(wrapped_tooltip(
            'Disabled: measure the selected output voltage relative to Ground (0).\n'
            'Enabled: measure V(+) - V(-); select the negative voltage node.\n'
            'Branch-current detection uses the schematic reference direction and does not support this mode.'))
        self.source_plus_label = QLabel('Source')
        self.source_minus_label = QLabel('Source (-)')
        grid.addWidget(self.source_plus_label, 0, 0)
        grid.addWidget(self.source_plus, 0, 1)
        grid.addWidget(self.source_minus_label, 1, 0)
        grid.addWidget(self.source_minus, 1, 1)
        self.detector_plus_label = QLabel('Detector')
        grid.addWidget(self.detector_plus_label, 2, 0)
        grid.addWidget(self.detector_plus, 2, 1)
        self.detector_minus_label = QLabel('Detector (-)')
        grid.addWidget(self.detector_minus_label, 3, 0)
        grid.addWidget(self.detector_minus, 3, 1)
        self.detector_reference = QLabel('Reference: Ground (0)')
        grid.addWidget(self.detector_reference, 3, 1)
        self.detector_minus.setToolTip(wrapped_tooltip(
            'Measure V(+) - V(-).\nGround (0) selects a ground-referenced output.'))
        grid.addWidget(QLabel('Target nullor (error amplifier)'), 4, 0)
        grid.addWidget(self.nullor, 4, 1)
        grid.addWidget(self.differential_source, 5, 0)
        grid.addWidget(self.differential_detector, 5, 1)
        self._combos = (self.source_plus, self.source_minus, self.detector_plus, self.detector_minus, self.nullor)
        for combo in self._combos:
            combo.currentIndexChanged.connect(self._edited)
        self.differential_source.toggled.connect(self._source_mode)
        self.differential_source.toggled.connect(self._edited)
        self.differential_detector.toggled.connect(self._detector_mode)
        self.differential_detector.toggled.connect(self._edited)
        self.detector_plus.currentIndexChanged.connect(self._detector_mode)
        self._source_mode(False)
        self._detector_mode()
        self.tabs.addTab(configuration, 'Configuration')
        self.log_text = QPlainTextEdit()
        self.log_text.setReadOnly(True)
        self.tabs.addTab(self.log_text, 'Error log')
        self.tabs.setMinimumHeight(110)
        layout.addWidget(self.tabs)
        buttons = QHBoxLayout()
        self.check_button = QPushButton('Save and check')
        self.check_button.setToolTip(wrapped_tooltip(
            'Save the current parameters, then check the saved circuit.\n'
            'Saved changes remain even if checking finds errors; RUN stays blocked.\n'
            'The viewer refreshes after saving.\nSave and close external editors first.'))
        self.check_button.clicked.connect(lambda: self.check(save=True))
        self.reload_button = QPushButton('Reload')
        self.reload_button.clicked.connect(self._reload)
        for button in (self.check_button, self.reload_button):
            buttons.addWidget(button)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.setMinimumWidth(470)
        self.hide()

    def _edited(self, *_):
        self._dirty = True
        self.status.setText('Not checked')
        self.status.setStyleSheet('color: darkorange')
        self.log_text.setPlainText('Pending changes. Use Save and check before RUN.')

    def _source_mode(self, enabled):
        self.source_plus_label.setText('Source (+)' if enabled else 'Source')
        self.source_minus.setVisible(enabled)
        self.source_minus_label.setVisible(enabled)

    def _detector_mode(self):
        selected = self.detector_plus.currentData()
        voltage = not selected or selected[0] == 'V'
        if not voltage:
            with QSignalBlocker(self.differential_detector):
                self.differential_detector.setChecked(False)
        self.differential_detector.setEnabled(voltage)
        differential = voltage and self.differential_detector.isChecked()
        self.detector_plus_label.setText('Detector (+)' if differential else 'Detector')
        self.detector_minus.setVisible(differential)
        self.detector_minus_label.setVisible(differential)
        self.detector_reference.setVisible(voltage and not differential)
        self.detector_units_changed.emit(self.detector_units())

    def detector_units(self):
        selected = self.detector_plus.currentData()
        return {'V': 'V', 'I': 'A'}.get(selected[0], '') if selected else ''

    def selection(self):
        sources = [self.source_plus.currentData()] if self.source_plus.currentData() else []
        if self.differential_source.isChecked():
            sources.append(self.source_minus.currentData() or '')
        detector = self.detector_plus.currentData()
        detectors = [detector] if detector else []
        negative = self.detector_minus.currentData()
        if detector and detector[0] == 'V' and self.differential_detector.isChecked() and negative and negative != ['V', '0']:
            detectors.append(negative)
        return dict(source=sources, detector=detectors, nullor=self.nullor.currentData() or '')

    def edits(self):
        return dict(self._draft)

    def _render_values(self):
        from SLiCAP.SLiCAPlex import _eng_notation
        document = dict(components=[dict(instance_id=ref,
            params=dict(self._noise_properties.get(ref, {}), value=raw)) for ref, raw in self._raw_values.items()])
        rows = component_rows(document, self._definitions)
        with QSignalBlocker(self.parameters):
            self.parameters.clearContents()
            self.parameters.setRowCount(len(rows))
            for row, entry in enumerate(rows):
                value = (_eng_notation(float(entry['value']), digits=12)+' '+entry['unit']).strip() if entry['value'] else ''
                if entry['ref'] in self._input_errors:
                    value, entry['state'] = self._input_errors[entry['ref']][0], 'Error'
                noise = entry['noise']
                if entry['ref'] in self._noise_errors:
                    noise, entry['state'] = self._noise_errors[entry['ref']][0], 'Error'
                for column, text in enumerate((entry['ref'], entry['expression'], value, noise, entry['state'])):
                    if column == 3 and entry['noise_kind'] == 'resistor':
                        text = ''  # The combo box paints its own centered label.
                    item = QTableWidgetItem(text)
                    item.setTextAlignment(Qt.AlignCenter)
                    editable = column in (1, 2)
                    if not editable or (column == 2 and not entry['key']):
                        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                    if column == 2:
                        item.setToolTip(value)
                    if column == 3:
                        item.setToolTip(self._noise_tooltip(entry))
                    if column == 2 and not entry['key']:
                        item.setToolTip(wrapped_tooltip('Computed from Expression.\n'
                            'Edit its constituent definitions in the schematic, or replace Expression with one parameter or a direct value.'))
                    if entry['state'] not in ('Valid', 'Default 0'):
                        item.setForeground(QColor('red'))
                    self.parameters.setItem(row, column, item)
                self.parameters.item(row, 0).setData(Qt.UserRole, entry)
                if entry['noise_kind'] == 'resistor':
                    combo = CenteredNoiseComboBox()
                    combo.addItems(['Yes', 'No'])
                    for index in range(combo.count()):
                        combo.setItemData(index, Qt.AlignCenter, Qt.TextAlignmentRole)
                    combo.setCurrentText(noise)
                    combo.setToolTip(self._noise_tooltip(entry))
                    combo.currentTextChanged.connect(lambda text, ref=entry['ref']: self._noise_edited(ref, text))
                    self.parameters.setCellWidget(row, 3, combo)

    @staticmethod
    def _noise_tooltip(entry):
        if entry['noise_kind'] == 'resistor':
            return 'No: disable its thermal and flicker noise (noisetemp=0).'
        return ''

    def _noise_edited(self, ref, text):
        try:
            if ref.upper().startswith('R'):
                if text not in ('Yes', 'No'):
                    raise ValueError('Resistor noise must be Yes or No.')
                self._noise_properties[ref]['noisetemp'] = (self._noise_temperatures.get(ref) or 'T') if text == 'Yes' else '0'
            else:
                raise ValueError('Only resistor noise generation can be edited here.')
            self._draft['noise:'+ref] = text
            self._noise_errors.pop(ref, None)
            self._edited()
        except (ValueError, TypeError) as exc:
            self._noise_errors[ref] = (text, str(exc))
            self._dirty = True
            self.status.setText('Errors found')
            self.status.setStyleSheet('color: red')
            self.log_text.setPlainText(f'{ref}.noise: {exc}')
        self._render_values()

    def _parameter_edited(self, item):
        if item.column() == 3:
            return
        if item.column() not in (1, 2):
            return
        entry = self.parameters.item(item.row(), 0).data(Qt.UserRole)
        ref = entry['ref']
        try:
            if item.column() == 1:
                expression = item.text().strip().strip('{}')
                raw = expression or entry['value']
                self._raw_values[ref] = raw
                self._draft['value:'+ref] = raw
            else:
                value = numeric_value(item.text(), entry['unit']) if item.text().strip() else ''
                if entry['key'].startswith('param:'):
                    name = entry['key'][6:]
                    self._definitions[name] = value
                    self._draft[entry['key']] = value
                else:
                    self._raw_values[ref] = value
                    self._draft['value:'+ref] = value
            self._input_errors.pop(ref, None)
            self._edited()
            self._render_values()
        except (ValueError, TypeError) as exc:
            self._input_errors[ref] = (item.text(), str(exc))
            self._dirty = True
            self.status.setText('Errors found')
            self.status.setStyleSheet('color: red')
            self.log_text.setPlainText(f'{ref}: {exc}')
            self.parameters.item(item.row(), 4).setText('Error')
            self.parameters.item(item.row(), 4).setForeground(QColor('red'))

    def load_file(self, path, nullor='', notify=False):
        previous, self._process = self._process, None
        if previous is not None:
            previous.kill()
        self._saving = False
        source = str(Path(path).resolve()) if path else ''
        self.source = source
        self._token = schematic_token(source)
        self.report = None
        self._dirty = self._conflict = False
        self.parameters.setRowCount(0)
        self._draft, self._definitions, self._raw_values, self._input_errors = {}, {}, {}, {}
        self._noise_properties, self._noise_temperatures, self._noise_errors = {}, {}, {}
        self.detector_units_changed.emit('')
        self.log_text.clear()
        self.status.setText('Not checked')
        self.status.setStyleSheet('')
        self.setVisible(bool(source) and self.parentWidget() is not None and self.parentWidget().isWindow() is False)
        self.visibility_changed.emit(bool(source))
        if source:
            self._start(dict(path=source, nullor=nullor), notify=notify)

    def source_saved(self, source):
        if source != self.source or schematic_token(source) == self._token:
            return
        if self._process is not None and self._saving:
            # The returned file hash distinguishes our write from a concurrent edit.
            return
        if self._dirty:
            self._conflict = True
            self.status.setText('Errors found')
            self.status.setStyleSheet('color: red')
            self.log_text.setPlainText('The file changed outside this panel. Reload before saving pending changes.')
        else:
            target = self.nullor.currentData() or ''
            self.load_file(source, target)

    def _reload(self):
        if self._dirty and QMessageBox.question(self, 'Discard pending changes?',
                'Reload the schematic and discard unapplied panel changes?', QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return
        self.load_file(self.source, self.nullor.currentData() or '')

    def check(self, save=False, callback=None):
        if not self.source or self._process is not None:
            return
        if self._conflict or schematic_token(self.source) != self._token:
            self.status.setText('Errors found')
            self.status.setStyleSheet('color: red')
            QMessageBox.warning(self, 'Schematic changed', 'Reload before saving or checking pending changes.')
            return
        if self.source in self._editors:
            QMessageBox.warning(self, 'Editor is open', 'Save and close this schematic editor before saving panel changes.')
            return
        if save and (self._input_errors or self._noise_errors):
            errors = [f'{ref}: {error[1]}' for ref, error in self._input_errors.items()]
            errors.extend(f'{ref}.noise: {error[1]}' for ref, error in self._noise_errors.items())
            self.log_text.setPlainText('\n'.join(errors))
            self.show_logs()
            return
        request = dict(path=self.source, nullor=self.nullor.currentData() or '')
        if save:
            request.update(edits=self.edits(), selection=self.selection(), save=True, expected_token=self._token)
        self._start(request, callback=callback)

    def gate(self, path, callback, parent=None):
        if str(Path(path).resolve()) != self.source:
            self.load_file(path, notify=True)
        if (self._process is not None or self._dirty or self._conflict or not self.report or
                not self.report.get('ready') or schematic_token(self.source) != self._token):
            QMessageBox.warning(parent or self, 'Complete schematic configuration',
                'Complete Schematic configurations in Edit application data and use Save and check first. See Error log for details.')
            return False
        if self.source in self._editors:
            QMessageBox.warning(parent or self, 'Editor is open', 'Save and close the editor before running the algorithm.')
            return False
        self.check(callback=callback)
        return True

    def _start(self, request, notify=False, callback=None):
        if self._process is not None:
            self._process.kill()
        self._request_number += 1
        number = self._request_number
        path = Path(self._cache.path())/f'request-{number}.json'
        path.write_text(json.dumps(request), encoding='utf-8')
        process = QProcess(self)
        self._process, self._callback = process, callback
        self._saving = request.get('save', False)
        process.setWorkingDirectory(str(self.ROOT))
        env = QProcessEnvironment.systemEnvironment()
        env.insert('QT_QPA_PLATFORM', 'offscreen')
        process.setProcessEnvironment(env)
        timer = QTimer(process)
        timer.setSingleShot(True)
        timer.timeout.connect(process.kill)
        process.finished.connect(lambda code, _status: self._finished(process, code, request, notify, callback))
        process.errorOccurred.connect(lambda _error: self._failed_start(process))
        self.status.setText('Checking...')
        self.status.setStyleSheet('color: darkorange')
        self.check_button.setEnabled(False)
        self.tabs.widget(0).setEnabled(False)
        process.start(sys.executable, ['-m', 'GUI.MOSdesign_GUI', '--check-circuit', str(path)])
        timer.start(60000)

    def _failed_start(self, process):
        if process is self._process and process.error() == QProcess.FailedToStart:
            self._process = None
            self.check_button.setEnabled(True)
            self.tabs.widget(0).setEnabled(True)
            self.status.setText('Errors found')
            self.status.setStyleSheet('color: red')
            self.log_text.setPlainText(process.errorString())

    def _finished(self, process, code, request, notify, callback):
        if process is not self._process:
            process.deleteLater()
            return
        self._process = None
        self.check_button.setEnabled(True)
        self.tabs.widget(0).setEnabled(True)
        try:
            output = bytes(process.readAllStandardOutput()).decode('utf-8')
            if code != 0:
                raise ValueError(bytes(process.readAllStandardError()).decode('utf-8', errors='replace'))
            report = json.loads(output)
            if list(schematic_token(self.source) or []) != list(report.get('token') or []):
                raise ValueError('Schematic changed while checking. Reload and check again.')
            if request.get('save') and not report.get('saved'):
                # A failed file write must not replace or discard the current draft.
                previous_token = self._token
                self._display_report(report, populate=False)
                if self._token != previous_token:
                    self._conflict, self._token = True, previous_token
                self._dirty = True
            else:
                self._display_report(report)
            if report.get('saved'):
                self._conflict = False
                self.applied.emit(self.source, report['selection'].get('nullor', request.get('nullor', '')))
            if notify and report.get('issues'):
                QMessageBox.warning(self, 'Schematic needs attention',
                    f"{len(report['issues'])} issues need attention. Complete Schematic configurations before RUN; see Error log.")
            if callback and report.get('ready'):
                callback()
            if self.source in self._editors:
                self.tabs.widget(0).setEnabled(False)
                self.check_button.setEnabled(False)
                self.status.setText('Editor open - save and close to configure')
        except Exception as exc:
            self.status.setText('Errors found')
            self.status.setStyleSheet('color: red')
            self.log_text.setPlainText(str(exc))
            self.report = None
        finally:
            process.deleteLater()

    @staticmethod
    def _fill_combo(combo, options, selected):
        combo.clear()
        combo.addItem('Select / none', None)
        for text, data in options:
            combo.addItem(text, data)
        for index in range(combo.count()):
            if combo.itemData(index) == selected:
                combo.setCurrentIndex(index)
                break

    def _display_report(self, report, populate=True):
        self.report = report
        self._token = tuple(report['token']) if report.get('token') else None
        issues = report.get('issues', [])
        if populate:
            blockers = [QSignalBlocker(obj) for obj in (*self._combos, self.differential_source, self.differential_detector)]
            self._draft, self._input_errors = {}, {}
            self._noise_errors = {}
            self._definitions = dict(report.get('definitions', {}))
            self._raw_values = {row['ref']: row['expression'] or row['value'] for row in report['rows']}
            self._noise_properties = {row['ref']: dict(row.get('noise_parameters', {})) for row in report['rows']}
            self._noise_temperatures = {}
            for ref, params in self._noise_properties.items():
                try:
                    if resistor_noise_enabled(params.get('noisetemp')):
                        self._noise_temperatures[ref] = params['noisetemp']
                except ValueError:
                    pass
            self._render_values()
            selection = report.get('selection', {})
            sources, detectors = selection.get('source', []), selection.get('detector', [])
            options = [(value, value) for value in report['sources']]
            for index, combo in enumerate((self.source_plus, self.source_minus)):
                self._fill_combo(combo, options, sources[index] if len(sources) > index else None)
            self.differential_source.setChecked(len(sources) == 2)
            self._source_mode(len(sources) == 2)
            voltage_options = [('Ground (0)' if value == '0' else 'V_'+value, ['V', value])
                               for value in ['0']+report['nodes']]
            detector_options = voltage_options + [('I_'+value, ['I', value]) for value in report['currents']]
            self._fill_combo(self.detector_plus, detector_options, detectors[0] if detectors else None)
            self._fill_combo(self.detector_minus, voltage_options, detectors[1] if len(detectors) > 1 else ['V', '0'])
            self.detector_minus.removeItem(0)  # A voltage reference always names a node, including ground.
            self.differential_detector.setChecked(len(detectors) > 1 and detectors[1] != ['V', '0'])
            self._fill_combo(self.nullor, [(value, value) for value in report['nullors']], selection.get('nullor'))
            del blockers
            self._detector_mode()
            self._dirty = False
            self.detector_units_changed.emit(self.detector_units())
        self.status.setText('No errors' if report.get('ready') else 'Errors found')
        self.status.setStyleSheet('color: green' if report.get('ready') else 'color: red')
        lines = [f"{i['target']}: {i['message']}\n{i['action']}" for i in issues]
        self.log_text.setPlainText('\n\n'.join(lines) or 'No errors.')
        self.tabs.setTabText(1, f'Error log ({len(issues)})' if issues else 'Error log')

    def show_logs(self):
        self.tabs.setCurrentIndex(1)

    def launch_editor(self, path):
        source = str(Path(path).resolve())
        if source == self.source and self._dirty and QMessageBox.question(self, 'Discard pending panel edits?',
                'Opening the editor will reload the file afterwards. Discard pending panel edits?',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        if source in self._editors:
            QMessageBox.information(self, 'Editor already open', 'Save and close the existing editor for this schematic first.')
            return
        process = QProcess(self)
        self._editors[source] = process
        process.setWorkingDirectory(str(self.ROOT))
        process.finished.connect(lambda *_: self._editor_finished(source, process))
        process.errorOccurred.connect(lambda *_: self._editor_finished(source, process) if process.error() == QProcess.FailedToStart else None)
        process.start(sys.executable, worker_arguments('SLiCAP.schematic.main', '--schematic-only', '--config', 'basic', source))
        if self.source == source:
            self.tabs.widget(0).setEnabled(False)
            self.check_button.setEnabled(False)
            self.status.setText('Editor open - save and close to configure')

    def _editor_finished(self, source, process):
        self._editors.pop(source, None)
        process.deleteLater()
        if source == self.source:
            self.load_file(source, self.nullor.currentData() or '')

    def close_workers(self):
        if self._process is not None:
            self._process.kill()
            self._process.waitForFinished(1500)


#!/usr/bin/env python3

import configparser
import gc
import html
import io
import json
import math
import os
import re
import subprocess
import sys
import threading
import traceback
from contextlib import redirect_stdout
from copy import copy, deepcopy
from pathlib import Path
from Noise_Design.SLiCAPmosNoise import OBJECTIVE_TIE_RTOL, ekv_inversion_from_voltage

from PySide6.QtCore import QUrl, QEvent, QObject, QPoint, QProcess, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QDesktopServices, QColor, QFont, QFontDatabase, QIcon, QKeySequence, QPainter, QPalette, QPen, QShortcut, QTextDocument
from PySide6.QtSvgWidgets import QGraphicsSvgItem
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog,
    QFileDialog, QFrame, QGraphicsScene, QGraphicsView, QGridLayout,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
    QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QRadioButton, QScrollArea, QSplitter, QStackedWidget, QStyle, QStyledItemDelegate, QStyleOptionHeader, QStyleOptionViewItem,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

import SLiCAP as sl
from Noise_Design.SLiCAPmosNoise import (MOSdesignProject, str2number, validate_temperature,
                            save_ini, load_ini, lut_bins, save_lut_csv,
                            plot_design_space_figure, DESIGN_SPACE_COLORS,
                            save_results_table, LegacyCurrentConfigError,
                            convert_fixed_current_ini, DESIGN_STRATEGIES)
from GUI.MOSdesign_GUI_Scan import length_plan, run_length_design, scan_enabled

_BASE_DIR = ROOT
_APP_ICON_PATH = APP_ROOT / "GUI" / "assets" / "mos_design_icon.svg"


def _project_path_text(path: str | Path) -> str:
    """Return project-relative POSIX path when possible, else POSIX absolute path."""
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(_BASE_DIR).as_posix()
    except ValueError:
        return resolved.as_posix()


def _set_windows_app_id():
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("tcas1.mos_noise_design")
    except Exception:
        pass


_MAX_RMS_LABEL = 'Maximum RMS output noise'
_INPUT_RMS_LABEL = 'Maximum RMS output noise contributed by input-stage'
_STRUCTURE_RMS_LABEL = 'RMS output noise contributed by structure'


def _pre_thread_cleanup():
    try:
        import matplotlib.pyplot as _plt
        _plt.close("all")
    except Exception:
        pass
    gc.collect()


def _set_combo(combo: QComboBox, value: str):
    """Select `value` in a QComboBox; no-op if not present."""
    idx = combo.findText(value)
    if idx >= 0:
        combo.setCurrentIndex(idx)


def _fmt_num(v, default="") -> str:
    """Format a numeric value as :.2e; return *default* if v is empty/None."""
    if v == "" or v is None:
        return default
    try:
        return f"{float(v):.2e}"
    except (TypeError, ValueError):
        return str(v)


def _fmt_plain(v, default="") -> str:
    """Format a numeric value in plain (non-scientific) notation."""
    if v == "" or v is None:
        return default
    try:
        return f"{float(v):g}"
    except (TypeError, ValueError):
        return str(v)


def _strategy_tag(label):
    match = re.match(r'^(\d+[a-z]?)[_\s]+(.+)', label)
    if match and match[1] == '1':
        return 'Noise assessment'
    return (match[2] if match else label).split(' (')[0]


def _circled_number(number):
    for start, stop, code in ((1, 20, 0x2460), (21, 35, 0x3251), (36, 50, 0x32B1)):
        if start <= number <= stop:
            return chr(code + number - start)
    return f'({number})'


def _plot_origin(data):
    return f"{_circled_number(data['verification_index'])}_{_strategy_tag(data['strategy_label'])}"


def _optional_budget(text, name):
    if not text.strip():
        return None
    value = str2number(text.strip())
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive, or left empty.")
    return float(value)


def _noise_allocation(text):
    value = str2number(text.strip())
    if not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= 1:
        raise ValueError("Noise allocation r must be finite and satisfy 0 < r <= 1.")
    return float(value)


def _budget_rms(prj, attribute):
    try:
        variance = getattr(prj, attribute)
    except (AttributeError, KeyError):
        return None
    return math.sqrt(variance) if math.isfinite(variance) and variance >= 0 else None


def _compact_result_status(row, reference=False, units=''):
    def finite(value):
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError):
            return False

    failures = []
    if not finite(row.get('id')) or float(row['id']) == 0:
        failures.append('No valid device operating point')
    if not finite(row.get('rms_w')) or float(row['rms_w']) < 0:
        failures.append('Noise evaluation unavailable')
    checks = [('dc_success', 'DC bias failed'), ('geometry_pass', 'Geometry bounds exceeded')]
    check_vgs = not reference and row.get('vgs_pass') is False
    if reference:
        checks.append(('model_noise_pass', 'Reference noise estimate exceeds the allocated budget'))
    else:
        checks.extend([('budget_pass', 'Noise budget exceeded'),
                       ('model_feasible', 'Reduced-model infeasible')])
        if row.get('resource_constraints_applied') is not False:
            checks.extend([('current_budget_pass', 'Current upper bound exceeded'),
                           ('area_budget_pass', 'Area upper bound exceeded')])
    for key, reason in checks:
        if row.get(key) is False:
            failures.append(reason)
    detail = row.get('status_detail') or row.get('display_status') or ''
    detail = re.sub(r';?\s*(?:independent BSIM verification remains separate\.?|verify BSIM\.?)',
                    '\nReady for BSIM verification', detail, flags=re.IGNORECASE)
    for reason in failures + (['Outside driving range'] if check_vgs else []):
        if reason not in detail:
            detail = '; '.join(filter(None, (detail, reason)))
    ceiling = row.get('noise_ceiling_squared')
    if finite(row.get('rms_w')):
        detail += f"\nOutput RMS: {float(row['rms_w']):.9g} {units}."
    if finite(ceiling) and float(ceiling) >= 0:
        detail += f"\nAllocated combined RMS ceiling: {math.sqrt(float(ceiling)):.9g} {units}."
    if (row.get('constraint_context') or {}).get('noise_budget_applied') is False:
        detail += '\nNoise-budget enforcement was not applied to this verification.'
    status = 'Failed' if failures else 'Check VGS' if check_vgs else 'Success'
    noise_failed = row.get('model_noise_pass') is False if reference else row.get('budget_pass') is False
    if noise_failed and finite(ceiling) and float(ceiling) > 0 and finite(row.get('rms_w')):
        excess = 100*(float(row['rms_w'])/math.sqrt(float(ceiling))-1)
        if excess > 0:
            status = f"exceed {format(excess, '#.3g').rstrip('.')}%"
    return status, (detail or 'Applicable stage checks passed.')


def _verification_pass(prj):
    for engine in ('SLiCAP', 'NGspice'):
        row = (getattr(prj, 'ver_results', None) or {}).get(engine)
        if not row or row.get('rms_w') is None:
            return False
        if not math.isfinite(row['rms_w']):
            return False
        if any(row.get(key) is False for key in
               ('budget_pass', 'vgs_pass', 'current_budget_pass', 'area_budget_pass',
                'dc_success')):
            return False
    return True


SYMBOLS = {
    'N_in': '<i>N</i><sub>in</sub>', 'r': '<i>r</i>',
    'I_spec': '<i>I</i><sub>spec</sub>', 'A_spec': '<i>A</i><sub>spec</sub>',
    'f_min': '<i>f</i><sub>min</sub>', 'f_max': '<i>f</i><sub>max</sub>',
    'W_min': '<i>W</i><sub>min</sub>', 'W_max': '<i>W</i><sub>max</sub>',
    'W_f': '<i>W</i><sub>f</sub>', 'W_f,min': '<i>W</i><sub>f,min</sub>',
    'W_f,max': '<i>W</i><sub>f,max</sub>',
    'L_min': '<i>L</i><sub>min</sub>', 'L_max': '<i>L</i><sub>max</sub>',
    'I_min': '<i>I</i><sub>min</sub>', 'I_max': '<i>I</i><sub>max</sub>',
    'VGS': '<i>V</i><sub>GS</sub>', 'Vgs': '<i>V</i><sub>GS</sub>',
    'Vds': '<i>V</i><sub>DS</sub>', 'Vsb': '<i>V</i><sub>SB</sub>',
    'Ids': '<i>I</i><sub>DS</sub>', 'gm': '<i>g</i><sub>m</sub>',
    'ciss': '<i>c</i><sub>iss</sub>', 'cgg': '<i>c</i><sub>gg</sub>',
    'fT': '<i>f</i><sub>T</sub>',
    'IC': '<i>IC</i>', 'W': '<i>W</i>', 'L': '<i>L</i>', 'M': '<i>M</i>',
}
TOKEN = re.compile(r'(?<![A-Za-z0-9_])(' + '|'.join(
    re.escape(k) for k in sorted(SYMBOLS, key=len, reverse=True)) + r')(?![A-Za-z0-9_])')


def math_text(text):
    return TOKEN.sub(lambda match: SYMBOLS[match[0]], html.escape(str(text))).replace('\n', '<br>').replace('^2', '<sup>2</sup>')


class MathLabel(QLabel):
    def setText(self, text):
        super().setText(math_text(text))

    def __init__(self, text='', parent=None):
        super().__init__(parent)
        self.setTextFormat(Qt.RichText)
        self.setText(text)


class _MathItemDelegate(QStyledItemDelegate):
    def _document(self, option, index):
        document = QTextDocument()
        document.setDefaultFont(option.font)
        document.setDocumentMargin(0)
        role = (QPalette.ColorRole.HighlightedText if option.state & QStyle.State_Selected
                else QPalette.ColorRole.Text)
        color = option.palette.color(role).name()
        document.setHtml(f'<span style="color:{color}">{math_text(index.data())}</span>')
        return document

    def paint(self, painter, option, index):
        styled = QStyleOptionViewItem(option)
        self.initStyleOption(styled, index)
        document = self._document(styled, index)
        styled.text = ''
        style = styled.widget.style() if styled.widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, styled, painter, styled.widget)
        rect = style.subElementRect(QStyle.SE_ItemViewItemText, styled, styled.widget)
        painter.save()
        painter.setClipRect(rect)
        painter.translate(rect.left(), rect.top()+(rect.height()-document.size().height())/2)
        document.drawContents(painter)
        painter.restore()

    def sizeHint(self, option, index):
        document = self._document(option, index)
        return QSize(math.ceil(document.idealWidth())+12, math.ceil(document.size().height())+8)


class MathComboBox(QComboBox):
    """Use the same mathematical typography in the selection and popup list."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setItemDelegate(_MathItemDelegate(self))
        self.setLabelDrawingMode(QComboBox.LabelDrawingMode.UseDelegate)


class MathHeader(QHeaderView):
    """Rich-text symbols without rasterizing the table's column headings."""
    def __init__(self, parent):
        super().__init__(Qt.Horizontal, parent)

    def _document(self, index):
        doc = QTextDocument()
        doc.setDefaultFont(self.font())
        doc.setDocumentMargin(2)
        text = self.model().headerData(index, self.orientation(), Qt.DisplayRole) or ''
        color = self.palette().buttonText().color().name()
        doc.setHtml(f'<div style="text-align:center;color:{color}">{math_text(text)}</div>')
        return doc

    def sectionSizeFromContents(self, index):
        doc = self._document(index)
        return QSize(max(super().sectionSizeFromContents(index).width(),
                         math.ceil(doc.idealWidth())+18), math.ceil(doc.size().height())+12)

    def paintSection(self, painter, rect, index):
        if not rect.isValid():
            return
        painter.save()
        option = QStyleOptionHeader()
        self.initStyleOption(option)
        option.rect, option.section, option.text = rect, index, ''
        self.style().drawControl(QStyle.CE_Header, option, painter, self)
        doc = self._document(index)
        doc.setTextWidth(rect.width()-8)
        painter.translate(rect.left()+4, rect.top()+(rect.height()-doc.size().height())/2)
        doc.drawContents(painter)
        painter.restore()


class FlowSteps(QWidget):
    """Native controls with connector lines following their actual positions."""
    def __init__(self, definitions, parent=None):
        super().__init__(parent)
        self.buttons, self.statuses = {}, {}
        self._main_keys = ('app', 'process', 'design', 'verify', 'plot')
        self._status_width = self.fontMetrics().horizontalAdvance('Running…') + 6
        for key, title, callback in definitions:
            button = QPushButton(title, self)
            button.setMinimumHeight(32)
            button.clicked.connect(callback)
            status = QLabel('', self)
            # Reserve status space so progress messages do not move the buttons.
            status.setFixedWidth(self._status_width)
            self.buttons[key], self.statuses[key] = button, status

    def minimumSizeHint(self):
        main_width = max(self.buttons[key].sizeHint().width() for key in self._main_keys)
        branch_width = self.buttons['lut'].sizeHint().width()
        branch_left = main_width//2 + self._status_width + 24
        half_width = branch_left + max(branch_width, branch_width//2+6+self._status_width) + 16
        return QSize(2*half_width, 5*32 + 4*32 + 16)

    def sizeHint(self):
        return self.minimumSizeHint()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        axis = self.width()//2
        gap = max(32, (self.height()-16-5*32)//4)
        main_width = max(self.buttons[key].sizeHint().width() for key in self._main_keys)
        for key, button in self.buttons.items():
            # Odd widths put every main button center on the exact same pixel.
            width = button.sizeHint().width() | 1
            row = 2 if key == 'lut' else self._main_keys.index(key)
            left = (axis + main_width//2 + self._status_width + 24
                    if key == 'lut' else axis-width//2)
            button.setGeometry(left, 8+row*(32+gap), width, 32)
            if key == 'lut':
                self.statuses[key].setGeometry(left+width//2+6, button.y()+36,
                                              self._status_width, self.fontMetrics().height())
            else:
                self.statuses[key].setGeometry(left+width+6, button.y(), self._status_width, 32)

    def _connector_points(self):
        for origin, destination in (('app', 'process'), ('process', 'design'),
                ('design', 'verify'), ('verify', 'plot'), ('process', 'lut'), ('lut', 'verify')):
            start, end = self.buttons[origin], self.buttons[destination]
            yield (start.mapTo(self, QPoint(start.rect().center().x(), start.height())),
                   end.mapTo(self, QPoint(end.rect().center().x(), -3)))

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        for index, (start, end) in enumerate(self._connector_points()):
            pen = QPen(self.palette().buttonText().color(), 1.3)
            pen.setStyle(Qt.DashLine if index >= 4 else Qt.SolidLine)
            painter.setPen(pen)
            x1, y1, x2, y2 = start.x(), start.y(), end.x(), end.y()
            middle = (y1+y2)//2
            if x1 == x2:
                painter.drawLine(x1, y1, x2, y2)
            elif index == 4:
                # Branch off the existing main line without painting over it.
                painter.drawLine(x1, middle, x2, middle)
                painter.drawLine(x2, middle, x2, y2)
            else:
                painter.drawLine(x1, y1, x1, middle)
                painter.drawLine(x1, middle, x2, middle)
                continue
            pen.setStyle(Qt.SolidLine)
            painter.setPen(pen)
            painter.drawLine(x2, y2, x2-3, y2-4)
            painter.drawLine(x2, y2, x2+3, y2-4)


def _set_summary_rows(group, rows, centered=False):
    grid = group.layout() or QGridLayout(group)
    while grid.count():
        item = grid.takeAt(0)
        widget = item.widget()
        if widget:
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
    if centered:
        grid.setAlignment(Qt.AlignVCenter)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
    group.value_labels, group.key_labels = {}, {}
    for r, (label, value) in enumerate(rows):
        key = MathLabel(f'{label}:' if centered else label)
        key.setWordWrap(True)
        item = MathLabel(value)
        item.setWordWrap(True)
        if centered:
            font = key.font()
            font.setBold(True)
            key.setFont(font)
            key.setWordWrap(False)
            key.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            item.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            item.setStyleSheet('color: gray')
            row = QWidget()
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(6)
            line.addWidget(key, 0, Qt.AlignTop)
            line.addWidget(item, 1, Qt.AlignTop)
            grid.addWidget(row, r, 0, 1, 2)
        else:
            grid.addWidget(key, r, 0)
            grid.addWidget(item, r, 1)
        group.key_labels[label] = key
        group.value_labels[label] = item


def summary_group(rows, parent=None):
    group = QGroupBox('Inputs and active constraints', parent)
    _set_summary_rows(group, rows)
    return group


def _set_summary_sections(group, sections):
    grid = group.layout() or QGridLayout(group)
    while grid.count():
        item = grid.takeAt(0)
        widget = item.widget()
        if widget:
            # Nested dialogs can delay deferred deletion; stop painting now.
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
    grid.setAlignment(Qt.AlignVCenter)
    grid.setColumnStretch(0, 1)
    grid.setColumnStretch(1, 0)
    group.sections, group.value_labels, group.key_labels = {}, {}, {}
    for row, (title, values) in enumerate(sections):
        box = QGroupBox(title)
        _set_summary_rows(box, values, centered=True)
        grid.addWidget(box, row, 0)
        group.sections[title] = box
        group.value_labels.update(box.value_labels)
        group.key_labels.update(box.key_labels)


class _ScientificValueEdit(QLineEdit):
    """Display three significant digits without rounding the stored value."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._value = None
        self._display = ''
        self.editingFinished.connect(self._format_value)

    def set_value(self, value):
        self._value = value
        self._display = _fmt_num(value)
        self.setText(self._display)

    def value(self):
        return self._value if self.text() == self._display else str2number(self.text())

    def _format_value(self):
        try:
            value = self.value()
            if isinstance(value, (int, float)) and math.isfinite(value):
                self.set_value(value)
        except (TypeError, ValueError):
            pass


class RunSummaryDialog(QDialog):
    def __init__(self, sections, parent=None, title='Run summary'):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(680)
        outer = QVBoxLayout(self)
        self.group = QWidget(self)
        _set_summary_sections(self.group, sections)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(self.group)
        screen = QApplication.primaryScreen()
        height = screen.availableGeometry().height() if screen is not None else 900
        scroll.setMinimumHeight(min(self.group.sizeHint().height()+8, max(260, height-220)))
        outer.addWidget(scroll)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton('Cancel')
        cancel.clicked.connect(self.reject)
        run = QPushButton('RUN')
        run.setDefault(True)
        run.clicked.connect(self.accept)
        buttons.addWidget(cancel)
        buttons.addWidget(run)
        outer.addLayout(buttons)


class LUTSettingsDialog(QDialog):
    def __init__(self, gui):
        super().__init__(gui)
        self.gui = gui
        self.config = None
        self.setWindowTitle('LUT design space')
        self.setMinimumWidth(650)
        self.values = dict.fromkeys(('w_min', 'w_max', 'l_min', 'l_max',
                                    'i_min', 'i_max', 'vgs_min', 'vgs_max'))
        self.values.update(points_w=50, points_i=50, points_l=50,
                           use_current_budget=gui.prj.i_max is not None,
                           use_area_budget=gui.prj.a_max is not None,
                           use_voltage_bounds=gui.prj.vgs_min is not None)
        self.values.update(gui._lut_params)
        self._algorithmic_bounds = gui._algorithmic_l_range()
        self.edits, self.checks, self._manual = {}, {}, {}
        outer = QVBoxLayout(self)
        settings = QGroupBox('Settings')
        grid = QGridLayout(settings)
        definitions = (
            ('use_current_budget', 'Enable current limit I_spec', gui.prj.i_max is not None),
            ('use_area_budget', 'Enable area limit A_spec', gui.prj.a_max is not None),
            ('use_voltage_bounds', 'Enable specified VGS bounds', gui.prj.vgs_min is not None),
            ('use_default_voltage_bounds', 'Enable default VGS bounds (default IC interval)', True),
            ('use_algorithmic_length', 'Use L range from algorithmic automation', self._algorithmic_bounds is not None))
        for r, (key, label, enabled) in enumerate(definitions):
            check = QCheckBox()
            check.setEnabled(enabled)
            check.setToolTip('Inherit and lock these upstream bounds. When unchecked, nonblank '
                             'local bounds remain active; current and voltage ranges are independent.'
                             if enabled else 'No corresponding input was provided; local bounds remain editable.')
            grid.addWidget(check, r, 0)
            grid.addWidget(MathLabel(label), r, 1, 1, 3)
            self.checks[key] = check
        self.checks['use_area_budget'].setToolTip(
            'Filter by W L <= A_spec / N_in; the W and L scan ranges remain editable.')
        self.checks['use_current_budget'].setToolTip('Use the total-stage I_spec / N_in as the per-device current upper bound.')
        self.checks['use_voltage_bounds'].setToolTip(
            'Use the VGS bounds specified in CMOS process data.' if gui.prj.vgs_min is not None else
            'No specified VGS bounds are available in CMOS process data.')
        self.checks['use_default_voltage_bounds'].setToolTip('Use the default IC interval at each L instead of specified VGS bounds.')
        self.checks['use_algorithmic_length'].setToolTip(
            'Lock L to the configured automation range, or to its fixed-L point.' if self._algorithmic_bounds is not None else
            'No valid L setting is available from Algorithmic automation.')
        grid.addWidget(QLabel('Resolution (points/decade)'), 5, 0, 1, 4)
        for column, axis in enumerate(('w', 'i', 'l')):
            grid.addWidget(MathLabel({'w': 'W', 'i': 'Ids', 'l': 'L'}[axis]), 6, column)
            key = f'points_{axis}'
            self.edits[key] = QLineEdit(f'{self.values[key]:g}')
            self.edits[key].setMaximumWidth(130)
            grid.addWidget(self.edits[key], 7, column)
        outer.addWidget(settings)
        ranges = QGroupBox('Simulation range')
        range_grid = QGridLayout(ranges)
        for column, title in enumerate(('Quantity', 'Minimum', 'Maximum', 'Unit')):
            range_grid.addWidget(QLabel(title), 0, column)
        for r, (axis, label, unit) in enumerate((('w', 'W (total width)', 'm'),
                ('l', 'L', 'm'), ('i', 'Ids', 'A'), ('vgs', '|VGS|', 'V')), 1):
            range_grid.addWidget(MathLabel(label), r, 0)
            for column, end in enumerate(('min', 'max'), 1):
                key = f'{axis}_{end}'
                value = self.values.get(key)
                edit = QLineEdit('' if value in (None, '') else f'{value:.15g}')
                self.edits[key] = edit
                range_grid.addWidget(edit, r, column)
            range_grid.addWidget(QLabel(unit), r, 3)
        outer.addWidget(ranges)
        self._fitting_button = QPushButton('Set L range and minimum width from fitting')
        fitting_available = bool(gui._fitting_geometry())
        self._fitting_button.setEnabled(fitting_available)
        self._fitting_button.setToolTip(
            'Set editable W_min, L_min and L_max from the selected fitted library; keep W_max unchanged.' if fitting_available else
            'No fitted geometry metadata is available for the selected MOS model and corner.')
        self._fitting_button.clicked.connect(self._set_fitting_range)
        outer.addWidget(self._fitting_button)
        self.estimate = QLabel('')
        self.estimate.setWordWrap(True)
        outer.addWidget(self.estimate)
        note = MathLabel('Scan current, W and L are per device; application I_spec '
                         'and A_spec are total-stage budgets.')
        note.setWordWrap(True)
        outer.addWidget(note)
        for key, check in self.checks.items():
            check.toggled.connect(lambda checked, name=key: self._toggle(name, checked))
        for key in ('use_current_budget', 'use_area_budget'):
            self.checks[key].setChecked(bool(self.values[key]) and self.checks[key].isEnabled())
        use_specified = (self.checks['use_voltage_bounds'].isEnabled()
                         and self.values['use_voltage_bounds'])
        use_default = (bool(gui._lut_params) and not use_specified and
                       self.values.get('vgs_min') is None and self.values.get('vgs_max') is None)
        if use_specified or use_default:
            self.checks['use_voltage_bounds' if use_specified else 'use_default_voltage_bounds'].setChecked(True)
        self.checks['use_algorithmic_length'].setChecked(
            self._algorithmic_bounds is not None and gui._lut_use_algorithmic_length is not False)
        for edit in self.edits.values():
            edit.textChanged.connect(self._preview)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton('Cancel')
        cancel.clicked.connect(self.reject)
        run = QPushButton('RUN')
        run.clicked.connect(self._on_ok)
        buttons.addWidget(cancel)
        buttons.addWidget(run)
        outer.addLayout(buttons)
        self._preview()

    def _toggle(self, key, checked):
        project = self.gui.prj
        if key == 'use_algorithmic_length':
            for field, value in zip(('l_min', 'l_max'), self._algorithmic_bounds or (None, None)):
                edit = self.edits[field]
                if checked:
                    self._manual[field] = edit.text()
                    edit.setText(f'{value:.6g}')
                else:
                    edit.setText(self._manual.pop(field, edit.text()))
                edit.setEnabled(not checked)
                edit.setToolTip('Locked to Algorithmic automation' if checked else 'Local scan bound')
            self._preview()
            return
        if key in ('use_voltage_bounds', 'use_default_voltage_bounds'):
            other = 'use_default_voltage_bounds' if key == 'use_voltage_bounds' else 'use_voltage_bounds'
            if checked and self.checks[other].isChecked():
                self.checks[other].setChecked(False)
            for field in ('vgs_min', 'vgs_max'):
                edit = self.edits[field]
                if checked:
                    self._manual[field] = edit.text()
                    value = getattr(project, field) if key == 'use_voltage_bounds' else None
                    edit.setText('' if value is None else f'{value:.15g}')
                else:
                    edit.setText(self._manual.pop(field, edit.text()))
                edit.setPlaceholderText('Default IC interval' if checked and key == 'use_default_voltage_bounds' else '')
                edit.setEnabled(not checked)
                edit.setToolTip('Inherited voltage bounds' if checked else 'Enter the local driving-voltage range.')
            self._preview()
            return
        for field, value in ({'i_max': project.current_limit_per_device}
                             if key == 'use_current_budget' else {}).items():
            edit = self.edits[field]
            if checked:
                self._manual[field] = edit.text()
                edit.setText(f'{value:.6g}')
            else:
                edit.setText(self._manual.pop(field, edit.text()))
            edit.setEnabled(not checked)
            edit.setToolTip('Upper bound fixed at I_spec / N_in; the lower bound remains editable.'
                            if checked else 'Local scan bound')
        self._preview()

    def _set_fitting_range(self):
        for field, value in self.gui._fitting_geometry().items():
            if self.edits[field].isEnabled():
                self.edits[field].setText(f'{value:.15g}')
        self._preview()

    def collect(self):
        from Noise_Design.SLiCAPmosNoise import str2number
        config = {}
        for key, edit in self.edits.items():
            text = edit.text().strip()
            if key.startswith('vgs_') and self.checks['use_default_voltage_bounds'].isChecked():
                config[key] = None
            elif not text:
                raise ValueError(f'Enter {key.replace("_", " ")} to define the simulation range.')
            else:
                config[key] = str2number(text)
        config.update({key: check.isChecked() for key, check in self.checks.items()
                       if key not in ('use_default_voltage_bounds', 'use_algorithmic_length')})
        if self.checks['use_algorithmic_length'].isChecked():
            config['l_min'], config['l_max'] = self._algorithmic_bounds
        return self.gui.prj.prepare_lut_settings(config)

    def _preview(self):
        try:
            config = self.collect()
            ni, nw, nl = self.gui.prj.lut_grid_shape(config)
            self.estimate.setText(f'Grid: N_I={ni}, N_W={nw}, N_L={nl}; {ni*nw*nl:,} points before filtering.')
        except (ValueError, TypeError, KeyError) as exc:
            self.estimate.setText(str(exc))

    def _on_ok(self):
        try:
            config = self.collect()
        except (ValueError, TypeError) as exc:
            QMessageBox.warning(self, 'Invalid simulation range', str(exc))
            return
        count = math.prod(self.gui.prj.lut_grid_shape(config))
        if count > 5_000_000 and QMessageBox.question(self, 'Large scan',
                f'This scan contains {count:,} points. Continue?', QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return
        self.config = config
        self.accept()


class _ResultHeader(QWidget):
    close_requested = Signal()

    def __init__(self, text, parent=None):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        label = MathLabel(text)
        font = label.font()
        font.setBold(True)
        label.setFont(font)
        label.setWordWrap(True)
        row.addWidget(label, 1)
        self.close_button = QPushButton("X")
        self.close_button.setFixedSize(24, 24)
        self.close_button.setToolTip("Remove only this result from the view and exports")
        self.close_button.clicked.connect(self.close_requested.emit)
        policy = self.close_button.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.close_button.setSizePolicy(policy)
        row.addWidget(self.close_button)
        self.close_button.hide()


class _ResultCard(QWidget):
    """Reveal result controls without changing the card's layout or size."""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.result_header = _ResultHeader(title, self)
        self._hovered = False

    def enterEvent(self, event):
        self._hovered = True
        self.result_header.close_button.show()
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.result_header.close_button.hide()
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._hovered:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(self.palette().mid().color(), 1))
            painter.setBrush(self.palette().alternateBase())
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 5, 5)




# ── Define-filter dialog ───────────────────────────────────────────────────────

class DefineFilterWindow(QDialog):

    def __init__(self, parent, filter_key: str, current_params: dict):
        super().__init__(parent)
        self.setWindowTitle("Define filter parameters")
        self.setModal(True)
        self.setSizeGripEnabled(False)
        self.result = None
        self._build(filter_key, dict(current_params))
        self.exec()

    def _build(self, key: str, params: dict):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        if key == "din_a":
            layout.addWidget(QLabel("No parameters required."))
            btn = QPushButton("OK")
            btn.clicked.connect(self._ok_empty)
            layout.addWidget(btn)
        elif key == "cds":
            self._build_cds(layout, params)
        elif key in ("lp", "hp"):
            self._build_lp_hp(layout, params)
        elif key == "bp":
            self._build_bp(layout, params)

    def _build_cds(self, layout: QVBoxLayout, params: dict):
        grid = QGridLayout()
        grid.addWidget(QLabel("Sample delay τ [s]:"), 0, 0)
        self._tau = QLineEdit(str(params.get("tau", "")))
        grid.addWidget(self._tau, 0, 1)
        layout.addLayout(grid)
        btn = QPushButton("OK")
        btn.clicked.connect(self._ok_cds)
        layout.addWidget(btn)

    def _build_char_ripple(self, layout: QVBoxLayout):
        rb_row = QHBoxLayout()
        self._char_group = QButtonGroup(self)
        for char in ("Chebyshev1", "Butterworth", "Bessel"):
            rb = QRadioButton(char)
            self._char_group.addButton(rb)
            rb_row.addWidget(rb)
            if char == getattr(self, "_char_default", "Chebyshev1"):
                rb.setChecked(True)
        layout.addLayout(rb_row)
        ripple_row = QHBoxLayout()
        self._ripple_lbl = QLabel("Ripple [dB]:")
        self._ripple_ent = QLineEdit(getattr(self, "_ripple_default", "0.1"))
        ripple_row.addWidget(self._ripple_lbl)
        ripple_row.addWidget(self._ripple_ent)
        layout.addLayout(ripple_row)
        self._char_group.buttonToggled.connect(self._update_ripple_state)
        self._update_ripple_state()

    def _build_lp_hp(self, layout: QVBoxLayout, params: dict):
        self._char_default   = params.get("char", "Chebyshev1")
        self._ripple_default = str(params.get("ripple", "0.1"))
        self._build_char_ripple(layout)
        grid = QGridLayout()
        grid.addWidget(QLabel("-3 dB frequency [Hz]:"), 0, 0)
        self._fc = QLineEdit(str(params.get("f_c", "")))
        grid.addWidget(self._fc, 0, 1)
        grid.addWidget(QLabel("Order:"), 1, 0)
        self._order = QLineEdit(str(params.get("order", "")))
        grid.addWidget(self._order, 1, 1)
        layout.addLayout(grid)
        btn = QPushButton("OK")
        btn.clicked.connect(self._ok_lp_hp)
        layout.addWidget(btn)

    def _build_bp(self, layout: QVBoxLayout, params: dict):
        self._char_default   = params.get("char", "Chebyshev1")
        self._ripple_default = str(params.get("ripple", "0.1"))
        self._build_char_ripple(layout)
        grid = QGridLayout()
        grid.addWidget(QLabel("Centre frequency [Hz]:"), 0, 0)
        self._fc = QLineEdit(str(params.get("f_c", "")))
        grid.addWidget(self._fc, 0, 1)
        grid.addWidget(QLabel("-3 dB bandwidth [Hz]:"), 1, 0)
        self._bw = QLineEdit(str(params.get("B", "")))
        grid.addWidget(self._bw, 1, 1)
        grid.addWidget(QLabel("Order:"), 2, 0)
        self._order = QLineEdit(str(params.get("order", "")))
        grid.addWidget(self._order, 2, 1)
        layout.addLayout(grid)
        btn = QPushButton("OK")
        btn.clicked.connect(self._ok_bp)
        layout.addWidget(btn)

    def _char(self) -> str:
        btn = self._char_group.checkedButton()
        return btn.text() if btn else "Chebyshev1"

    def _update_ripple_state(self, *_):
        enabled = self._char() == "Chebyshev1"
        self._ripple_ent.setEnabled(enabled)
        self._ripple_lbl.setEnabled(enabled)

    def _ok_empty(self):
        self.result = {}
        self.accept()

    def _ok_cds(self):
        try:
            tau = str2number(self._tau.text())
        except Exception:
            tau = None
        if not isinstance(tau, (int, float)):
            QMessageBox.critical(self, "Input error", "τ must be a number (e.g. 1u, 100n, 1e-6).")
            return
        self.result = {"tau": tau}
        self.accept()

    def _ok_lp_hp(self):
        try:
            char   = self._char()
            f_c    = str2number(self._fc.text())
            order  = str2number(self._order.text())
            ripple = str2number(self._ripple_ent.text()) if char == "Chebyshev1" else 0
        except Exception as exc:
            QMessageBox.critical(self, "Input error", str(exc))
            return
        if not isinstance(f_c, (int, float)):
            QMessageBox.critical(self, "Input error", "f_c must be a number.")
            return
        if not isinstance(order, int):
            QMessageBox.critical(self, "Input error", "Order must be an integer.")
            return
        p = {"char": char, "f_c": f_c, "order": order}
        if char == "Chebyshev1":
            if not isinstance(ripple, (int, float)):
                QMessageBox.critical(self, "Input error", "Ripple must be a number.")
                return
            p["ripple"] = ripple
        self.result = p
        self.accept()

    def _ok_bp(self):
        try:
            char   = self._char()
            f_c    = str2number(self._fc.text())
            bw     = str2number(self._bw.text())
            order  = str2number(self._order.text())
            ripple = str2number(self._ripple_ent.text()) if char == "Chebyshev1" else 0
        except Exception as exc:
            QMessageBox.critical(self, "Input error", str(exc))
            return
        if not isinstance(f_c, (int, float)):
            QMessageBox.critical(self, "Input error", "f_c must be a number.")
            return
        if not isinstance(bw, (int, float)):
            QMessageBox.critical(self, "Input error", "Bandwidth must be a number.")
            return
        if not isinstance(order, int):
            QMessageBox.critical(self, "Input error", "Order must be an integer.")
            return
        p = {"char": char, "f_c": f_c, "B": bw, "order": order}
        if char == "Chebyshev1":
            if not isinstance(ripple, (int, float)):
                QMessageBox.critical(self, "Input error", "Ripple must be a number.")
                return
            p["ripple"] = ripple
        self.result = p
        self.accept()


# ── Add / Edit / Remove filters dialog ────────────────────────────────────────

class AddFilterWindow(QDialog):

    _TYPES = [("DINA", "din_a"), ("CDS", "cds"),
              ("Low-pass", "lp"), ("High-pass", "hp"), ("Band-pass", "bp")]

    def __init__(self, gui: "MOSDesignGUI"):
        super().__init__(gui)
        self.setWindowTitle("Add / Edit / Remove filters")
        self.gui = gui
        self._keys: list = []
        self._build()
        self._refresh()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)

        sel_row = QHBoxLayout()
        sel_row.addWidget(QLabel("Filter type:"))
        self._type_combo = QComboBox()
        self._type_combo.addItems([label for label, _ in self._TYPES])
        sel_row.addWidget(self._type_combo)
        params_btn = QPushButton("Parameters…")
        params_btn.clicked.connect(self._open_params)
        sel_row.addWidget(params_btn)
        layout.addLayout(sel_row)

        layout.addWidget(QLabel("Defined filters:"))
        self._list = QListWidget()
        self._list.setMinimumWidth(420)
        self._list.setMinimumHeight(150)
        layout.addWidget(self._list)

        btn_row = QHBoxLayout()
        edit_btn = QPushButton("Edit selected")
        edit_btn.clicked.connect(self._on_edit)
        btn_row.addWidget(edit_btn)
        rem_btn = QPushButton("Remove selected")
        rem_btn.clicked.connect(self._on_remove)
        btn_row.addWidget(rem_btn)
        btn_row.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

    def _key(self) -> str:
        return self._TYPES[self._type_combo.currentIndex()][1]

    def _selected_key(self):
        row = self._list.currentRow()
        return self._keys[row] if row >= 0 else None

    def _open_params(self):
        key = self._key()
        existing = self.gui.filters.get(key, {})
        dlg = DefineFilterWindow(self, key, existing)
        if dlg.result is not None:
            self.gui.filters[key] = dlg.result
            self._refresh()

    def _on_edit(self):
        key = self._selected_key()
        if key is None:
            QMessageBox.warning(self, "No selection", "Select a filter to edit.")
            return
        dlg = DefineFilterWindow(self, key, self.gui.filters.get(key, {}))
        if dlg.result is not None:
            self.gui.filters[key] = dlg.result
            self._refresh()

    def _on_remove(self):
        key = self._selected_key()
        if key is None:
            return
        self.gui.filters.pop(key, None)
        self._refresh()

    def _refresh(self):
        self._list.clear()
        self._keys = []
        for key, params in self.gui.filters.items():
            self._list.addItem(f"{key}: {params}")
            self._keys.append(key)


# ── CMOS process data dialog ──────────────────────────────────────────────────

class _WorkerSignals(QObject):
    """Carries results from a background worker to the main thread."""
    cmos_done    = Signal(object, object, object)                          # gui, log, err
    appdata_done = Signal(object, object, object, object, object)          # gui, prj, log, err, slicap_sch
    design_done  = Signal(object, object, object)                          # run, log, err
    design_progress = Signal(int, int, float)                             # done, total, L
    verify_done  = Signal(object, object, object)                          # gui, log, err
    exec_status  = Signal(object, object, object)                          # gui, step_name, ok
    exec_done    = Signal(object, object, object, object, object, object)  # gui, prj, log, app/process/design
    lut_done     = Signal(object, object, object, object)                  # win, lut, log, err


class CMOSProcessWindow(QDialog):

    def __init__(self, gui: "MOSDesignGUI"):
        super().__init__(gui)
        self.setWindowTitle("Edit CMOS process data")
        self.setSizeGripEnabled(False)
        self.gui = gui
        self._ini_devices: dict = {}
        self._build()
        self._prefill()

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)

        # ── Convert BSIM to EKV ────────────────────────────────────────
        convert_row = QHBoxLayout()
        self._convert_btn = QPushButton("Add / Edit model library data")
        self._convert_btn.clicked.connect(self._on_convert_bsim)
        convert_row.addWidget(self._convert_btn)
        convert_lbl = QLabel("Select library and start a BSIM to EKV fitting.")
        convert_row.addWidget(convert_lbl)
        convert_row.addStretch()
        outer.addLayout(convert_row)

        # ── Group 1: model parameters ──────────────────────────────────
        g1 = QGroupBox("Available model library data")
        g1_row = QHBoxLayout(g1)
        outer.addWidget(g1)

        def _col(label_text):
            col = QWidget()
            vb = QVBoxLayout(col)
            vb.setContentsMargins(0, 0, 0, 0)
            vb.setSpacing(2)
            vb.addWidget(QLabel(label_text))
            g1_row.addWidget(col)
            return vb

        # BSIM lib
        bsim_col = _col("BSIM lib.")
        bsim_row = QWidget()
        bsim_hl = QHBoxLayout(bsim_row)
        bsim_hl.setContentsMargins(0, 0, 0, 0)
        bsim_hl.setSpacing(4)
        self._bsim_edit = QLineEdit()
        self._bsim_edit.setMinimumWidth(180)
        bsim_hl.addWidget(self._bsim_edit)
        browse_btn = QPushButton("…")
        browse_btn.setFixedWidth(28)
        browse_btn.clicked.connect(self._browse_bsim)
        bsim_hl.addWidget(browse_btn)
        bsim_col.addWidget(bsim_row)

        # Corner – QStackedWidget switches between free entry and ini-driven combo
        corner_col = _col("Corner")
        self._corner_stack = QStackedWidget()
        self._corner_edit = QLineEdit()
        self._corner_edit.setFixedWidth(70)
        self._corner_combo = QComboBox()
        self._corner_combo.setFixedWidth(70)
        self._corner_combo.currentTextChanged.connect(self._on_corner_selected)
        self._corner_stack.addWidget(self._corner_edit)   # index 0 – free entry
        self._corner_stack.addWidget(self._corner_combo)  # index 1 – ini combo
        corner_col.addWidget(self._corner_stack)

        # Model – QStackedWidget switches between free entry and ini-driven combo
        model_col = _col("Model")
        self._model_stack = QStackedWidget()
        self._model_entry = QLineEdit()
        self._model_entry.setFixedWidth(90)
        self._model_combo = QComboBox()
        self._model_combo.setFixedWidth(90)
        self._model_combo.currentTextChanged.connect(self._on_device_selected)
        self._model_stack.addWidget(self._model_entry)   # index 0 – free entry
        self._model_stack.addWidget(self._model_combo)   # index 1 – ini combo
        model_col.addWidget(self._model_stack)

        # Channel
        channel_col = _col("Channel")
        self._channel_combo = QComboBox()
        self._channel_combo.addItems(["N", "P"])
        self._channel_combo.setFixedWidth(55)
        channel_col.addWidget(self._channel_combo)

        # Lib type
        libtype_col = _col("Lib type")
        self._lib_type_combo = QComboBox()
        self._lib_type_combo.addItems(["lib", "inc"])
        self._lib_type_combo.setFixedWidth(60)
        libtype_col.addWidget(self._lib_type_combo)

        g1_row.addStretch()

        # ── Group 2: device information ────────────────────────────────
        g2 = QGroupBox("Device information")
        g2_grid = QGridLayout(g2)
        outer.addWidget(g2)

        # (label, key, unit, sci) – sci=True → 3-digit scientific notation
        info_rows = [
            ("Minimum finger width W_f,min",   "w_min",   "[m]", True),
            ("Maximum finger width W_f,max",   "w_max",   "[m]", True),
            ("Minimum channel length L_min", "l_min",   "[m]", True),
            ("Maximum channel length L_max", "l_max",   "[m]", True),
            ("VGS min",                "vgs_min", "[V]", False),
            ("VGS max",                "vgs_max", "[V]", False),
        ]
        self._dim_edits: dict[str, QLineEdit] = {}
        self._dim_sci: dict[str, bool] = {}
        for r, (label, key, unit, sci) in enumerate(info_rows):
            g2_grid.addWidget(MathLabel(label), r, 0)
            edit = QLineEdit()
            edit.setFixedWidth(90)
            edit.setReadOnly(True)
            self._dim_edits[key] = edit
            self._dim_sci[key] = sci
            g2_grid.addWidget(edit,           r, 1)
            g2_grid.addWidget(QLabel(unit),   r, 2)

        # ── Run button ─────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        ok_btn = QPushButton("RUN")
        ok_btn.clicked.connect(self._on_ok)
        btn_row.addWidget(ok_btn)
        btn_row.addStretch()
        outer.addLayout(btn_row)

    def _on_convert_bsim(self):
        self._bsim_proc = QProcess(self)
        self._bsim_proc.finished.connect(self._convert_finished)
        self._bsim_proc.start(sys.executable, ["-m", "GUI.BSIM_to_EKV_GUI"])
        self._convert_btn.setEnabled(False)

    @Slot()
    def _convert_finished(self):
        self._convert_btn.setEnabled(True)

    def _prefill(self):
        p = self.gui._cmos_params
        self._bsim_edit.setText(p.get("bsim_lib", ""))
        self._corner_edit.setText(p.get("corner", ""))
        self._model_entry.setText(p.get("mos_model", ""))
        _set_combo(self._channel_combo,  p.get("channel",  "N"))
        _set_combo(self._lib_type_combo, p.get("lib_type", "lib"))
        self._dim_edits["w_min"].setText(_fmt_num(p.get("w_min")))
        self._dim_edits["w_max"].setText(_fmt_num(p.get("wf_max")))
        self._dim_edits["l_min"].setText(_fmt_num(p.get("l_min")))
        self._dim_edits["l_max"].setText(_fmt_num(p.get("l_max")))
        bsim = p.get("bsim_lib", "")
        if bsim:
            self._load_bsim_ini(bsim)

    def _browse_bsim(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select BSIM library file", str(_BASE_DIR / "lib" / "BSIM"))
        if path:
            path = _project_path_text(path)
            self._bsim_edit.setText(path)
            self._load_bsim_ini(path)

    def _load_bsim_ini(self, bsim_path: str):
        abs_bsim = (_BASE_DIR / bsim_path).resolve()
        ini_path = str(abs_bsim.parent.parent / (abs_bsim.stem + ".ini"))
        cp = configparser.ConfigParser()
        if not cp.read(ini_path) or "devices" not in cp:
            self._switch_to_entry_mode()
            return
        try:
            raw = {name: json.loads(val) for name, val in cp["devices"].items()}
        except (json.JSONDecodeError, ValueError):
            self._switch_to_entry_mode()
            return
        # Build nested structure: {device_name: {corner: full_data}}
        devices: dict = {}
        for data in raw.values():
            dev_name = data.get("device", "")
            corner   = data.get("corner", "")
            if dev_name:
                devices.setdefault(dev_name, {})[corner] = data
        self._ini_devices = devices
        if "main" in cp and "libtype" in cp["main"]:
            _set_combo(self._lib_type_combo, cp["main"]["libtype"].strip('"'))
        device_names = list(devices.keys())
        self._model_combo.blockSignals(True)
        self._model_combo.clear()
        self._model_combo.addItems(device_names)
        current = self._model_entry.text()
        if current in devices:
            self._model_combo.setCurrentText(current)
        self._model_combo.blockSignals(False)
        self._switch_to_combo_mode()
        self._on_device_selected(self._model_combo.currentText())

    def _switch_to_entry_mode(self):
        # No process ini for the selected BSIM lib: leave the fields blank and
        # offer no selectable options (the user must first generate an ini via
        # "Add / Edit model library data").
        self._ini_devices = {}
        self._model_stack.setCurrentIndex(0)
        self._corner_stack.setCurrentIndex(0)
        self._corner_edit.clear()
        self._corner_edit.setEnabled(False)
        self._model_entry.clear()
        self._model_entry.setEnabled(False)
        for combo in (self._channel_combo, self._lib_type_combo):
            combo.blockSignals(True)
            combo.setCurrentIndex(-1)        # blank, keep items for combo mode
            combo.blockSignals(False)
            combo.setEnabled(False)
        # No library data: blank the device-information fields.
        for edit in self._dim_edits.values():
            edit.clear()

    def _switch_to_combo_mode(self):
        self._model_stack.setCurrentIndex(1)
        self._corner_stack.setCurrentIndex(1)
        self._channel_combo.setEnabled(False)
        self._lib_type_combo.setEnabled(False)

    def _on_device_selected(self, device_name: str):
        corners = list(self._ini_devices.get(device_name, {}).keys())
        self._corner_combo.blockSignals(True)
        self._corner_combo.clear()
        self._corner_combo.addItems(corners)
        saved = self._corner_edit.text()
        if saved in corners:
            self._corner_combo.setCurrentText(saved)
        self._corner_combo.blockSignals(False)
        self._on_corner_selected(self._corner_combo.currentText())

    def _on_corner_selected(self, corner: str):
        device_name = self._model_combo.currentText()
        dev = self._ini_devices.get(device_name, {}).get(corner, {})
        if "device" in dev:
            self._model_entry.setText(dev["device"])
        if "channel" in dev:
            _set_combo(self._channel_combo, dev["channel"])
        # Dimensions in 3-digit scientific notation; VGS in plain notation.
        # ini keys are lower-case for W/L and capitalised for VGS.
        ini_keys = {
            "w_min": "w_min", "w_max": "w_max",
            "l_min": "l_min", "l_max": "l_max",
            "vgs_min": "Vgs_min", "vgs_max": "Vgs_max",
        }
        for ui_key, edit in self._dim_edits.items():
            value = dev.get(ini_keys[ui_key], "")
            fmt = _fmt_num if self._dim_sci[ui_key] else _fmt_plain
            edit.setText(fmt(value))

    def _collect_params(self) -> dict:
        bsim  = self._bsim_edit.text().strip().replace("\\", "/")
        corner = (self._corner_combo.currentText()
                  if self._corner_stack.currentIndex() == 1
                  else self._corner_edit.text()).strip()
        model  = self._model_entry.text().strip()
        if not bsim:
            raise ValueError("BSIM lib. path is empty.")
        if not model:
            raise ValueError("Model is empty.")
        try:
            w_min  = str2number(self._dim_edits["w_min"].text())
            wf_max = str2number(self._dim_edits["w_max"].text())
            l_min  = str2number(self._dim_edits["l_min"].text())
            l_max  = str2number(self._dim_edits["l_max"].text())
        except Exception as exc:
            raise ValueError(f"Numeric field: {exc}") from exc
        if not all(isinstance(v, (int, float)) for v in (w_min, wf_max, l_min, l_max)):
            raise ValueError("Dimension fields must be numbers.")
        def _opt_num(text):
            try:
                v = str2number(text)
            except Exception:
                return None
            return v if isinstance(v, (int, float)) else None
        return dict(bsim_lib=bsim, corner=corner, mos_model=model,
                    channel=self._channel_combo.currentText(),
                    lib_type=self._lib_type_combo.currentText(),
                    w_min=w_min, wf_max=wf_max, l_min=l_min, l_max=l_max,
                    vgs_min=_opt_num(self._dim_edits["vgs_min"].text()),
                    vgs_max=_opt_num(self._dim_edits["vgs_max"].text()))

    def _on_ok(self):
        try:
            params = self._collect_params()
        except ValueError as exc:
            QMessageBox.critical(self, "Input error", str(exc))
            return
        self.gui._cmos_params = params
        self.gui._design_run = None
        self.gui._verify_strategy_label = ''
        self.gui._summary_length = None
        self.gui._summary_context = None
        self.gui._cmos_btn.setEnabled(False)
        self.gui._design_space_btn.setEnabled(False)
        self.gui._cmos_status_lbl.setStyleSheet("color: blue")
        self.gui._cmos_status_lbl.setText("Running…")
        gui = self.gui
        self.accept()
        _pre_thread_cleanup()
        signals = _WorkerSignals()
        gui._worker_sigs = signals
        signals.cmos_done.connect(CMOSProcessWindow._bg_done)
        threading.Thread(target=CMOSProcessWindow._bg_worker,
                         args=(gui, signals), kwargs=params, daemon=True).start()

    @staticmethod
    def _bg_worker(gui, signals: _WorkerSignals, **params):
        buf = io.StringIO()
        err = None
        try:
            with redirect_stdout(buf):
                gui.prj.select_mos_process(**params)
        except Exception:
            err = traceback.format_exc()
        signals.cmos_done.emit(gui, buf.getvalue(), err)

    @staticmethod
    def _bg_done(gui, log_text: str, err):
        gui._worker_sigs = None
        gui._cmos_btn.setEnabled(True)
        if log_text:
            gui._log_append(log_text)
        if err:
            color, text = "red", "Failed"
            gui._log_append("\n" + err)
            gui._show_exception_popup()
        elif gui.prj.status["process"] is True:
            color, text = "green", "OK"
            for lbl in (gui._design_status_lbl, gui._verify_status_lbl,
                        gui._plot_status_lbl):
                lbl.setText("")
                lbl.setStyleSheet("")
            gui._show_cmos_results(gui.prj)
            gui._update_q1_summary()
        else:
            color, text = "red", "Failed"
            gui._show_error_popup(gui.prj)
        gui._cmos_status_lbl.setStyleSheet(f"color: {color}")
        gui._cmos_status_lbl.setText(text)
        gui._design_space_btn.setEnabled(color == "green")


# ── Application data dialog ───────────────────────────────────────────────────

class ApplicationDataWindow(QDialog):

    def __init__(self, gui: "MOSDesignGUI"):
        super().__init__(gui)
        self.gui = gui
        self.setWindowTitle("Edit application data")
        self._build()
        self._prefill()
        self.finished.connect(self._restore_schematic_preview)
        self.finished.connect(self._release_configuration)
        self._preview_schematic()
        if self.gui._circuit_panel.report is not None:
            self._update_budget_units(self.gui._circuit_panel.detector_units())
        self._show_configuration(bool(self.gui._circuit_panel.source))
        self.exec()

    def _build(self):
        self._outer_layout = QHBoxLayout(self)
        self._outer_layout.setContentsMargins(12, 12, 12, 12)
        self._inputs = QWidget()
        layout = QVBoxLayout(self._inputs)
        layout.setContentsMargins(0, 0, 0, 0)
        self._outer_layout.addWidget(self._inputs, 3)

        sch_box = QGroupBox("Schematic")
        sch_row = QGridLayout(sch_box)
        self._slicap_edit = QLineEdit()
        sch_row.addWidget(self._slicap_edit, 0, 0, 1, 3)
        browse_btn = QPushButton("Load schematic…")
        browse_btn.clicked.connect(self._browse_schematic)
        sch_row.addWidget(browse_btn, 1, 0)
        self._create_schematic_btn = QPushButton('Create schematic…')
        self._create_schematic_btn.clicked.connect(self._create_schematic)
        self._edit_schematic_btn = QPushButton('Edit schematic…')
        self._edit_schematic_btn.clicked.connect(self._edit_schematic)
        sch_row.addWidget(self._create_schematic_btn, 1, 1)
        sch_row.addWidget(self._edit_schematic_btn, 1, 2)
        self._slicap_edit.textChanged.connect(self._update_schematic_actions)
        self._slicap_edit.editingFinished.connect(self._preview_schematic)
        layout.addWidget(sch_box)

        flt_box = QGroupBox("Noise weighting filters")
        flt_row = QHBoxLayout(flt_box)
        flt_btn = QPushButton("Add / Edit / Remove filters…")
        flt_btn.clicked.connect(self._open_filter_window)
        flt_row.addWidget(flt_btn)
        self._filter_summary = QLabel("(none)")
        self._filter_summary.setStyleSheet("color: gray")
        flt_row.addWidget(self._filter_summary)
        flt_row.addStretch()
        layout.addWidget(flt_box)

        prm_box = QGroupBox("Analysis parameters")
        prm_grid = QGridLayout(prm_box)
        self._fmin_edit   = QLineEdit()
        self._fmax_edit   = QLineEdit()
        self._pts_edit    = QLineEdit()
        self._rms_edit    = QLineEdit()
        self._r_edit      = QLineEdit()
        self._temperature_edit = QLineEdit()
        self._temperature_edit.setToolTip(wrapped_tooltip(
            'Common circuit temperature in K; enter a positive finite value.\n'
            'Used by SLiCAP and BSIM verification (including operating points).\n'
            'Overrides T for analysis without rewriting the schematic.\n'
            'EKV accuracy away from its fitting temperature is not guaranteed.'))
        self._input_combo = MathComboBox()
        self._input_combo.addItem("Single input device (N_in=1)", 1)
        self._input_combo.addItem("Differential pair (N_in=2)", 2)
        self._input_combo.setToolTip(wrapped_tooltip("N_in=2 uses two input devices.\nReported Ids, W, L and area "
                                     "are per device; current and area ceilings apply to the entire input stage."))
        self._r_edit.setToolTip(wrapped_tooltip("Allowed range: 0 < r <= 1.\nAllocate fraction r of the remaining output-noise variance to the input stage "
                               "after subtracting the amplifier-concept variance."))
        self._rms_lbl     = QLabel(_MAX_RMS_LABEL)
        for edit in (self._fmin_edit, self._fmax_edit, self._rms_edit):
            edit.setMinimumWidth(90)
        for c, (lbl, w) in enumerate([("f_min [Hz]",    self._fmin_edit),
                                       ("f_max [Hz]",    self._fmax_edit),
                                       ("pts/dec (≥50)", self._pts_edit)]):
            prm_grid.addWidget(MathLabel(lbl), 0, c * 2)
            prm_grid.addWidget(w,           0, c * 2 + 1)
        prm_grid.addWidget(self._rms_lbl,    1, 0)
        prm_grid.addWidget(self._rms_edit,   1, 1)
        prm_grid.addWidget(MathLabel('Noise temperature T [K]'), 1, 2)
        prm_grid.addWidget(self._temperature_edit, 1, 3)
        prm_grid.addWidget(MathLabel("Noise power allocation r"), 2, 0)
        prm_grid.addWidget(self._r_edit, 2, 1)
        prm_grid.addWidget(MathLabel("Input stage N_in"), 2, 2)
        prm_grid.addWidget(self._input_combo, 2, 3, 1, 3)
        layout.addWidget(prm_box)

        budgets = QGroupBox("Optional total input-stage resource upper bounds")
        budget_row = QGridLayout(budgets)
        self._imax_edit = QLineEdit()
        self._amax_edit = QLineEdit()
        self._imax_edit.setPlaceholderText("No current limit")
        self._amax_edit.setPlaceholderText("No area limit")
        budget_row.addWidget(MathLabel("I_spec [A]"), 0, 0)
        budget_row.addWidget(self._imax_edit, 0, 1)
        budget_row.addWidget(MathLabel("A_spec = N_in W L [m^2]"), 0, 2)
        budget_row.addWidget(self._amax_edit, 0, 3)
        layout.addWidget(budgets)

        btn_row = QHBoxLayout()
        ok_btn = QPushButton("RUN")
        ok_btn.clicked.connect(self._on_ok)
        btn_row.addWidget(ok_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)
        self._configuration_host = QWidget()
        right = QVBoxLayout(self._configuration_host)
        right.setContentsMargins(0, 0, 0, 0)
        right.addWidget(self.gui._circuit_panel)
        self._outer_layout.addWidget(self._configuration_host, 2)
        self.gui._circuit_panel.visibility_changed.connect(self._show_configuration)
        self.gui._circuit_panel.detector_units_changed.connect(self._update_budget_units)

    def _update_budget_units(self, units):
        self._rms_lbl.setText(f'{_MAX_RMS_LABEL} [{units}]' if units else _MAX_RMS_LABEL)
        self._rms_lbl.setToolTip(wrapped_tooltip(
            'Output-noise RMS units follow the selected detector: V for voltage, A for current.\n'
            'Changing detector type does not convert the numeric budget; enter the intended value.'))

    def _show_configuration(self, loaded):
        self._configuration_host.setVisible(loaded)
        self.gui._circuit_panel.setVisible(loaded)
        screen = self.screen().availableGeometry()
        target = self.sizeHint()
        self.resize(min(target.width(), screen.width()-40), min(max(target.height(), 560), screen.height()-60))

    def _release_configuration(self, *_):
        self.gui._circuit_panel.visibility_changed.disconnect(self._show_configuration)
        self.gui._circuit_panel.detector_units_changed.disconnect(self._update_budget_units)
        self._configuration_host.layout().removeWidget(self.gui._circuit_panel)
        self.gui._circuit_panel.setParent(self.gui)
        self.gui._circuit_panel.hide()

    def _browse_schematic(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select SLiCAP schematic", str(picker_directory(_BASE_DIR, 'schematic_dir')),
            "SLiCAP Schematic (*.slicap_sch);;All files (*.*)")
        if path:
            self._slicap_edit.setText(_project_path_text(path))
            self._preview_schematic()

    def _update_schematic_actions(self):
        path = Path(self._slicap_edit.text())
        self._edit_schematic_btn.setEnabled(bool(self._slicap_edit.text()) and
            (_BASE_DIR/path).is_file() and path.suffix.lower() == '.slicap_sch')

    def _preview_schematic(self):
        self.gui._set_schematic_source(self._slicap_edit.text())

    def _create_schematic(self):
        path, _ = QFileDialog.getSaveFileName(self, 'Create SLiCAP schematic',
            str(picker_directory(_BASE_DIR, 'schematic_dir') / 'new_design.slicap_sch'), 'SLiCAP schematic (*.slicap_sch)')
        if not path:
            return
        target = Path(path)
        if target.suffix.lower() != '.slicap_sch':
            target = target.with_suffix('.slicap_sch')
            if target.exists() and QMessageBox.question(self, 'Replace schematic?',
                    f'Replace {target.name}?', QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No) != QMessageBox.Yes:
                return
        try:
            create_schematic(target)
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, 'Create schematic failed', str(exc))
            return
        self._slicap_edit.setText(_project_path_text(target))
        self._preview_schematic()
        self._edit_schematic()

    def _edit_schematic(self):
        path = (_BASE_DIR/self._slicap_edit.text()).resolve()
        if path.is_file():
            self._preview_schematic()
            self.gui._circuit_panel.launch_editor(path)

    def _restore_schematic_preview(self, result):
        if result != QDialog.Accepted:
            self.gui._set_schematic_source(self.gui._app_params.get('slicap_sch', ''))

    def _open_filter_window(self):
        AddFilterWindow(self.gui).exec()
        self._filter_summary.setText(
            ", ".join(self.gui.filters) if self.gui.filters else "(none)")

    def _prefill(self):
        p = self.gui._app_params
        self._slicap_edit.setText(p.get("slicap_sch", ""))
        self._fmin_edit.setText(_fmt_num(p.get("f_min")))
        self._fmax_edit.setText(_fmt_num(p.get("f_max")))
        self._pts_edit.setText(str(p.get("points", 50)))
        self._rms_edit.setText(_fmt_num(p.get("rms_noise")))
        self._r_edit.setText(_fmt_plain(p.get("r", 1.0)))
        self._temperature_edit.setText(_fmt_plain(p.get('temperature', 300.0)))
        self._input_combo.setCurrentIndex(self._input_combo.findData(p.get("n_in", 1)))
        self._update_schematic_actions()
        self._imax_edit.setText(_fmt_num(p.get("i_max")))
        self._amax_edit.setText(_fmt_num(p.get("a_max")))
        self._filter_summary.setText(
            ", ".join(self.gui.filters) if self.gui.filters else "(none)")
        units = p.get("units")
        if units:
            self._rms_lbl.setText(f"{_MAX_RMS_LABEL} [{units}]")

    def _collect_params(self) -> dict:
        slicap_sch = self._slicap_edit.text().strip()
        if not slicap_sch:
            raise ValueError("No schematic selected.")
        slicap_path = Path(slicap_sch)
        if not slicap_path.is_absolute():
            slicap_path = _BASE_DIR / slicap_path
        if not slicap_path.is_file():
            raise ValueError(f"File not found:\n{slicap_sch}")
        slicap_sch = _project_path_text(slicap_path)
        try:
            fmin   = str2number(self._fmin_edit.text())
            fmax   = str2number(self._fmax_edit.text())
            points = str2number(self._pts_edit.text())
            rms    = str2number(self._rms_edit.text())
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        if not all(isinstance(v, (int, float)) for v in (fmin, fmax, rms)):
            raise ValueError("f_min, f_max, and RMS noise must be numbers.")
        if not isinstance(points, int):
            raise ValueError("pts/dec must be an integer.")
        nullor = self.gui._circuit_panel.nullor.currentData() or ''
        if not nullor:
            raise ValueError("Select the target nullor in Schematic configurations.")
        n_in = self._input_combo.currentData()
        if n_in not in (1, 2):
            raise ValueError("Select a single input device or a matched differential pair.")
        return dict(slicap_sch=slicap_sch, filters=self.gui.filters,
                    f_min=fmin, f_max=fmax, points=points,
                    temperature=validate_temperature(str2number(self._temperature_edit.text())),
                    rms_noise=rms, nullor=nullor, r=_noise_allocation(self._r_edit.text()), n_in=n_in,
                    i_max=_optional_budget(self._imax_edit.text(), "Current ceiling"),
                    a_max=_optional_budget(self._amax_edit.text(), "Area ceiling"))

    def _on_ok(self):
        path = self._slicap_edit.text().strip()
        if path and (_BASE_DIR/path).is_file():
            self.gui._check_schematic(path, self._run_checked, parent=self)
        else:
            self._run_checked()

    def _run_checked(self):
        try:
            params = self._collect_params()
        except ValueError as exc:
            QMessageBox.critical(self, "Input error", str(exc))
            return
        self.gui._app_params.update({k: v for k, v in params.items() if k != "filters"})
        units = self.gui._circuit_panel.detector_units()
        if units:
            self.gui._app_params['units'] = units
        self.gui._prepare_analysis_source()
        self._preview_schematic()
        self.gui._design_run = None
        self.gui._verify_strategy_label = ''
        self.gui._summary_length = None
        self.gui._summary_context = None
        self.gui._appdata_btn.setEnabled(False)
        self.gui._status_lbl.setStyleSheet("color: blue")
        self.gui._status_lbl.setText("Running…")
        self.gui._log_set("")
        gui = self.gui
        self.accept()
        _pre_thread_cleanup()
        sigs = _WorkerSignals()
        gui._worker_sigs = sigs
        sigs.appdata_done.connect(ApplicationDataWindow._bg_done)
        threading.Thread(target=ApplicationDataWindow._bg_worker,
                         args=(gui, sigs), kwargs=params, daemon=True).start()

    @staticmethod
    def _bg_worker(gui, sigs, **kwargs):
        buf = io.StringIO()
        prj = err = None
        old_cwd = os.getcwd()
        try:
            with redirect_stdout(buf):
                os.chdir(_BASE_DIR)
                sl.initProject("MOS design", report_dirs=False)
                prj = MOSdesignProject(**kwargs)
        except Exception:
            err = traceback.format_exc()
        finally:
            os.chdir(old_cwd)
        sigs.appdata_done.emit(gui, prj, buf.getvalue(), err, kwargs["slicap_sch"])

    @staticmethod
    def _bg_done(gui, prj, log_text, err, slicap_sch):
        gui._worker_sigs = None
        gui._appdata_btn.setEnabled(True)
        gui._log_set(log_text)
        if err:
            gui._status_lbl.setStyleSheet("color: red")
            gui._status_lbl.setText("Failed")
            gui._log_append("\n" + err)
            gui._show_exception_popup()
            return
        gui.prj = prj
        if gui._reject_changed_schematic():
            return
        # The constructor reports a too-low noise budget (and other concept
        # errors) via status["application"] rather than by raising, so the
        # success path must consult it explicitly.
        if not (getattr(prj, "status", None) or {}).get("application"):
            gui._status_lbl.setStyleSheet("color: red")
            gui._status_lbl.setText("Failed")
            for lbl in (gui._cmos_status_lbl, gui._design_status_lbl,
                        gui._verify_status_lbl, gui._plot_status_lbl):
                lbl.setText("")
                lbl.setStyleSheet("")
            gui._show_error_popup(prj)
            return
        gui._status_lbl.setStyleSheet("color: green")
        gui._status_lbl.setText("OK")
        for lbl in (gui._cmos_status_lbl, gui._design_status_lbl,
                    gui._verify_status_lbl, gui._plot_status_lbl):
            lbl.setText("")
            lbl.setStyleSheet("")
        units = getattr(prj, "units", None)
        if units:
            gui._app_params["units"] = units
        gui._show_results(prj)
        gui._update_q1_summary()
        gui._set_schematic_source(slicap_sch)


# ── Design CS stage dialog ─────────────────────────────────────────────────────

class DesignCSWindow(QDialog):

    def __init__(self, gui: "MOSDesignGUI"):
        super().__init__(gui)
        self.gui = gui
        self._running = False
        self.setWindowTitle("Algorithmic automation set-up")
        self._build()
        self._prefill()
        self.exec()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)

        self._settings_box = QGroupBox('Design settings')
        grid = QGridLayout(self._settings_box)
        self._lspec_edit = _ScientificValueEdit()
        grid.addWidget(MathLabel('Fixed L [m]'), 0, 0)
        grid.addWidget(self._lspec_edit, 0, 1)
        self._scan_check = QCheckBox('Enable L scan')
        grid.addWidget(self._scan_check, 1, 0, 1, 2)
        self._scan_start_edit, self._scan_stop_edit = _ScientificValueEdit(), _ScientificValueEdit()
        self._scan_points_edit = QLineEdit()
        self._scan_spacing_combo = QComboBox()
        self._scan_spacing_combo.addItem('Linear', 'linear')
        self._scan_spacing_combo.addItem('Logarithmic', 'log')
        for row, (label, widget) in enumerate((('Scan start [m]', self._scan_start_edit),
                ('Scan stop [m]', self._scan_stop_edit), ('Number of L points', self._scan_points_edit),
                ('Sampling', self._scan_spacing_combo)), start=2):
            grid.addWidget(QLabel(label), row, 0)
            grid.addWidget(widget, row, 1)
        prj = self.gui.prj
        hint2 = MathLabel(f"{_fmt_num(prj.l_min)} <= L <= {_fmt_num(prj.l_max)} m")
        hint2.setStyleSheet("color: gray")
        grid.addWidget(hint2, 6, 0, 1, 2)
        self._fitting_range_btn = QPushButton('Set L range from fitting')
        self._fitting_range_btn.setEnabled(bool(self.gui._fitting_geometry()))
        self._fitting_range_btn.setToolTip('Copy the selected library\'s fitted L limits to Scan start and Scan stop.')
        self._fitting_range_btn.clicked.connect(self._set_fitting_range)
        grid.addWidget(self._fitting_range_btn, 7, 0, 1, 2)
        layout.addWidget(self._settings_box)
        self._scan_check.toggled.connect(self._toggle_scan)
        btn_row = QHBoxLayout()
        self._run_btn = QPushButton("RUN")
        self._run_btn.clicked.connect(self._on_ok)
        btn_row.addWidget(self._run_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)
        self._progress_label = MathLabel('')
        self._progress_label.setMinimumHeight(self._progress_label.fontMetrics().height())
        self._progress = QProgressBar()
        self._progress.setValue(0)
        policy = self._progress.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self._progress.setSizePolicy(policy)
        self._progress.hide()
        layout.addWidget(self._progress_label)
        layout.addWidget(self._progress)
        self.setAutoFillBackground(True)

    def _set_fitting_range(self):
        bounds = self.gui._fitting_geometry()
        if bounds:
            self._scan_start_edit.set_value(bounds['l_min'])
            self._scan_stop_edit.set_value(bounds['l_max'])

    def _toggle_scan(self, enabled):
        self._lspec_edit.setEnabled(not enabled)
        for widget in (self._scan_start_edit, self._scan_stop_edit,
                       self._scan_points_edit, self._scan_spacing_combo):
            widget.setEnabled(enabled)

    def _prefill(self):
        p = self.gui._design_params
        prj = self.gui.prj
        self._lspec_edit.set_value(p.get('l_spec', prj.l_spec))
        self._scan_start_edit.set_value(p.get('scan_start', prj.l_min))
        self._scan_stop_edit.set_value(p.get('scan_stop', prj.l_max))
        self._scan_points_edit.setText(str(p.get('scan_points', 11)))
        self._scan_spacing_combo.setCurrentIndex(self._scan_spacing_combo.findData(p.get('scan_spacing', 'log')))
        self._scan_check.setChecked(scan_enabled(p))
        self._toggle_scan(self._scan_check.isChecked())

    def _collect_params(self) -> dict:
        settings = dict(scan_enabled=self._scan_check.isChecked())
        if settings['scan_enabled']:
            settings.update(scan_start=self._scan_start_edit.value(), scan_stop=self._scan_stop_edit.value(),
                scan_points=str2number(self._scan_points_edit.text()), scan_spacing=self._scan_spacing_combo.currentData())
        else:
            settings['l_spec'] = self._lspec_edit.value()
        length_plan(settings, self.gui.prj.l_min, self.gui.prj.l_max)
        return settings

    def _on_ok(self):
        if self._running:
            return
        try:
            params = self._collect_params()
        except ValueError as exc:
            QMessageBox.critical(self, "Input error", str(exc))
            return
        if not self.gui._confirm_run_summary(length=params.get('l_spec'), design_params=params):
            return
        self.gui._design_params = params
        self.gui._design_btn.setEnabled(False)
        self.gui._design_status_lbl.setStyleSheet("color: blue")
        self.gui._design_status_lbl.setText("Running…")
        gui = self.gui
        self._run_context = gui._result_context()
        self._running = True
        self._settings_box.setEnabled(False)
        self._run_btn.setEnabled(False)
        self._progress.setRange(0, len(length_plan(params, gui.prj.l_min, gui.prj.l_max)))
        self._progress.setValue(0)
        self._progress.setFormat('%v / %m (%p%)')
        self._progress_label.setText('Preparing design...')
        self._progress.show()
        self.layout().activate()
        self.repaint()
        _pre_thread_cleanup()
        sigs = _WorkerSignals()
        gui._worker_sigs = sigs
        sigs.design_done.connect(self._bg_done)
        sigs.design_progress.connect(self._on_progress)
        threading.Thread(target=DesignCSWindow._bg_worker,
                         args=(gui, sigs), kwargs=params, daemon=True).start()

    @staticmethod
    def _bg_worker(gui, sigs, **params):
        buf = io.StringIO()
        err, run = None, None
        try:
            with redirect_stdout(buf):
                run = run_length_design(gui.prj, params, sigs.design_progress.emit)
        except Exception:
            err = traceback.format_exc()
        sigs.design_done.emit(run, buf.getvalue(), err)

    def _on_progress(self, done, total, length):
        self._progress.setRange(0, total)
        self._progress.setValue(done)
        self._progress_label.setText(f'L = {_fmt_num(length)} m ({done}/{total})')

    def _bg_done(self, run, log_text, err):
        gui = self.gui
        self._running = False
        gui._worker_sigs = None
        gui._design_btn.setEnabled(True)
        if log_text:
            gui._log_append(log_text)
        if gui._result_context() != self._run_context:
            err = 'The model or process changed during the design. Reopen the design settings.'
        if err:
            gui._design_status_lbl.setStyleSheet('color: red')
            gui._design_status_lbl.setText('Failed')
            gui._log_append("\n" + err)
            self._settings_box.setEnabled(True)
            self._run_btn.setEnabled(True)
            QMessageBox.critical(self, 'Design failed', 'Could not complete the design. See logs for details.')
            return
        gui._accept_design_run(run)
        ok = run['has_results'] and not run['errors']
        gui._design_status_lbl.setStyleSheet('color: green' if ok else 'color: red')
        gui._design_status_lbl.setText('OK' if ok else 'Failed')
        self._progress.setValue(self._progress.maximum())
        self.accept()

    def reject(self):
        if not self._running:
            super().reject()

    def closeEvent(self, event):
        if self._running:
            event.ignore()
        else:
            super().closeEvent(event)


# ── Verify design dialog ───────────────────────────────────────────────────────

class VerifyDesignWindow(QDialog):

    def __init__(self, gui: "MOSDesignGUI", *, selected_row=None):
        super().__init__(gui)
        self.gui = gui
        self._context = gui._result_context()
        self._params = {}
        self._selected_row = None
        self._minimum_fingers = 1
        self._w_total = None
        self._candidates = gui._verification_candidates()
        selection = 0
        if selected_row is not None:
            selected_row = deepcopy(selected_row)
            selected_row['strategy_label'] = _strategy_tag(selected_row.get('strategy_label', 'Selected design'))
            for index, (_, row) in enumerate(self._candidates, 1):
                if (row['strategy_label'] == selected_row['strategy_label'] and
                        row.get('verification_source') == selected_row.get('verification_source') and
                        all(row.get(key) == selected_row.get(key) for key in ('w', 'l', 'id'))):
                    selection = index
                    break
            if not selection:
                self._candidates.append((selected_row['strategy_label'] + ' [Selected result]', selected_row))
                selection = len(self._candidates)
        self.setWindowTitle("Select and verify design")
        self.setMinimumWidth(640)
        self._build()
        self._strategy_combo.setCurrentIndex(selection)
        self.exec()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.addWidget(QLabel('Strategy'))
        self._strategy_combo = QComboBox()
        self._strategy_combo.addItem('Select a strategy', None)
        for label, row in self._candidates:
            self._strategy_combo.addItem(label, row)
        self._strategy_combo.setEnabled(bool(self._candidates))
        layout.addWidget(self._strategy_combo)
        self._notice = QLabel('Select a strategy to display its computed parameters.' if self._candidates else
                             'No computed strategy result. Run Algorithmic automation set-up or LUT design space first.')
        self._notice.setWordWrap(True)
        layout.addWidget(self._notice)
        self._details = QWidget()
        details = QVBoxLayout(self._details)
        details.setContentsMargins(0, 0, 0, 0)
        details.setAlignment(Qt.AlignTop)
        self._details_scroll = QScrollArea()
        self._details_scroll.setWidgetResizable(True)
        self._details_scroll.setFrameShape(QFrame.NoFrame)
        self._details_scroll.setWidget(self._details)
        screen = QApplication.primaryScreen()
        height = screen.availableGeometry().height() if screen is not None else 900
        layout.addWidget(self._details_scroll)
        prj = self.gui.prj
        fields = [
            ("W_f", "[m]", "_w_edit", f"{_fmt_num(prj.w_min, '?')} ≤ W_f ≤ {_fmt_num(prj.wf_max, '?')} [m]"),
            ("M",   "",    "_m_edit",   "Number of fingers"),
            ("L",   "[m]", "_l_edit",   f"{_fmt_num(prj.l_min, '?')} ≤ L ≤ {_fmt_num(prj.l_max, '?')} [m]"),
            ("Ids", "[A]", "_id_edit",  "Per-device DC drain-current magnitude"),
            ("Vds", "[V]", "_vds_edit", "DC drain-source bias magnitude"),
            ("Vsb", "[V]", "_vsb_edit", "DC source-bulk bias magnitude"),
        ]
        grid = QGridLayout()
        self._w_label    = None
        self._m_hint_lbl = None
        for r, (label, unit, attr, hint) in enumerate(fields):
            lbl = MathLabel(label)
            grid.addWidget(lbl, r, 0)
            edit = (_ScientificValueEdit() if attr in ('_w_edit', '_l_edit', '_id_edit')
                    else QLineEdit())
            edit.setFixedWidth(160)
            edit.setReadOnly(attr in ('_w_edit', '_l_edit', '_id_edit'))
            edit.setEnabled(attr not in ('_w_edit', '_l_edit', '_id_edit'))
            setattr(self, attr, edit)
            grid.addWidget(edit, r, 1)
            if unit:
                grid.addWidget(QLabel(unit), r, 2)
            hint_lbl = MathLabel(hint)
            hint_lbl.setStyleSheet("color: gray")
            grid.addWidget(hint_lbl, r, 3)
            if attr == "_w_edit":
                self._w_label = lbl
            if attr == "_m_edit":
                self._m_hint_lbl = hint_lbl

        self._m_edit.textChanged.connect(self._on_m_changed)
        details.addLayout(grid)

        self._fitting_bias_check = QCheckBox('Use VDS and VSB from fitting')
        bias = self.gui._fitting_bias()
        self._fitting_bias_check.setEnabled(bool(bias))
        self._fitting_bias_check.setToolTip(wrapped_tooltip(
            'Use the selected library\'s fitting bias and lock VDS/VSB.\nUncheck to restore manual values.' if bias else
            'No supported fitting bias record is available for the selected library, device and corner.'))
        self._fitting_bias_check.toggled.connect(self._toggle_fitting_bias)
        self._manual_bias = None

        self._allow_repartition_check = QCheckBox("Automatically adapt M")
        self._allow_repartition_check.setToolTip(
            "Automatically adjust M to help the BSIM operating point converge.")
        self._allow_repartition_check.toggled.connect(self._toggle_auto_m)
        options = QHBoxLayout()
        options.addWidget(self._allow_repartition_check)
        options.addWidget(self._fitting_bias_check)
        options.addStretch()
        details.addLayout(options)
        self._details_scroll.setMinimumHeight(min(self._details.sizeHint().height()+8, max(260, height-220)))

        btn_row = QHBoxLayout()
        self._run_btn = QPushButton("RUN")
        self._run_btn.setEnabled(False)
        self._run_btn.clicked.connect(self._on_ok)
        btn_row.addWidget(self._run_btn)
        cancel = QPushButton('Cancel')
        cancel.clicked.connect(self.reject)
        btn_row.addWidget(cancel)
        btn_row.addStretch()
        layout.addLayout(btn_row)
        self._details_scroll.hide()
        self._strategy_combo.currentIndexChanged.connect(self._select_strategy)

    def _select_strategy(self, index):
        row = self._strategy_combo.itemData(index)
        self._selected_row = deepcopy(row)
        self._details_scroll.setVisible(row is not None)
        self._run_btn.setEnabled(row is not None)
        if row is None:
            self._params = {}
            self.adjustSize()
            return
        if self.gui._result_context() != self._context:
            self._run_btn.setEnabled(False)
            self._notice.setText('The model or process changed. Reopen this window.')
            return
        try:
            self._w_total = float(row['w'])
            width, fingers = self.gui.prj.w2wfm(self._w_total)
            self._minimum_fingers = fingers
            self._params = dict(w=width, m=fingers, l=float(row['l']), id=float(row['id']),
                vds=self.gui._verify_params.get('vds', ''), vsb=self.gui._verify_params.get('vsb', ''),
                allow_repartition=self.gui._verify_params.get('allow_repartition', True))
            self._prefill()
            self._notice.setText('')
        except (KeyError, TypeError, ValueError) as exc:
            self._run_btn.setEnabled(False)
            self._notice.setText(f'Cannot use this result: {exc}')
        self.adjustSize()

    def _prefill(self):
        p = self._params
        precise = lambda number: '' if number in (None, '') else f'{float(number):.15g}'
        self._w_edit.set_value(p.get("w"))
        self._l_edit.set_value(p.get("l"))
        self._m_edit.setText(str(p.get("m",   "")))
        self._id_edit.set_value(p.get("id"))
        self._vds_edit.setText(precise(p.get("vds")))
        self._vsb_edit.setText(precise(p.get("vsb")))
        self._manual_bias = (self._vds_edit.text(), self._vsb_edit.text())
        self._sync_fitting_bias()
        self._allow_repartition_check.setChecked(bool(p.get("allow_repartition", True)))
        self._toggle_auto_m(self._allow_repartition_check.isChecked())
        for edit in (self._w_edit, self._l_edit, self._id_edit):
            edit.setCursorPosition(0)
        if self._w_total is not None:
            m_max = int(self._w_total / float(self.gui.prj.w_min))
            self._m_hint_lbl.setText(
                f"Integer, {self._minimum_fingers} ≤ M ≤ {m_max}  (W_f = {_fmt_num(self._w_total)} / M)")

    def _toggle_fitting_bias(self, enabled):
        if enabled:
            self._manual_bias = (self._vds_edit.text(), self._vsb_edit.text())
        self._sync_fitting_bias()

    def _sync_fitting_bias(self):
        enabled = self._fitting_bias_check.isChecked()
        bias = self.gui._fitting_bias() if enabled else None
        if enabled and not bias:
            self._fitting_bias_check.setChecked(False)
            self._fitting_bias_check.setEnabled(False)
            return
        if enabled:
            self._vds_edit.setText(f"{bias['vds']:.15g}")
            self._vsb_edit.setText(f"{bias['vsb']:.15g}")
        elif self._manual_bias is not None:
            self._vds_edit.setText(self._manual_bias[0])
            self._vsb_edit.setText(self._manual_bias[1])
        self._vds_edit.setEnabled(not enabled)
        self._vsb_edit.setEnabled(not enabled)

    def _toggle_auto_m(self, enabled):
        self._m_edit.setEnabled(not enabled)
        if enabled and self._w_total is not None:
            _, fingers = self.gui.prj.w2wfm(self._w_total)
            self._m_edit.setText(str(fingers))

    def _on_m_changed(self, text: str):
        if self._w_total is None:
            return
        try:
            m = int(text)
            if m > 0:
                self._w_edit.set_value(self._w_total / m)
        except (ValueError, ZeroDivisionError):
            pass

    def _collect_params(self) -> dict:
        if self._selected_row is None or not self._run_btn.isEnabled():
            raise ValueError('Select an available strategy first.')
        if self.gui._result_context() != self._context:
            raise ValueError('The model or process changed. Reopen this window.')
        try:
            w   = self._w_edit.value()
            l   = self._l_edit.value()
            m   = str2number(self._m_edit.text())
            id_ = self._id_edit.value()
            vds = str2number(self._vds_edit.text())
            vsb = str2number(self._vsb_edit.text())
        except Exception as exc:
            raise ValueError(f"Invalid input: {exc}") from exc
        if not all(isinstance(v, (int, float)) for v in (w, l, id_, vds, vsb)):
            raise ValueError("W, L, Ids, Vds, Vsb must be numbers.")
        if not isinstance(m, int):
            raise ValueError("M must be an integer.")
        if self._w_total is not None:
            m_min = self._minimum_fingers
            m_max = int(self._w_total / float(self.gui.prj.w_min))
            if not (m_min <= m <= m_max):
                raise ValueError(f"M must be between {m_min} and {m_max}.")
        return dict(w=w, l=l, m=m, id=id_, vds=vds, vsb=vsb,
                    allow_repartition=self._allow_repartition_check.isChecked())

    def _on_ok(self):
        try:
            params = self._collect_params()
        except ValueError as exc:
            QMessageBox.critical(self, "Input error", str(exc))
            return
        self.gui._verify_context = deepcopy(self._selected_row.get('constraint_context'))
        self.gui._verify_strategy_label = self._selected_row.get('strategy_label', 'Selected design')
        self.gui._verify_params = params
        self.gui._verify_run_context = self.gui._result_context()
        self.gui._summary_length = params['l']
        self.gui._summary_context = deepcopy(self.gui._verify_context)
        self.gui._update_q1_summary()
        self.gui._verify_btn.setEnabled(False)
        self.gui._verify_status_lbl.setStyleSheet("color: blue")
        self.gui._verify_status_lbl.setText("Running…")
        gui = self.gui
        self.accept()
        _pre_thread_cleanup()
        sigs = _WorkerSignals()
        gui._worker_sigs = sigs
        sigs.verify_done.connect(VerifyDesignWindow._bg_done)
        threading.Thread(target=VerifyDesignWindow._bg_worker,
                         args=(gui, sigs), kwargs=params, daemon=True).start()

    @staticmethod
    def _bg_worker(gui, sigs, **params):
        buf = io.StringIO()
        err = None
        try:
            with redirect_stdout(buf):
                gui.prj.verify_design(context=gui._verify_context, **params)
        except Exception:
            err = traceback.format_exc()
        sigs.verify_done.emit(gui, buf.getvalue(), err)

    @staticmethod
    def _bg_done(gui, log_text, err):
        gui._worker_sigs = None
        gui._verify_btn.setEnabled(True)
        if log_text:
            gui._log_append(log_text)
        if (gui._reject_changed_schematic() or
                getattr(gui, '_verify_run_context', gui._result_context()) != gui._result_context()):
            gui._verify_status_lbl.setText('Schematic changed; rerun design')
            return
        if err:
            color, text = "red", "Failed"
            gui._log_append("\n" + err)
            gui._show_exception_popup()
        elif gui.prj.status["verified"] is True and _verification_pass(gui.prj):
            color, text = "green", "Limits met; compare RMS"
            gui._plot_status_lbl.setText("")
            gui._plot_status_lbl.setStyleSheet("")
            gui._show_verify_results(gui.prj)
            gui._update_q1_summary()
        else:
            color, text = "darkorange", "Check limits"
            if gui.prj.errors:
                color, text = "red", "Error"
                gui._show_error_popup(gui.prj)
            gui._show_verify_results(gui.prj)
        gui._verify_status_lbl.setStyleSheet(f"color: {color}")
        gui._verify_status_lbl.setText(text)


# ── Plot spectra dialog ────────────────────────────────────────────────────────

class PlotSpectraWindow(QDialog):

    _SPECTRA = [
        ("SLiCAP unweighted spectrum",  "sl_su", "SLiCAP",  "s_u"),
        ("SLiCAP weighted spectrum",    "sl_sw", "SLiCAP",  "s_w"),
        ("NGspice unweighted spectrum", "sp_su", "NGspice", "s_u"),
        ("NGspice weighted spectrum",   "sp_sw", "NGspice", "s_w"),
    ]

    def __init__(self, gui: "MOSDesignGUI"):
        super().__init__(gui)
        self.gui = gui
        self.setWindowTitle("Plot spectra")
        self._context = gui._result_context()
        self._plot_project = None
        self._plot_params = {}
        self._build()
        self.exec()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.addWidget(QLabel('Verified data'))
        self._data_combo = QComboBox()
        self._data_combo.addItem('Select verified data', None)
        for label, data in self.gui._plot_candidates():
            self._data_combo.addItem(label, data)
        layout.addWidget(self._data_combo)
        self._checks: dict[str, QCheckBox] = {}
        for label, key, solver, subkey in self._SPECTRA:
            cb = QCheckBox(label)
            cb.setEnabled(False)
            layout.addWidget(cb)
            self._checks[key] = cb
        btn_row = QHBoxLayout()
        ok_btn = QPushButton("RUN")
        self._run_btn = ok_btn
        ok_btn.setEnabled(False)
        ok_btn.clicked.connect(self._on_ok)
        btn_row.addWidget(ok_btn)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)
        self._data_combo.currentIndexChanged.connect(self._select_data)

    def _select_data(self, index):
        data = self._data_combo.itemData(index)
        ver = data['ver_results'] if data else {}
        available = False
        for _, key, engine, subkey in self._SPECTRA:
            enabled = (ver.get(engine) or {}).get(subkey) is not None
            self._checks[key].setEnabled(enabled)
            self._checks[key].setChecked(enabled)
            available = available or enabled
        self._run_btn.setEnabled(available)

    def _on_ok(self):
        if self.gui._result_context() != self._context:
            QMessageBox.warning(self, 'Data changed', 'Reopen this window to select current verification data.')
            return
        data = self._data_combo.currentData()
        if data is None:
            QMessageBox.warning(self, 'No data', 'Select verified data first.')
            return
        plots = [key for key, cb in self._checks.items() if cb.isChecked()]
        if not plots:
            QMessageBox.warning(self, "No selection",
                                "Select at least one spectrum to plot.")
            return
        self._plot_project = self.gui._project_for_plot(data)
        self._plot_params = deepcopy(data['verify_params'])
        self._plot_strategy_label = _plot_origin(data)
        prj = self._plot_project
        p = self._plot_params
        file_name = (
            prj.mos_model + prj.corner +
            str(p.get("id", prj.params.get('ID'))) + str(p.get("w", prj.params.get('W'))) +
            str(p.get("l", prj.params.get('L'))) + str(p.get("m", prj.params.get('M', 1)))
        ).replace(".", "_")
        self.gui._plot_btn.setEnabled(False)
        self.gui._plot_status_lbl.setStyleSheet("color: blue")
        self.gui._plot_status_lbl.setText("Running…")
        self.accept()
        QTimer.singleShot(0, lambda: self._run_plot(file_name, plots))

    def _run_plot(self, file_name: str, plots: list):
        import matplotlib.pyplot as plt
        buf = io.StringIO()
        old_cwd = os.getcwd()
        try:
            with redirect_stdout(buf):
                os.chdir(_BASE_DIR)
                self._plot_project.plot_verified(file_name, plots, show=False)
        except Exception:
            err = traceback.format_exc()
            self.gui._plot_btn.setEnabled(True)
            if buf.getvalue():
                self.gui._log_append(buf.getvalue())
            self.gui._plot_status_lbl.setStyleSheet("color: red")
            self.gui._plot_status_lbl.setText("Failed")
            self.gui._log_append("\n" + err)
            os.chdir(old_cwd)
            return
        os.chdir(old_cwd)
        self.gui._plot_btn.setEnabled(True)
        if buf.getvalue():
            self.gui._log_append(buf.getvalue())
        self.gui._plot_status_lbl.setStyleSheet("color: green")
        self.gui._plot_status_lbl.setText("OK")
        fig = getattr(self._plot_project, "fig_spectra", None)
        if fig is None:
            return
        _orig_show  = plt.show
        _orig_close = plt.close
        old_cwd = os.getcwd()
        try:
            os.chdir(_BASE_DIR)
            plt.show  = lambda *a, **k: _orig_show(block=False)
            plt.close = lambda *a, **k: None
            fig.show = True
            fig.plot()
            # Give the window a meaningful title; the saved file keeps file_name.
            p = self._plot_params
            win_title = (self._plot_strategy_label+'; '+"I={} A, W={} m, L={} m, M={}".format(
                _fmt_num(p.get("id"), "?"), _fmt_num(p.get("w"), "?"),
                _fmt_num(p.get("l"), "?"), p.get("m", "?")))
            try:
                plt.get_current_fig_manager().set_window_title(win_title)
            except Exception:
                pass
        except Exception:
            self.gui._log_append("\nPlot display error:\n" + traceback.format_exc())
        finally:
            plt.show  = _orig_show
            plt.close = _orig_close
            os.chdir(old_cwd)
            fig.show = False


# ── Design-space helpers ───────────────────────────────────────────────────────

class _WheelEventFilter(QObject):
    """Routes wheel events on a watched widget to a navigation callback."""
    def __init__(self, callback):
        super().__init__()
        self._cb = callback

    def eventFilter(self, _obj, event):
        if event.type() == QEvent.Wheel:
            delta = event.angleDelta().y()
            if delta:
                self._cb(1 if delta > 0 else -1)
            return True
        return False


# ── Design-space contour viewer ────────────────────────────────────────────────

class DesignSpaceWindow(QDialog):
    """W vs L colour map (Ids) browseable across E12 noise bins — rendered with PyQtGraph."""

    _COLORS = DESIGN_SPACE_COLORS

    def __init__(self, gui: "MOSDesignGUI", settings, *, lut=None):
        super().__init__(gui)
        self.gui = gui
        self._prj  = gui.prj
        self._settings = dict(settings)
        self._bins: list = []
        self._bin_idx = 0
        self._lut          = None   # full LUT array (rms, I, W, L)
        self._sigs         = None   # keeps _WorkerSignals alive during bg thread
        self._discarded = False
        self._proxy        = None   # keeps pg.SignalProxy alive
        self._wheel_filter = None   # keeps _WheelEventFilter alive
        self._W_all    = None
        self._L_all    = None
        self._W_edges  = None
        self._L_edges  = None
        self._I_grid    = None
        self._rms_grid  = None
        self._gm_grid   = None
        self._ciss_grid = None
        self._fT_grid   = None
        self._gmID_grid = None
        self._I_min_global = self._I_max_global = None
        self._W_min_global = self._W_max_global = None
        self._L_min_global = self._L_max_global = None
        self.setWindowTitle("LUT design space")
        self.resize(900, 650)
        self._build_ui()
        if lut is None:
            self._start_lut()
        else:
            self._on_lut_ready(self, lut, '', None)
        self.show()

    # ── UI ────────────────────────────────────────────────────────────────────────
    def _build_ui(self):
        import pyqtgraph as pg
        import numpy as np
        pg.setConfigOption('background', 'w')
        pg.setConfigOption('foreground', 'k')

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)

        self._status_lbl = QLabel("Computing look-up table…")
        self._status_lbl.setAlignment(Qt.AlignCenter)
        layout.addWidget(self._status_lbl)

        positions = np.linspace(0.0, 1.0, len(self._COLORS))
        self._cmap = pg.ColorMap(positions, [pg.mkColor(c) for c in self._COLORS])

        # GraphicsLayoutWidget: plot (col 0) + colourbar (col 1)
        self._glw = pg.GraphicsLayoutWidget()
        self._glw.setVisible(False)
        layout.addWidget(self._glw, stretch=1)

        # Wheel events navigate bins. Events arrive at the viewport (child of
        # QGraphicsView), not the view itself, so install the filter there.
        self._wheel_filter = _WheelEventFilter(self._nav_scroll)
        self._glw.viewport().installEventFilter(self._wheel_filter)

        self._plot = self._glw.addPlot(row=0, col=0)
        self._plot.setLabel("bottom", "Total channel width <i>W</i> [m]")
        self._plot.setLabel("left",   "Channel length <i>L</i> [m]")

        self._img = pg.ImageItem()
        self._plot.addItem(self._img)

        self._cbar = pg.ColorBarItem(colorMap=self._cmap, interactive=False, width=15)
        self._glw.addItem(self._cbar, row=0, col=1)

        # Standalone axis for tick labels – ColorBarItem's internal axis clips
        # its text at the column boundary, so we add a separate AxisItem at
        # col=2 and link its range to the colour scale manually in _setup_axes.
        self._cbar_axis = pg.AxisItem('right')
        self._glw.addItem(self._cbar_axis, row=0, col=2)
        try:
            self._cbar.axis.setStyle(showValues=False)
        except AttributeError:
            pass

        # Mouse-move proxy for cursor readout (60 Hz rate-limit)
        self._proxy = pg.SignalProxy(
            self._plot.scene().sigMouseMoved,
            rateLimit=60,
            slot=self._on_mouse_move,
        )

        # Right-click context menu
        self._plot.scene().sigMouseClicked.connect(self._on_mouse_click)

        nav = QHBoxLayout()
        self._prev_btn = QPushButton("RMS <")
        self._prev_btn.setEnabled(False)
        self._prev_btn.clicked.connect(self._prev_bin)
        nav.addWidget(self._prev_btn)
        self._bin_lbl = QLabel("")
        self._bin_lbl.setAlignment(Qt.AlignCenter)
        nav.addWidget(self._bin_lbl, stretch=1)
        self._next_btn = QPushButton("RMS >")
        self._next_btn.setEnabled(False)
        self._next_btn.clicked.connect(self._next_bin)
        nav.addWidget(self._next_btn)
        layout.addLayout(nav)

        self._cursor_lbl = MathLabel("")
        self._cursor_lbl.setAlignment(Qt.AlignCenter)
        self._cursor_lbl.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        layout.addWidget(self._cursor_lbl)

        self._cursor_lbl2 = MathLabel("")
        self._cursor_lbl2.setAlignment(Qt.AlignCenter)
        self._cursor_lbl2.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        layout.addWidget(self._cursor_lbl2)

        bottom = QHBoxLayout()
        self._settings_btn = QPushButton('Settings')
        self._settings_btn.clicked.connect(lambda: self.gui._configure_lut(self))
        bottom.addWidget(self._settings_btn)
        save_img_btn = QPushButton("Save image…")
        save_img_btn.clicked.connect(self._on_save_image)
        bottom.addWidget(save_img_btn)
        save_csv_btn = QPushButton("Save csv…")
        save_csv_btn.clicked.connect(self._on_save_csv)
        bottom.addWidget(save_csv_btn)
        save_fig_btn = QPushButton("Save figure…")
        save_fig_btn.clicked.connect(self._on_save_figure)
        bottom.addWidget(save_fig_btn)
        bottom.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)

        QShortcut(QKeySequence("Ctrl+="), self).activated.connect(self._next_bin)
        QShortcut(QKeySequence("Ctrl+-"), self).activated.connect(self._prev_bin)

    def _on_save_image(self):
        from pathlib import Path
        filename, filt = QFileDialog.getSaveFileName(
            self, "Save design space image",
            str(Path.home()),
            "PNG image (*.png);;SVG vector (*.svg);;PDF document (*.pdf)",
            options=QFileDialog.Option.DontUseNativeDialog,
        )
        if not filename:
            return
        ext = Path(filename).suffix.lower()
        if not ext:
            if   "png" in filt: filename += ".png"; ext = ".png"
            elif "svg" in filt: filename += ".svg"; ext = ".svg"
            elif "pdf" in filt: filename += ".pdf"; ext = ".pdf"
        try:
            if ext == ".png":
                self._render_png(filename)
            elif ext == ".svg":
                self._render_svg(filename)
            elif ext == ".pdf":
                self._render_pdf(filename)
            else:
                QMessageBox.warning(self, "Unknown format", f"Unsupported extension: {ext}")
        except Exception as exc:
            QMessageBox.critical(self, "Save failed", str(exc))

    def _render_png(self, filename):
        from PySide6.QtGui import QPixmap, QPainter
        px = QPixmap(self._glw.size())
        px.fill(Qt.white)
        p = QPainter(px)
        self._glw.render(p)
        p.end()
        px.save(filename, "PNG")

    def _render_svg(self, filename):
        # QWidget.render() into a QSvgGenerator blanks/garbles pyqtgraph
        # scenes; use pyqtgraph's own SVG exporter on the graphics scene.
        from pyqtgraph.exporters import SVGExporter
        exporter = SVGExporter(self._glw.scene())
        exporter.export(filename)

    def _render_pdf(self, filename):
        from PySide6.QtGui import QPdfWriter, QPainter, QPageSize
        from PySide6.QtCore import QSizeF, QMarginsF
        writer = QPdfWriter(filename)
        writer.setResolution(150)
        # Page sized to the widget at 1:1 device pixels: no A4 whitespace,
        # nothing clipped.
        writer.setPageSize(QPageSize(QSizeF(self._glw.width()  / 150.0,
                                            self._glw.height() / 150.0),
                                     QPageSize.Inch))
        writer.setPageMargins(QMarginsF(0, 0, 0, 0))
        p = QPainter(writer)
        self._glw.render(p)
        p.end()

    def _on_save_csv(self):
        if self._lut is None or len(self._lut) == 0:
            QMessageBox.information(self, "No data", "LUT is not yet available.")
            return
        from pathlib import Path
        filename, _ = QFileDialog.getSaveFileName(
            self, "Save design space CSV",
            str(Path.home()),
            "CSV files (*.csv);;All files (*)")
        if not filename:
            return
        if not Path(filename).suffix:
            filename += ".csv"
        try:
            save_lut_csv(self._lut, filename)
        except Exception as exc:
            QMessageBox.critical(self, "Save failed", str(exc))

    def _on_save_figure(self):
        # Publication-quality matplotlib rendering of the current RMS bin
        if not self._bins:
            QMessageBox.information(self, "No data", "LUT is not yet available.")
            return
        from pathlib import Path
        filename, filt = QFileDialog.getSaveFileName(
            self, "Save design space figure",
            str(Path.home()),
            "PDF document (*.pdf);;SVG vector (*.svg)",
            options=QFileDialog.Option.DontUseNativeDialog,
        )
        if not filename:
            return
        if not Path(filename).suffix:
            filename += ".pdf" if "pdf" in filt.lower() else ".svg"
        lo, hi, rows = self._bins[self._bin_idx]
        from matplotlib.ticker import EngFormatter
        eng = EngFormatter(unit="V", sep="")
        title = "Weighted RMS noise: {} ... {}".format(eng(lo), eng(hi))
        try:
            plot_design_space_figure(rows, filename, title=title,
                                     vmin=self._I_min_global,
                                     vmax=self._I_max_global,
                                     wlim=(self._W_min_global, self._W_max_global),
                                     llim=(self._L_min_global, self._L_max_global))
        except Exception as exc:
            QMessageBox.critical(self, "Save failed", str(exc))

    def _nav_scroll(self, direction):
        if direction > 0:
            self._next_bin()
        else:
            self._prev_bin()

    # ── LUT background worker ─────────────────────────────────────────────────────
    def _start_lut(self):
        self._settings_btn.setEnabled(False)
        self._status_lbl.setText('Computing look-up table…')
        self._status_lbl.setStyleSheet('')
        self._status_lbl.show()
        self._glw.hide()
        self._prev_btn.setEnabled(False)
        self._next_btn.setEnabled(False)
        self._bin_lbl.clear()
        self._cursor_lbl.clear()
        self._cursor_lbl2.clear()
        self._lut = None
        self._bins = []
        sigs = _WorkerSignals()
        self._sigs = sigs
        sigs.lut_done.connect(DesignSpaceWindow._on_lut_ready)
        threading.Thread(
            target=DesignSpaceWindow._bg_worker,
            args=(self, sigs),
            daemon=True,
        ).start()

    @staticmethod
    def _bg_worker(win, sigs: _WorkerSignals):
        buf = io.StringIO()
        err = None
        lut = None
        try:
            with redirect_stdout(buf):
                lut = win._prj.create_lut_niwl(**win._settings)
                win._prj.lut_extremes(lut)
        except Exception:
            err = traceback.format_exc()
        sigs.lut_done.emit(win, lut, buf.getvalue(), err)

    @staticmethod
    def _on_lut_ready(win, lut, log_text, err):
        import numpy as np
        win._sigs = None
        if win._discarded or win._prj is not win.gui.prj:
            if win.gui._design_space_window is win:
                win.gui._design_space_window = None
            win.close()
            win.deleteLater()
            return
        win._settings_btn.setEnabled(True)
        if log_text:
            win.gui._log_append(log_text)
        if err:
            win.gui._log_append("\n" + err)
            win._status_lbl.setText("LUT computation failed.")
            win._status_lbl.setStyleSheet("color: red")
            QMessageBox.critical(win, "LUT error", err)
            return
        win.gui._lut_run = dict(project=win._prj, settings=dict(win._settings), data=lut)
        if lut is None or lut.size == 0:
            win._status_lbl.setText("No valid design points found in the given range.")
            return
        win._lut  = lut
        win._bins = lut_bins(lut)
        if not win._bins:
            win._status_lbl.setText("No data in any E12 noise bin.")
            return

        win._I_min_global = float(lut[:, 1].min())
        win._I_max_global = float(lut[:, 1].max())
        win._W_min_global = float(lut[:, 2].min())
        win._W_max_global = float(lut[:, 2].max())
        win._L_min_global = float(lut[:, 3].min())
        win._L_max_global = float(lut[:, 3].max())

        win._W_all = np.unique(lut[:, 2])
        win._L_all = np.unique(lut[:, 3])

        def _log_edges(vals):
            lv = np.log10(vals)
            if len(lv) == 1:
                return 10 ** np.array([lv[0] - 0.5, lv[0] + 0.5])
            half = np.diff(lv) / 2
            half = np.concatenate([[half[0]], half, [half[-1]]])
            return 10 ** np.concatenate([[lv[0] - half[0]], lv + half[1:]])

        win._W_edges = _log_edges(win._W_all)
        win._L_edges = _log_edges(win._L_all)
        win._setup_axes()

        win._status_lbl.setVisible(False)
        win._glw.setVisible(True)
        win._show_bin(0)
        win.gui._show_lut_results(win._prj)

    # ── Axis / colourbar setup (called once after LUT is ready) ──────────────────
    def _setup_axes(self):
        import numpy as np

        def _ticks(v_min, v_max):
            d0 = int(np.floor(np.log10(v_min)))
            d1 = int(np.ceil(np.log10(v_max)))
            major = [(float(d), f"1e{d}") for d in range(d0, d1 + 1)]
            minor = []
            for d in range(d0, d1 + 1):
                for m in range(2, 10):
                    lv = d + np.log10(m)
                    if np.log10(v_min) - 0.1 <= lv <= np.log10(v_max) + 0.1:
                        minor.append((lv, ""))
            return [major, minor]

        self._plot.getAxis("bottom").setTicks(_ticks(self._W_min_global, self._W_max_global))
        self._plot.getAxis("left").setTicks(_ticks(self._L_min_global, self._L_max_global))

        # Colourbar: connect to image, set levels in log10(I) space
        lI0 = np.log10(self._I_min_global)
        lI1 = np.log10(self._I_max_global)
        self._cbar.setImageItem(self._img)
        self._cbar.setLevels((lI0, lI1))

        # Standalone axis at col=2 shows the tick labels (ColorBarItem's own
        # axis clips text at the GLW column boundary).
        d0 = int(np.ceil(lI0))
        d1 = int(np.floor(lI1))
        major = [(float(d), f"{10**d:.1e}") for d in range(d0, d1 + 1)]
        self._cbar_axis.setRange(lI0, lI1)
        self._cbar_axis.setTicks([major, []])
        self._cbar_axis.setLabel('<i>I</i><sub>DS</sub> [A]')
        self._cbar_axis.setWidth(90)

    # ── Render one noise bin ──────────────────────────────────────────────────────
    def _show_bin(self, idx: int):
        import numpy as np

        lo, hi, sub = self._bins[idx]

        W_unique  = self._W_all
        L_unique  = self._L_all
        shape     = (len(L_unique), len(W_unique))
        I_grid    = np.full(shape, np.nan)
        rms_grid  = np.full(shape, np.nan)
        gm_grid   = np.full(shape, np.nan)
        ciss_grid = np.full(shape, np.nan)
        fT_grid   = np.full(shape, np.nan)
        gmID_grid = np.full(shape, np.nan)
        for rms, i, w, l, gm, ciss, fT, gmID in sub:
            wi = int(np.searchsorted(W_unique, w))
            li = int(np.searchsorted(L_unique, l))
            if np.isnan(I_grid[li, wi]) or i < I_grid[li, wi]:
                I_grid[li, wi]    = i
                rms_grid[li, wi]  = rms
                gm_grid[li, wi]   = gm
                ciss_grid[li, wi] = ciss
                fT_grid[li, wi]   = fT
                gmID_grid[li, wi] = gmID

        self._I_grid    = I_grid
        self._rms_grid  = rms_grid
        self._gm_grid   = gm_grid
        self._ciss_grid = ciss_grid
        self._fT_grid   = fT_grid
        self._gmID_grid = gmID_grid

        # Float32 image in log10(I) space — NaN for empty cells (rendered transparent
        # by PyQtGraph 0.14+). ImageItem expects (x=W, y=L) so transpose to (nW, nL).
        lI0 = np.log10(self._I_min_global)
        lI1 = np.log10(self._I_max_global)
        valid   = ~np.isnan(I_grid)
        log_I   = np.where(valid, np.log10(np.where(valid, I_grid, 1.0)), np.nan)
        img_data = log_I.T.astype(np.float32)                     # (nW, nL)

        # Place image in log10(W) × log10(L) coordinate space
        lW0 = np.log10(self._W_edges[0]);  lW1 = np.log10(self._W_edges[-1])
        lL0 = np.log10(self._L_edges[0]);  lL1 = np.log10(self._L_edges[-1])
        self._img.setImage(img_data, autoLevels=False, levels=(lI0, lI1))
        self._img.setRect(QRectF(lW0, lL0, lW1 - lW0, lL1 - lL0))

        # Fixed view range (log10 space)
        pad = 0.05
        self._plot.setXRange(np.log10(self._W_min_global) - pad,
                             np.log10(self._W_max_global) + pad, padding=0)
        self._plot.setYRange(np.log10(self._L_min_global) - pad,
                             np.log10(self._L_max_global) + pad, padding=0)

        units = getattr(self._prj, "units", "") or ""
        self._plot.setTitle(f"Weighted RMS noise: {lo:.2e} – {hi:.2e} {units}")

        self._bin_lbl.setText(f"{idx + 1} / {len(self._bins)}")
        self._bin_idx = idx
        self._prev_btn.setEnabled(idx > 0)
        self._next_btn.setEnabled(idx < len(self._bins) - 1)

    # ── Bin navigation ────────────────────────────────────────────────────────────
    def _next_bin(self):
        if self._bin_idx < len(self._bins) - 1:
            self._show_bin(self._bin_idx + 1)

    def _prev_bin(self):
        if self._bin_idx > 0:
            self._show_bin(self._bin_idx - 1)

    # ── Cursor readout ────────────────────────────────────────────────────────────
    def _on_mouse_click(self, event):
        import numpy as np
        from PySide6.QtGui import QCursor
        if event.button() != Qt.LeftButton:
            return
        pos = event.scenePos()
        if not self._plot.sceneBoundingRect().contains(pos):
            return
        if self._W_edges is None:
            return
        mp = self._plot.getViewBox().mapSceneToView(pos)
        W  = 10 ** mp.x()
        L  = 10 ** mp.y()
        wi = int(np.searchsorted(self._W_edges, W)) - 1
        li = int(np.searchsorted(self._L_edges, L)) - 1
        if wi < 0 or wi >= len(self._W_all) or li < 0 or li >= len(self._L_all):
            return
        I = self._I_grid[li, wi]
        if np.isnan(I):
            return
        W_cell = self._W_all[wi]
        L_cell = self._L_all[li]
        menu = QMenu(self)
        action = menu.addAction("Select and verify this data point")
        chosen = menu.exec(QCursor.pos())
        if chosen is not action:
            return
        self.gui._open_verify_from_row(dict(w=float(W_cell), l=float(L_cell), id=float(I),
            strategy_label='LUT point', verification_source='lookup',
            constraint_context=deepcopy(self._prj.lut_search_context['constraint_context'])))

    def _on_mouse_move(self, event):
        import numpy as np
        pos = event[0]
        if not self._plot.sceneBoundingRect().contains(pos):
            self._cursor_lbl.setText("")
            self._cursor_lbl2.setText("")
            return
        if self._W_edges is None:
            return
        mp = self._plot.getViewBox().mapSceneToView(pos)
        W  = 10 ** mp.x()
        L  = 10 ** mp.y()
        wi = int(np.searchsorted(self._W_edges, W)) - 1
        li = int(np.searchsorted(self._L_edges, L)) - 1
        if wi < 0 or wi >= len(self._W_all) or li < 0 or li >= len(self._L_all):
            self._cursor_lbl.setText("")
            self._cursor_lbl2.setText("")
            return
        I   = self._I_grid[li, wi]
        rms = self._rms_grid[li, wi]
        units = getattr(self._prj, "units", "") or ""
        if np.isnan(I):
            self._cursor_lbl.setText("")
            self._cursor_lbl2.setText("")
        else:
            self._cursor_lbl.setText(
                f"RMS = {rms:.2e} {units}     W = {W:.2e} m     L = {L:.2e} m     Ids = {I:.2e} A")
            gm   = self._gm_grid[li, wi]
            ciss = self._ciss_grid[li, wi]
            fT   = self._fT_grid[li, wi]
            gmID = self._gmID_grid[li, wi]
            self._cursor_lbl2.setText(
                f"   gm = {gm:.2e} S  ciss = {ciss:.2e} F"
                f"    fT = {fT:.2e} Hz  gm/ID = {gmID:.2e} 1/V")


# ── SVG view with Ctrl+scroll zoom ────────────────────────────────────────────

class _SvgView(QGraphicsView):
    zoom_requested = Signal(float)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.ControlModifier:
            delta = event.angleDelta().y()
            if delta:
                self.zoom_requested.emit(1.25 if delta > 0 else 0.8)
            event.accept()
        else:
            super().wheelEvent(event)


# ── Main window ────────────────────────────────────────────────────────────────

class MOSDesignGUI(QMainWindow):

    def __init__(self):
        super().__init__()
        self.setWindowTitle("MOS Noise Design")
        self.filters:                dict = {}
        self._app_params:            dict = {}
        self._cmos_params:           dict = {}
        self._design_params:         dict = {}
        self._design_summary_visible = True
        self._verify_params:         dict = {}
        self._verify_context = None
        self._verify_strategy_label = ''
        self._design_run = None
        self._design_run_context = None
        self._pending_design_run = None
        self._lut_run = None
        self._design_space_window = None
        self._summary_length = None
        self._summary_context = None
        self._lut_params:            dict = {}
        self._lut_summary_visible = True
        self._lut_use_algorithmic_length = None
        self.prj:                    MOSdesignProject | None = None
        self._results_text:          list = []
        self._results_cards = []
        self._result_counter = 0
        self._verification_counter = 0
        self._cmos_results_widget:   QWidget | None = None
        self._design_results_widget: QWidget | None = None
        self._verify_results_widget: QWidget | None = None
        self._lut_results_widget:    QWidget | None = None
        self._cmos_text_start:       int | None = None
        self._design_text_start:     int | None = None
        self._verify_text_start:     int | None = None
        self._svg_item               = None
        self._svg_path:              str | None = None
        self._zoom_factor            = 1.0
        self._worker_sigs            = None  # keeps _WorkerSignals alive during bg thread
        self._analysis_source_token = None
        self._schematic_dirty = False
        self._build_ui()
        self._schematic_preview = SchematicPreview(self)
        self._schematic_preview.ready.connect(self._preview_ready)
        self._schematic_preview.failed.connect(self._preview_failed)
        self._schematic_preview.changed.connect(self._schematic_saved)
        self._schematic_preview.changed.connect(self._circuit_panel.source_saved)
        self._circuit_panel.applied.connect(self._circuit_applied)
        # Default to a size that shows the full input summary and result tables,
        # clamped to the available screen so it never exceeds the desktop.
        w, h = 1880, 960
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            w = min(w, avail.width())
            h = min(h, avail.height())
        self.resize(w, h)

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self._equalize_panes)

    def closeEvent(self, event):
        if self._circuit_panel._editors:
            QMessageBox.warning(self, 'Schematic editor is open', 'Save and close the schematic editor before closing this workbench.')
            event.ignore()
            return
        self._circuit_panel.close_workers()
        self._schematic_preview.close()
        self._logs_dialog.close()
        if self._design_space_window is not None:
            self._design_space_window.close()
        try:
            import matplotlib.pyplot as plt
            plt.close("all")
        except Exception:
            pass
        event.accept()

    # ── Layout ────────────────────────────────────────────────────────

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(6, 6, 6, 6)

        top_row = QHBoxLayout()
        load_btn = QPushButton("Load input data")
        load_btn.clicked.connect(self._on_load_ini)
        top_row.addWidget(load_btn)
        self._exec_btn = QPushButton("Execute design")
        self._exec_btn.clicked.connect(self._on_execute_design)
        save_btn = QPushButton("Save input data")
        save_btn.clicked.connect(self._on_save_ini)
        top_row.addWidget(save_btn)
        self._exec_progress = QProgressBar()
        self._exec_progress.setRange(0, 100)
        self._exec_progress.setValue(0)
        self._exec_progress.setFormat('%p%')
        self._exec_progress.setTextVisible(True)
        self._exec_progress.setAlignment(Qt.AlignCenter)
        self._exec_progress.setMinimumWidth(200)
        self._exec_progress.setMaximumWidth(520)
        self._exec_progress.hide()
        top_row.addWidget(self._exec_progress, 1)
        top_row.addStretch()
        help_btn = QPushButton('Open HTML help')
        help_btn.clicked.connect(self._open_html_help)
        top_row.addWidget(help_btn)
        root_layout.addLayout(top_row)

        # Shared rows align all four panels; column dividers move together.
        self._rows_splitter = QSplitter(Qt.Vertical)
        root_layout.addWidget(self._rows_splitter)
        self._top_splitter = QSplitter(Qt.Horizontal)
        self._bottom_splitter = QSplitter(Qt.Horizontal)
        for splitter in (self._top_splitter, self._bottom_splitter):
            splitter.setChildrenCollapsible(False)
            self._rows_splitter.addWidget(splitter)
        self._rows_splitter.setChildrenCollapsible(False)
        self._top_splitter.splitterMoved.connect(
            lambda *_: self._align_columns(self._top_splitter, self._bottom_splitter))
        self._bottom_splitter.splitterMoved.connect(
            lambda *_: self._align_columns(self._bottom_splitter, self._top_splitter))

        self._steps_box = QGroupBox("Steps")
        steps_layout = QVBoxLayout(self._steps_box)
        self._top_splitter.addWidget(self._steps_box)
        flow = FlowSteps([
            ('app', 'Edit application data', self._on_application_data),
            ('process', 'Edit CMOS process data', self._on_cmos_process),
            ('lut', 'LUT design space', self._on_design_space),
            ('design', 'Algorithmic automation set-up', self._on_design_cs),
            ('verify', 'Select and verify design', self._on_verify_design),
            ('plot', 'Plot spectra', self._on_plot_results)])
        steps_layout.addWidget(flow, 1)
        self._flow_steps = flow
        for key, button_attr, status_attr in (
            ('app', '_appdata_btn', '_status_lbl'),
            ('process', '_cmos_btn', '_cmos_status_lbl'),
            ('lut', '_design_space_btn', '_lut_status_lbl'),
            ('design', '_design_btn', '_design_status_lbl'),
            ('verify', '_verify_btn', '_verify_status_lbl'),
            ('plot', '_plot_btn', '_plot_status_lbl')):
            setattr(self, button_attr, flow.buttons[key])
            setattr(self, status_attr, flow.statuses[key])
        self._design_space_btn.setEnabled(False)
        steps_footer = QHBoxLayout()
        self._open_logs_btn = QPushButton("Open logs")
        self._open_logs_btn.clicked.connect(self._open_logs)
        steps_footer.addWidget(self._open_logs_btn)
        steps_footer.addStretch()
        steps_footer.addWidget(self._exec_btn)
        steps_layout.addLayout(steps_footer)
        sum_box = QGroupBox("Input summary")
        sum_layout = QVBoxLayout(sum_box)
        self._bottom_splitter.addWidget(sum_box)
        self._summary_box = sum_box
        self._summary_scroll = QScrollArea()
        self._summary_scroll.setWidgetResizable(True)
        self._summary_scroll.setFrameShape(QFrame.NoFrame)
        self._summary_content = QWidget()
        self._summary_scroll.setWidget(self._summary_content)
        sum_layout.addWidget(self._summary_scroll)
        self._update_q1_summary()

        self._logs_dialog = QDialog(self)
        self._logs_dialog.setWindowTitle("Logs")
        self._logs_dialog.resize(900, 450)
        log_layout = QVBoxLayout(self._logs_dialog)
        log_btn_row = QHBoxLayout()
        save_log_btn = QPushButton("Save log")
        save_log_btn.clicked.connect(self._save_log)
        log_btn_row.addWidget(save_log_btn)
        log_btn_row.addStretch()
        clear_log_btn = QPushButton("Clear log")
        clear_log_btn.clicked.connect(lambda: self._log.clear())
        log_btn_row.addWidget(clear_log_btn)
        log_layout.addLayout(log_btn_row)
        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setLineWrapMode(QPlainTextEdit.NoWrap)
        self._log.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        log_layout.addWidget(self._log)

        svg_box = QGroupBox("Schematic")
        svg_layout = QVBoxLayout(svg_box)
        self._top_splitter.addWidget(svg_box)
        self._schematic_box = svg_box
        self._svg_scene = QGraphicsScene()
        self._svg_view = _SvgView(self._svg_scene)
        self._svg_view.setMinimumHeight(130)
        self._svg_view.setDragMode(QGraphicsView.ScrollHandDrag)
        self._svg_view.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self._svg_view.zoom_requested.connect(self._zoom_svg)
        svg_layout.addWidget(self._svg_view)
        placeholder = self._svg_scene.addText(
            "Load or create a schematic in 'Edit application data'.")
        placeholder.setDefaultTextColor(Qt.gray)
        self._preview_status = QLabel('')
        self._preview_status.setWordWrap(True)
        svg_layout.addWidget(self._preview_status)
        self._circuit_panel = CircuitPanel(self)
        self._circuit_panel.detector_units_changed.connect(self._sync_detector_units)

        QShortcut(QKeySequence("Ctrl+="), self).activated.connect(lambda: self._zoom_svg(1.25))
        QShortcut(QKeySequence("Ctrl++"), self).activated.connect(lambda: self._zoom_svg(1.25))
        QShortcut(QKeySequence("Ctrl+-"), self).activated.connect(lambda: self._zoom_svg(0.8))
        QShortcut(QKeySequence("Ctrl+0"), self).activated.connect(lambda: self._zoom_svg(None))

        res_box = QGroupBox("Design results")
        res_layout = QVBoxLayout(res_box)
        self._bottom_splitter.addWidget(res_box)
        self._results_box = res_box
        res_btn_row = QHBoxLayout()
        save_res_btn = QPushButton("Save results")
        save_res_btn.clicked.connect(self._save_results)
        res_btn_row.addWidget(save_res_btn)
        save_tab_btn = QPushButton("Save tables…")
        save_tab_btn.clicked.connect(self._on_save_tables)
        res_btn_row.addWidget(save_tab_btn)
        res_btn_row.addStretch()
        clear_res_btn = QPushButton("Clear results")
        clear_res_btn.clicked.connect(self._clear_all_results)
        res_btn_row.addWidget(clear_res_btn)
        res_layout.addLayout(res_btn_row)
        self._results_scroll = QScrollArea()
        self._results_scroll.setWidgetResizable(True)
        self._results_inner = QWidget()
        self._results_layout = QVBoxLayout(self._results_inner)
        self._results_layout.setContentsMargins(8, 8, 8, 8)
        self._results_layout.setSizeConstraint(QVBoxLayout.SetMinimumSize)
        self._results_scroll.setWidget(self._results_inner)
        res_layout.addWidget(self._results_scroll)
        for column in range(2):
            width = max(splitter.widget(column).minimumSizeHint().width()
                        for splitter in (self._top_splitter, self._bottom_splitter))
            for splitter in (self._top_splitter, self._bottom_splitter):
                splitter.widget(column).setMinimumWidth(width)
        self.statusBar().hide()

    def _equalize_panes(self):
        w, h = self.width(), self.height()
        for splitter in (self._top_splitter, self._bottom_splitter):
            splitter.setSizes([w * 38 // 100, w * 62 // 100])
        self._align_columns(self._top_splitter, self._bottom_splitter)
        self._rows_splitter.setSizes([h * 40 // 100, h * 60 // 100])

    @staticmethod
    def _align_columns(source, target):
        target.setSizes(source.sizes())
        # Respect the minimum widths of either row without losing alignment.
        source.setSizes(target.sizes())

    def _open_logs(self):
        self._logs_dialog.show()
        self._logs_dialog.raise_()
        self._logs_dialog.activateWindow()

    # ── SVG ───────────────────────────────────────────────────────────

    @staticmethod
    def _svg_fix_central_baseline(svg_text: str) -> str:
        """Emulate dominant-baseline central/middle for Qt's SVG renderer.

        QtSvg ignores dominant-baseline and draws text on its alphabetic
        baseline at y, so '+'/'-' polarity markers sit ~0.35*font-size too high
        versus browsers. Bake that offset into y and drop the attribute so the
        in-memory copy renders centered. The SVG files on disk are untouched.
        """
        import re

        def repl(m):
            tag = m.group(0)
            if ('dominant-baseline="central"' not in tag
                    and 'dominant-baseline="middle"' not in tag):
                return tag
            fm = re.search(r'font-size="(-?[\d.]+)"', tag)
            fs = float(fm.group(1)) if fm else 0.0
            tag = re.sub(r'\s*dominant-baseline="(?:central|middle)"', '', tag)
            tag = re.sub(r'y="(-?[\d.]+)"',
                         lambda ym: 'y="{:.2f}"'.format(float(ym.group(1)) + 0.35 * fs),
                         tag, count=1)
            return tag

        return re.sub(r'<text\b[^>]*>', repl, svg_text)

    def _set_schematic_source(self, path):
        source = str((_BASE_DIR/path).resolve()) if path else ''
        if source == self._schematic_preview.source:
            return
        self._svg_scene.clear()
        self._svg_item, self._svg_path = None, None
        self._preview_status.setText('Rendering schematic...' if source else '')
        if not source:
            placeholder = self._svg_scene.addText("Load or create a schematic in 'Edit application data'.")
            placeholder.setDefaultTextColor(Qt.gray)
        self._schematic_preview.set_source(source)
        self._circuit_panel.load_file(source, self._app_params.get('nullor', ''),
                                      notify=bool(source and Path(source).is_file()))

    def _check_schematic(self, path, callback, parent=None):
        return self._circuit_panel.gate(_BASE_DIR/path, callback, parent=parent or self)

    def _circuit_applied(self, source, target):
        path = self._app_params.get('slicap_sch', '')
        if path and str((_BASE_DIR/path).resolve()) == source:
            previous = self._app_params.get('nullor')
            self._app_params['nullor'] = target
            if previous != target and self._analysis_source_token is not None:
                self._invalidate_circuit()
            self._schematic_saved(source)
            self._update_q1_summary()

    def _sync_detector_units(self, units):
        panel = self._circuit_panel
        path = self._app_params.get('slicap_sch', '')
        if (units and path and panel.report is not None and not panel._dirty
                and panel.source == str((_BASE_DIR/path).resolve())):
            self._app_params['units'] = units
            self._update_q1_summary()

    def _preview_ready(self, source, output):
        if source == self._schematic_preview.source:
            self._display_svg(output)
            self._preview_status.setText(Path(source).name)
            self._preview_status.setToolTip('')

    def _preview_failed(self, source, message):
        if source == self._schematic_preview.source:
            self._preview_status.setText('Preview unavailable; save the schematic to retry.')
            self._preview_status.setToolTip(message)
            self._log_append('\nSchematic preview: '+message)

    def _prepare_analysis_source(self):
        path = self._app_params.get('slicap_sch', '')
        self._analysis_source_token = schematic_token(_BASE_DIR/path) if path else None
        self._analysis_nullor = self._app_params.get('nullor')
        self._schematic_dirty = False
        self._status_lbl.setToolTip('')

    def _reject_changed_schematic(self):
        if self._analysis_source_token is None:
            return self._schematic_dirty
        path = self._app_params.get('slicap_sch', '')
        if (self._analysis_source_token == (schematic_token(_BASE_DIR/path) if path else None) and
                getattr(self, '_analysis_nullor', None) == self._app_params.get('nullor')):
            return False
        self._schematic_saved(str((_BASE_DIR/path).resolve()))
        return True

    def _schematic_saved(self, source):
        path = self._app_params.get('slicap_sch', '')
        if not path or str((_BASE_DIR/path).resolve()) != source or self._analysis_source_token is None:
            return
        if ((schematic_token(source) == self._analysis_source_token and
                getattr(self, '_analysis_nullor', None) == self._app_params.get('nullor')) or self._schematic_dirty):
            return
        self._invalidate_circuit()

    def _invalidate_circuit(self):
        self._schematic_dirty = True
        self._design_run, self._lut_run = None, None
        self._discard_lut_window()
        self._clear_all_results()
        self._status_lbl.setText('Changed')
        self._status_lbl.setToolTip('Schematic changed; rerun application data before using design results.')
        self._status_lbl.setStyleSheet('color: darkorange')
        for label in (self._cmos_status_lbl, self._design_status_lbl, self._verify_status_lbl, self._plot_status_lbl):
            label.clear()
        self._log_append('\nSchematic changed. Preview updated independently; rerun design before verification.')

    def _display_svg(self, svg_path: str):
        self._svg_path = svg_path
        self._zoom_factor = 1.0
        self._svg_scene.clear()
        try:
            from PySide6.QtSvg import QSvgRenderer
            from PySide6.QtCore import QByteArray
            text = Path(svg_path).read_text(encoding="utf-8")
            data = QByteArray(self._svg_fix_central_baseline(text).encode("utf-8"))
            self._svg_renderer = QSvgRenderer(data)
            self._svg_item = QGraphicsSvgItem()
            self._svg_item.setSharedRenderer(self._svg_renderer)
        except Exception:
            # Fall back to direct file rendering if preprocessing fails.
            self._svg_item = QGraphicsSvgItem(svg_path)
        self._svg_scene.addItem(self._svg_item)
        self._svg_scene.setSceneRect(self._svg_item.boundingRect())
        # Defer fitInView so Qt has time to finish laying out the view first.
        QTimer.singleShot(0, lambda: self._svg_view.fitInView(
            self._svg_item, Qt.KeepAspectRatio))

    def _zoom_svg(self, factor):
        if self._svg_item is None:
            return
        if factor is None:
            self._svg_view.fitInView(self._svg_item, Qt.KeepAspectRatio)
            self._zoom_factor = 1.0
        else:
            new_zoom = max(0.1, min(10.0, self._zoom_factor * factor))
            if new_zoom == self._zoom_factor:
                return
            self._svg_view.scale(new_zoom / self._zoom_factor, new_zoom / self._zoom_factor)
            self._zoom_factor = new_zoom

    # ── Log ───────────────────────────────────────────────────────────

    def _open_html_help(self):
        path = APP_ROOT / 'docs' / 'index.html'
        if not path.is_file():
            QMessageBox.warning(self, 'Help file missing',
                                f'Could not find {path}. Restore the docs folder beside GUI.py.')
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            QMessageBox.warning(self, 'Could not open help',
                                f'Open {path} manually in a web browser.')

    def _log_set(self, text: str):
        self._log.setPlainText(text)

    def _log_append(self, text: str):
        self._log.appendPlainText(text)

    def _show_error_popup(self, prj):
        """Pop up the error message collected for a step (prj.error_message)."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Critical)
        box.setWindowTitle("Errors detected")
        box.setText(getattr(prj, "error_message", "") or
                    "Verification did not meet every noise, bias or resource check. "
                    "Inspect the result table and Log for details.")
        box.exec()

    def _show_exception_popup(self):
        """Pop up on a hard exception; the traceback is already in the Log."""
        QMessageBox.critical(self, "Error",
                             "An exception occurred — view the Log for details.")

    def _save_log(self):
        text = self._log.toPlainText().strip()
        if not text:
            QMessageBox.information(self, "Save log", "Log is empty — nothing to save.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save log", str(GUI_LOG_DIR), "Log files (*.log);;All files (*.*)")
        if not path:
            return
        try:
            Path(path).write_text(text, encoding="utf-8")
        except Exception as exc:
            QMessageBox.critical(self, "Save failed", str(exc))
            return
        QMessageBox.information(self, "Save log", f"Log saved to:\n{path}")

    # ── Results ───────────────────────────────────────────────────────

    def _save_results(self):
        if not self._results_text:
            QMessageBox.information(self, "Save results",
                                    "Results are empty — nothing to save.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save results", "", "Output files (*.out);;All files (*.*)")
        if not path:
            return
        try:
            Path(path).write_text("\n".join(self._results_text) + "\n", encoding="utf-8")
        except Exception as exc:
            QMessageBox.critical(self, "Save failed", str(exc))
            return
        QMessageBox.information(self, "Save results", f"Results saved to:\n{path}")

    def _table_sections(self):
        return [(f"{card['kind']}_{card['id']}", card['rows'], card['units'])
                for card in self._results_cards if card['rows']]

    def _on_save_tables(self):
        sections = self._table_sections()
        if not sections:
            QMessageBox.information(self, "Save tables", "No remaining result tables to export.")
            return
        filename, filt = QFileDialog.getSaveFileName(
            self, "Save result tables", str(Path.home()),
            "LaTeX table rows (*.tex);;CSV files (*.csv)",
            options=QFileDialog.Option.DontUseNativeDialog)
        if not filename:
            return
        ext = Path(filename).suffix.lower()
        if ext not in (".tex", ".csv"):
            ext = ".tex" if "tex" in filt.lower() else ".csv"
        base = str(Path(filename).with_suffix(""))
        written = []
        try:
            for name, rows, units in sections:
                path = f"{base}_{name}{ext}"
                save_results_table(rows, path, units=units)
                written.append(path)
                # Keep acceptance and budget context alongside numeric table exports.
                metadata = [{"label": label,
                             **{key: value for key, value in row.items()
                                if key not in ('s_u', 's_w')}} for label, row in rows]
                Path(f"{base}_{name}_status.json").write_text(
                    json.dumps(metadata, indent=2, default=str), encoding="utf-8")
                card = next(item for item in self._results_cards if f"{item['kind']}_{item['id']}" == name)
                if card.get('length_scan'):
                    scan_path = f'{base}_{name}_L_scan.json'
                    Path(scan_path).write_text(json.dumps(card['length_scan'], indent=2, default=str), encoding='utf-8')
                    written.append(scan_path)
        except Exception as exc:
            QMessageBox.critical(self, "Save failed", str(exc))
            return
        QMessageBox.information(self, "Save tables", "Tables saved to:\n" + "\n".join(written))

    def _register_result_card(self, widget, kind, text_start, rows=(), units=""):
        self._result_counter += 1
        card = dict(id=self._result_counter, kind=kind, widget=widget,
                    text=list(self._results_text[text_start:]),
                    rows=deepcopy(list(rows)), units=units,
                    context=self._result_context())
        self._results_cards.append(card)
        if hasattr(widget, "result_header"):
            widget.result_header.close_requested.connect(
                lambda: self._remove_result_card(card['id']))
        self._results_inner.adjustSize()

    def _remove_result_card(self, card_id):
        card = next((item for item in self._results_cards if item['id'] == card_id), None)
        if card is None:
            return
        self._results_layout.removeWidget(card['widget'])
        card['widget'].deleteLater()
        self._results_cards.remove(card)
        self._results_text = [line for item in self._results_cards for line in item['text']]
        for attr in ('_cmos_results_widget', '_design_results_widget',
                     '_verify_results_widget', '_lut_results_widget'):
            if getattr(self, attr) is card['widget']:
                setattr(self, attr, None)
        self._results_inner.adjustSize()

    def _clear_all_results(self):
        while self._results_layout.count():
            item = self._results_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._results_text.clear()
        self._results_cards.clear()
        self._verification_counter = 0
        self._cmos_results_widget = self._design_results_widget = None
        self._verify_results_widget = self._lut_results_widget = None

    def _replace_result_kind(self, kind):
        for card in list(self._results_cards):
            if card['kind'] == kind:
                self._remove_result_card(card['id'])

    def _show_results(self, prj):
        self._clear_all_results()
        units = getattr(prj, "units", "") or ""
        rms_budget = getattr(prj, "rms_noise", None)
        rms_concept = (prj.limits or {}).get("concept", {}).get("rms_w")
        title = "RMS weighted output noise:"
        w = _ResultCard(title)
        g = QGridLayout(w)
        g.setContentsMargins(8, 8, 8, 8)
        g.addWidget(w.result_header, 0, 0, 1, 5)
        self._results_text.append(title)

        def rms_text(value):
            if value is None:
                return "-"
            return f"{value:.2e} [{units}]" if units else f"{value:.2e}"

        columns = (
            ("Allocation r", _fmt_plain(getattr(prj, "r", None), "-")),
            ("Application limit", rms_text(rms_budget)),
            ("Structure RMS", rms_text(rms_concept)),
            ("Input-stage limit", rms_text(_budget_rms(prj, "input_noise_budget_squared"))),
            ("Total design limit", rms_text(_budget_rms(prj, "noise_ceiling_squared"))),
        )
        for col, (label, text) in enumerate(columns):
            header = QLabel(label)
            header.setAlignment(Qt.AlignCenter)
            header.setWordWrap(True)
            font = header.font()
            font.setBold(True)
            header.setFont(font)
            number = QLabel(text)
            number.setAlignment(Qt.AlignCenter)
            number.setWordWrap(True)
            if label == "Total design limit":
                tooltip = "Structure RMS and input-stage limit combined in quadrature; not measured RMS."
                header.setToolTip(tooltip)
                number.setToolTip(tooltip)
            g.setColumnStretch(col, 1)
            g.addWidget(header, 1, col)
            g.addWidget(number, 2, col)
            self._results_text.append(f"  {label}: {text}")
        self._results_layout.addWidget(w)
        self._results_layout.addStretch(1)
        self._register_result_card(w, "application", 0)

    def _run_summary_rows(self, length=None, context=None, include_resource_scope=False, design_params=None,
                          verification=False):
        app, process = self._app_params, self._cmos_params
        design = self._design_params if design_params is None else design_params
        scanning = scan_enabled(design)
        if context is None:
            context = dict(i_max=app.get('i_max'), a_max=app.get('a_max'),
                           vgs_min=process.get('vgs_min'), vgs_max=process.get('vgs_max'))
        if length is None and not scanning:
            length = design.get('l_spec')
        def value(number, unit):
            return 'Not constrained' if number is None else f'{number:.6g} {unit}'
        units = app.get('units', 'V')
        n_in = app.get('n_in', 1)
        rows = [('MOS model / corner', f"{process.get('mos_model', '-')} / {process.get('corner', '-')}"),
                (_MAX_RMS_LABEL, value(app.get('rms_noise'), units)),
                ('Noise power allocation r', f"{app.get('r', 1.0):.6g}"),
                ('Noise temperature T', value(app.get('temperature', 300.0), 'K')),
                ('Input stage N_in', 'Differential pair (N_in=2)' if n_in == 2 else 'Single device (N_in=1)'),
                ('f_min / f_max', f"{_fmt_num(app.get('f_min'))} / {_fmt_num(app.get('f_max'))} Hz")]
        if length is not None:
            rows.append(('L', value(length, 'm')))
        if scanning and not verification:
            rows.extend([('L scan range', f"{_fmt_num(design.get('scan_start'))} / {_fmt_num(design.get('scan_stop'))} m"),
                         ('L sampling', f"{design.get('scan_spacing')} / {design.get('scan_points')} points")])
        current_project = None if self._schematic_dirty else self.prj
        input_rms = _budget_rms(current_project, 'input_noise_budget_squared')
        if input_rms is not None:
            rows.append((_INPUT_RMS_LABEL, value(input_rms, units)))
        structure_rms = (getattr(current_project, 'limits', None) or {}).get('concept', {}).get('rms_w')
        if structure_rms is not None:
            rows.append((_STRUCTURE_RMS_LABEL, value(structure_rms, units)))
        for key, symbol, unit in (('i_max', 'I_spec', 'A'), ('a_max', 'A_spec (channel area)', 'm^2')):
            configured = app.get(key)
            applied = context.get(key) is not None and not (
                key == 'i_max' and context.get('current_limit_source') == 'simulation_range')
            rows.append((symbol, value(configured, unit) + (
                ' (not applied)' if configured is not None and not applied else '')))
        if context.get('source') == 'lut' and not verification:
            rows.append(('Scan I_min / I_max (per device)',
                f"[{context['scan_i_min']:.6g}, {context['scan_i_max']:.6g}] A"))
        lo, hi = context.get('vgs_min'), context.get('vgs_max')
        if not verification:
            rows.append(('|VGS| driving range', 'Not constrained' if lo is None else f'[{lo:.6g}, {hi:.6g}] V'))
        if not verification and self.prj is not None and self.prj.status.get('process') and length is not None:
            if lo is None:
                bounds = self.prj._inversion_bounds(length, reference=True)
            else:
                bounds = tuple(ekv_inversion_from_voltage(v, *self.prj._bias_args(length)) for v in (lo, hi))
            rows.append(('IC interval', f'[{bounds[0]:.5g}, {bounds[1]:.5g}]'))
        if include_resource_scope:
            rows.append(('Resource scope', 'I_spec and A_spec are total input-stage ceilings; '
                         'Ids, W, L and area are per device.'))
        return rows

    def _confirm_run_summary(self, length=None, design_params=None):
        sections = self._summary_sections(length=length, design_params=design_params,
                                           include_lut=False, include_resource_scope=False,
                                           include_saved_settings=True)
        if RunSummaryDialog(sections, self).exec() != QDialog.Accepted:
            return False
        if design_params is not None:
            self._design_params = deepcopy(design_params)
        self._design_summary_visible = bool(self._design_params)
        self._summary_length = length
        self._summary_context = None
        self._update_q1_summary()
        return True

    def _device_vgs_range(self):
        """Fitted Vgs range (vmin, vmax) for the current device.

        Prefers the values captured into _cmos_params; falls back to the
        device's lib .ini so that input files saved before VGS existed (or an
        'Execute design' run that never opened the CMOS dialog) still get the
        range. Returns (None, …) when no range is available.
        """
        p = self._cmos_params or {}
        vmin, vmax = p.get("vgs_min"), p.get("vgs_max")
        if vmin is not None and vmax is not None:
            return (vmin, vmax)
        bsim   = p.get("bsim_lib", "")
        model  = p.get("mos_model", "")
        corner = p.get("corner", "")
        if not (bsim and model and corner):
            return (vmin, vmax)
        try:
            abs_bsim = (_BASE_DIR / bsim).resolve()
            ini_path = abs_bsim.parent.parent / (abs_bsim.stem + ".ini")
            cp = configparser.ConfigParser()
            if not cp.read(str(ini_path)) or "devices" not in cp:
                return (vmin, vmax)
            for _name, raw in cp["devices"].items():
                data = json.loads(raw)
                if (str(data.get("device", "")).lower() == str(model).lower()
                        and str(data.get("corner", "")).upper() == str(corner).upper()):
                    return (data.get("Vgs_min"), data.get("Vgs_max"))
        except Exception:
            pass
        return (vmin, vmax)

    def _algorithmic_l_range(self, settings=None):
        settings = self._design_params if settings is None else settings
        if not settings:
            return None
        try:
            scanning = scan_enabled(settings)
            lower = float(settings['scan_start'] if scanning else settings['l_spec'])
            upper = float(settings['scan_stop'] if scanning else settings['l_spec'])
            process_lower = getattr(self.prj, 'l_min', self._cmos_params.get('l_min', 0.))
            process_upper = getattr(self.prj, 'l_max', self._cmos_params.get('l_max', math.inf))
            if (not all(math.isfinite(value) for value in (lower, upper)) or
                    lower <= 0 or not process_lower <= lower <= upper <= process_upper or
                    (scanning and lower == upper)):
                return None
            return lower, upper
        except (KeyError, TypeError, ValueError):
            return None

    def _discard_lut_window(self):
        window = self._design_space_window
        if window is not None:
            window._discarded = True
            window.close()
            # Keep the signal receiver alive until its in-flight worker finishes.
            if window._sigs is None:
                window.deleteLater()
            self._design_space_window = None

    def _fitting_geometry(self):
        process = self._cmos_params
        try:
            bsim = (_BASE_DIR / process['bsim_lib']).resolve()
            config = configparser.ConfigParser()
            config.read(bsim.parent.parent / (bsim.stem + '.ini'))
            for raw in config['devices'].values():
                device = json.loads(raw)
                if (str(device.get('device', '')).lower() != str(process['mos_model']).lower() or
                        str(device.get('corner', '')).upper() != str(process['corner']).upper()):
                    continue
                values = {key: float(device[key]) for key in ('w_min', 'l_min', 'l_max')}
                if (all(math.isfinite(value) and value > 0 for value in values.values()) and
                        values['l_min'] <= values['l_max']):
                    return values
        except (KeyError, TypeError, ValueError, OSError, configparser.Error):
            pass
        return {}

    def _fitting_bias(self):
        """Read bias provenance for the selected fit, not the last converter session."""
        process = self._cmos_params
        try:
            source = Path(process['bsim_lib']).stem
            device, corner = process['mos_model'], process['corner']
            report = (_BASE_DIR / 'lib' / 'metadata' / f'{source}_{device}_{corner}' /
                      f'Fitted_parameters_{device}_{corner}.md')
            match = re.search(r'SignaturePayload\[gm\]\s*=\s*(\{[^\r\n]+\})\s*-->',
                              report.read_text(encoding='utf-8'))
            if not match:
                return {}
            payload = json.loads(match.group(1))
            if (payload['model_name'].lower() != device.lower() or payload['corner'].upper() != corner.upper() or
                    Path(payload['bsim_path']).stem.removesuffix('_wrapper').lower() != source.lower()):
                return {}
            channel = process.get('channel', getattr(self.prj, 'channel', '')).upper()
            if channel not in ('N', 'P'):
                return {}
            fit = payload['fitting_range']
            # The verifier takes magnitudes and reverses the signs for P-channel.
            vds, vbs = float(fit['vds']), float(fit['vbs'])
            vsb = -vbs if channel == 'N' else vbs
            if math.isfinite(vds) and vds > 0 and math.isfinite(vsb) and vsb >= 0:
                return dict(vds=vds, vsb=0.0 if vsb == 0 else vsb)
        except (KeyError, TypeError, ValueError, OSError):
            pass
        return {}

    @staticmethod
    def _vgs_out_of_range(val, vgs_range) -> bool:
        """True when val lies outside the fitted Vgs range (vmin, vmax).

        Returns False when the range is unknown (e.g. an ini without VGS data).
        """
        if not vgs_range:
            return False
        vmin, vmax = vgs_range
        if vmin is None or vmax is None:
            return False
        try:
            v = float(val)
        except (TypeError, ValueError):
            return False
        return v < float(vmin)-1e-9 or v > float(vmax)+1e-9

    def _make_results_table(self, hdr_text: str, col_defs: list,
                            data_rows: list, keys: list,
                            on_activate=None, vgs_range=None) -> QWidget:
        """Build a QTableWidget results block.

        Label and numeric columns keep their content width, with horizontal
        scrolling on narrow panels. When on_activate is given, rows are selectable and
        double-click / right-click opens the verify window.
        """
        bold = QFont()
        bold.setBold(True)
        mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        w = _ResultCard(hdr_text)
        vb = QVBoxLayout(w)
        vb.setContentsMargins(8, 12, 8, 8)
        vb.setSpacing(4)
        vb.addWidget(w.result_header)
        if on_activate is not None:
            hint = QLabel("Double-click or right-click a row to verify that design point.")
            hint.setStyleSheet("color: gray; font-style: italic;")
            vb.addWidget(hint)
        table = QTableWidget(len(data_rows), len(col_defs))
        table.setHorizontalHeader(MathHeader(table))
        table.setFont(mono)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        if on_activate is not None:
            table.setSelectionBehavior(QTableWidget.SelectRows)
            table.setSelectionMode(QTableWidget.SingleSelection)
        else:
            table.setSelectionMode(QTableWidget.NoSelection)
        col_labels = [f"{name}\n{unit}" if unit else name for name, unit in col_defs]
        table.setHorizontalHeaderLabels(col_labels)
        for r, (label, row_data) in enumerate(data_rows):
            item0 = QTableWidgetItem(label)
            item0.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter
                                   if col_defs[0][0] == 'Strategy' else Qt.AlignCenter)
            item0.setToolTip(label)
            if on_activate is not None:
                item0.setData(Qt.UserRole, row_data)
            table.setItem(r, 0, item0)
            for c, key in enumerate(keys):
                val = row_data.get(key) if isinstance(row_data, dict) else None
                try:
                    num = float(val)
                    text = f"{num:+.2f}" if key == 'rms_error_percent' else f"{num:.2e}"
                except (TypeError, ValueError):
                    num = None
                    text = str(val) if val is not None else "—"
                missing_capacitance = key in ('c_iss', 'f_t') and (num is None or not math.isfinite(num))
                if missing_capacitance:
                    text = '/'
                cell = QTableWidgetItem(text)
                cell.setTextAlignment(Qt.AlignCenter)
                if key in ('c_iss', 'f_t'):
                    detail = row_data.get('capacitance_detail', '')
                    if missing_capacitance:
                        detail = detail or 'Not available. DC and noise verification are evaluated independently.'
                    if detail:
                        cell.setToolTip(detail)
                if key == 'display_status':
                    cell.setToolTip(row_data.get('status_detail', ''))
                    cell.setForeground(QColor('green' if text == 'Success' else
                                              '#d9b44a' if text == 'Check VGS' else 'red'))
                if key == "vgs" and row_data.get('vgs_pass') is False:
                    cell.setForeground(QColor('#d9b44a'))
                # An RMS above the budget marks an out-of-spec solution
                # (e.g. after clipping to the technology limits).
                if key == 'rms_w' and row_data.get('budget_pass') is False:
                    cell.setForeground(QColor("red"))
                table.setItem(r, c + 1, cell)
        table.resizeColumnsToContents()
        table.resizeRowsToContents()
        hh = table.horizontalHeader()
        hh.setDefaultAlignment(Qt.AlignCenter)
        hh.setStretchLastSection(False)
        hdr_font = QFont(mono)
        hdr_font.setBold(True)
        hh.setFont(hdr_font)
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        for c in range(1, len(col_defs)):
            hh.setSectionResizeMode(c, QHeaderView.Fixed)
        # Fix height to content so no empty rows appear.
        header_h = max(hh.sizeHint().height(), table.fontMetrics().height()*2+12)
        hh.setFixedHeight(header_h)
        content_h = (header_h + sum(table.rowHeight(r) for r in range(table.rowCount()))
                     + table.horizontalScrollBar().sizeHint().height() + 4)
        table.setFixedHeight(content_h)
        if on_activate is not None:
            table.cellDoubleClicked.connect(
                lambda row, _col: on_activate(table.item(row, 0).data(Qt.UserRole)))
            table.setContextMenuPolicy(Qt.CustomContextMenu)
            table.customContextMenuRequested.connect(
                lambda pos: self._design_row_context_menu(table, pos, on_activate))
        vb.addWidget(table)
        return w

    def _design_row_context_menu(self, table: QTableWidget, pos, on_activate) -> None:
        row = table.rowAt(pos.y())
        if row < 0:
            return
        table.selectRow(row)
        row_data = table.item(row, 0).data(Qt.UserRole)
        menu = QMenu(self)
        act = menu.addAction("Verify design…")
        act.triggered.connect(lambda: on_activate(row_data))
        menu.exec(table.viewport().mapToGlobal(pos))

    def _result_context(self):
        path = self._app_params.get('slicap_sch', '')
        return (id(self.prj), getattr(self.prj, 'mos_model', None),
                getattr(self.prj, 'corner', None), str(self._cmos_params),
                schematic_token(_BASE_DIR/path) if path else None, self._app_params.get('nullor'))

    def _plot_snapshot(self, prj):
        return dict(ver_results=deepcopy(getattr(prj, 'ver_results', {}) or {}),
                    params=deepcopy(getattr(prj, 'params', {}) or {}),
                    verify_params=deepcopy(self._verify_params),
                    verified_status=(getattr(prj, 'status', {}) or {}).get('verified'),
                    units=getattr(prj, 'units', ''), mos_model=prj.mos_model, corner=prj.corner,
                    strategy_label=_strategy_tag(self._verify_strategy_label or 'Custom design'),
                    verification_index=self._verification_counter)

    def _plot_candidates(self):
        def available(data):
            return any((data['ver_results'].get(engine) or {}).get(key) is not None
                       for _, _, engine, key in PlotSpectraWindow._SPECTRA)

        candidates = []
        for card in reversed(self._results_cards):
            data = card.get('plot_data')
            if card['context'] != self._result_context() or not data or not available(data):
                continue
            p = data['params']
            label = (f"{_plot_origin(data)}_L={_fmt_num(p.get('L'), '-')} m; "
                     f"W={_fmt_num(p.get('W', 0)*p.get('M', 1))} m; "
                     f"Ids={_fmt_num(p.get('ID'), '-')} A")
            candidates.append((label, data))
        return candidates

    def _project_for_plot(self, data):
        # Isolate historical spectra and labels from the current live design.
        project = copy(self.prj)
        project.ver_results = deepcopy(data['ver_results'])
        project.params = deepcopy(data['params'])
        # A surviving trace remains plottable after an aborted verification.
        status = data['verified_status'] if data['verified_status'] is not None else False
        project.status = dict(project.status, verified=status)
        project.units, project.mos_model, project.corner = data['units'], data['mos_model'], data['corner']
        if getattr(project, 'nn_cir', None) is not None:
            project.nn_cir = copy(project.nn_cir)
            project.nn_cir.title = f"{_plot_origin(data)}; {project.nn_cir.title}"
        project.fig_spectra = None
        return project

    def _verification_candidates(self):
        candidates, seen = [], set()
        context = self._result_context()
        sources = {'design': 'Algorithmic', 'lookup': 'LUT', 'limits': 'Noise assessment'}
        for card in reversed(self._results_cards):
            if card['kind'] not in sources or card['context'] != context:
                continue
            if card['kind'] in seen:
                continue
            seen.add(card['kind'])
            for label, row in card['rows']:
                try:
                    width, length, current = (float(row[key]) for key in ('w', 'l', 'id'))
                except (KeyError, TypeError, ValueError):
                    continue
                if not all(math.isfinite(value) for value in (width, length, current)) or width <= 0 or length <= 0 or current == 0:
                    continue
                strategy = _strategy_tag(row.get('strategy_label', label))
                candidate = deepcopy(row)
                candidate['strategy_label'] = strategy
                candidate['verification_source'] = card['kind']
                suffix = ''
                if card['kind'] == 'limits':
                    if not math.isclose(length, self.prj.l_min, rel_tol=1e-9, abs_tol=1e-18):
                        continue
                    candidate['verification_strategy'] = 1
                    suffix = ' (with minimum length)'
                source = '' if card['kind'] == 'limits' else f" [{sources[card['kind']]}]"
                candidates.append((f"{candidate['strategy_label']}{suffix}{source}", candidate))
        order = ['Noise assessment'] + [_strategy_tag(label) for label, _ in DESIGN_STRATEGIES]
        return sorted(candidates, key=lambda item: (
            ('limits', 'design', 'lookup').index(item[1]['verification_source']),
            order.index(item[1]['strategy_label']) if item[1]['strategy_label'] in order else len(order)))

    def _open_verify_from_row(self, row_data: dict) -> None:
        if not row_data:
            return
        VerifyDesignWindow(self, selected_row=row_data)

    def _present_rows(self, prj, kind, title, rows, verify=False, reference=False):
        units = getattr(prj, "units", "") or ""
        iap_definition = ('IAP = N_in^2 |Ids| W L; stage current = N_in |Ids|; stage area = N_in W L. '
                          'Ids, W, L and area = W L are per device; voltages follow each model\'s polarity convention.')
        rows = deepcopy(rows)
        ceiling = _budget_rms(prj, 'noise_ceiling_squared')
        col_defs = [("Strategy" if kind in ("design", "lookup") else "Result", ""),
                    ("RMS", f"[{units}]"),
                    ("Ids / device", "[A]"), ("Area / device", "[m^2]"), ("W / device", "[m]"),
                    ("L", "[m]"), ("IAP / stage", "[A m^2]"), ("Vgs", "[V]"), ("IC", ""),
                    ("gm", "[S]"), ("gm / |Ids|", "[1/V]"),
                    ("ciss", "[F]"),
                    ("fT", "[Hz]"), ("Noise assessment" if reference else "Status", "")]
        keys = ['rms_w', 'id', 'area', 'w', 'l', 'wli', 'vgs',
                'ic', 'g_m', 'gm_id', 'c_iss', 'f_t', 'display_status']
        if kind == 'verify':
            col_defs.insert(2, ('RMS error', '[%]'))
            keys.insert(1, 'rms_error_percent')
        for label, row in rows:
            if kind in ('design', 'lookup', 'limits'):
                row['strategy_label'] = _strategy_tag(row.get('strategy_label', label))
                row['verification_source'] = kind
            if ceiling is not None:
                row.setdefault('noise_ceiling_squared', ceiling**2)
            n_in = row.get('n_in', getattr(prj, 'n_in', 1))
            if row.get('w') is not None and row.get('l') is not None:
                row['area'] = row['w'] * row['l']
                if row.get('id') is not None:
                    row['wli'] = n_in**2 * abs(row['id']) * row['area']
            if row.get('g_m') is not None and row.get('id'):
                row['gm_id'] = row['g_m'] / abs(row['id'])
            elif row.get('gm_id') is not None:
                row['gm_id'] = abs(row['gm_id'])
            if row.get('id') is None:
                row.setdefault('display_status', 'DC bias failed' if row.get('dc_success') is False else
                               'Evaluation unavailable' if kind == 'verify' else 'No candidate')
            elif 'display_status' not in row:
                failures = []
                is_reference = reference or row.get('reference') is True
                if row.get('dc_success') is False:
                    failures.append('DC bias failed')
                if not is_reference and row.get('budget_pass') is False:
                    failures.append('Noise budget exceeded')
                if not is_reference and row.get('vgs_pass') is False:
                    failures.append('Outside driving range')
                if not is_reference and row.get('model_feasible') is False:
                    failures.append('Reduced-model infeasible')
                if row.get('current_budget_pass') is False:
                    failures.append('Current upper bound exceeded')
                if row.get('area_budget_pass') is False:
                    failures.append('Area upper bound exceeded')
                rms = row.get('rms_w')
                if rms is None or not math.isfinite(rms):
                    failures.append('Noise evaluation unavailable')
                row['display_status'] = '; '.join(failures) or (
                    'Reference assessment; not budget-constrained' if is_reference else
                    'Evaluated; compare RMS error' if kind == 'verify' else
                    'Reduced-model feasible; verify BSIM' if row.get('model_feasible') is True else
                    'Candidate; verify BSIM')
            if row.get('resource_constraints_applied') is False:
                row['display_status'] += '; resource-unconstrained'
            row['display_status'], row['status_detail'] = _compact_result_status(
                row, reference=reference or row.get('reference') is True, units=units)
        if kind in ('design', 'lookup', 'limits'):
            rows = [(row['strategy_label'], row) for _, row in rows]
        text_start = len(self._results_text)
        self._results_text.extend(['', title, ' | '.join(name for name, _ in col_defs)])
        if kind in ('design', 'lookup'):
            self._results_text.append(iap_definition)
        for label, row in rows:
            self._results_text.append(label + ' | ' + ' | '.join(
                _fmt_num(row.get(key), '-') for key in keys))
        self._log_append('\n'+title+'\n'+'\n'.join(
            f"{label}: {row['display_status']}\n{row['status_detail']}" for label, row in rows))
        # A historical result must not silently be verified against a changed process.
        context = self._result_context()
        def activate(row):
            now = self._result_context()
            if now != context:
                QMessageBox.warning(self, "Historical result", "The process/application has changed. "
                                    "Rerun this design before verification.")
                return
            self._open_verify_from_row(row)
        w = self._make_results_table(title, col_defs, rows, keys,
            on_activate=activate if verify else None,
            vgs_range=None if reference else self._device_vgs_range())
        if kind in ('design', 'lookup'):
            lowest = next((row for label, row in rows if label == 'Lowest noise'), {})
            minimum = lowest.get('rms_w')
            over_budget = (isinstance(minimum, (int, float)) and math.isfinite(minimum) and
                           ceiling is not None and minimum > ceiling*(1+1e-9))
            missing = any(row.get('id') is None for _, row in rows)
            guidance = ''
            if over_budget:
                guidance = ('No noise-feasible design was found in this search.\n'
                    f'The lowest predicted RMS output noise ({_fmt_num(minimum)} {units})\n'
                    f'exceeds the allocated RMS ceiling ({_fmt_num(ceiling)} {units}).\n'
                    'Adjust the input parameters or change L / the L scan range.')
            elif missing:
                guidance = ('One or more strategies have no feasible candidate in this search.\n'
                    'Review the noise and resource limits, input parameters, or L / the L scan range.\n'
                    'See each Status tooltip and the logs for the specific reason.')
            if guidance:
                w.setToolTip(guidance)
                for child in w.findChildren(QWidget):
                    child.setToolTip('\n'.join(filter(None, (child.toolTip(), guidance))))
                table = w.findChild(QTableWidget)
                for r in range(table.rowCount()):
                    for c in range(table.columnCount()):
                        cell = table.item(r, c)
                        cell.setToolTip('\n'.join(filter(None, (cell.toolTip(), guidance))))
                for c in range(table.columnCount()):
                    table.horizontalHeaderItem(c).setToolTip(guidance)
                self._log_append('\n'+guidance)
        if kind == 'verify':
            table = w.findChild(QTableWidget)
            device_rows = [r for r, (label, _) in enumerate(rows) if label.startswith('NGspice M')]
            if len(device_rows) == 2 and device_rows[1] == device_rows[0]+1:
                first, second = device_rows
                for key in ('rms_w', 'rms_error_percent', 'display_status'):
                    column = keys.index(key)+1
                    if rows[first][1].get(key) == rows[second][1].get(key):
                        table.setSpan(first, column, 2, 1)
                        cell = table.item(first, column)
                        cell.setToolTip(cell.toolTip()+'\nShared output-noise result for M1 and M2.')
        if kind in ('design', 'lookup'):
            for _, row in rows:
                row['objective_definition'] = iap_definition
        self._results_layout.insertWidget(max(0, self._results_layout.count() - 1), w)
        self._register_result_card(w, kind, text_start, rows, units)
        return w

    def _show_cmos_results(self, prj):
        search = prj.limits.get('technology_search', {})
        title = (f"Technology noise assessment: {prj.mos_model} {prj.corner}; "
                 f"L_min={_fmt_num(prj.l_min)} m; IC "
                 f"[{_fmt_num(search.get('lower'))}, {_fmt_num(search.get('upper'))}]. "
                 "Driving voltage and resource budgets are not applied.")
        row = deepcopy(prj.limits.get('rms_min_technology') or {})
        status = getattr(prj, 'strategy_status', {}).get('rms_min_technology', {})
        if row.get('id') is None and status:
            row['display_status'] = status.get('status', 'no_candidate') + ': ' + status.get('reason', '')
        elif row.get('model_noise_pass') is False:
            row['display_status'] = 'Budget not met in the reference IC interval; other searches remain available'
        elif row.get('model_noise_pass') is True:
            row['display_status'] = 'Reference estimate meets allocated noise budget'
        rows = [("1 Minimum reference noise estimate", row)]
        self._cmos_results_widget = self._present_rows(prj, 'limits', title, rows,
                                                     verify=True, reference=True)

    def _show_design_results(self, prj):
        run = self._design_run if self._design_run_context == self._result_context() else None
        scanning = run is not None and scan_enabled(run['settings'])
        if scanning:
            settings = run['settings']
            title = (f"Algorithmic automation: L-scan designs; {prj.mos_model} {prj.corner}; "
                     f"L [{_fmt_num(settings['scan_start'])}, {_fmt_num(settings['scan_stop'])}] m; "
                     f"{settings['scan_spacing']}; {settings['scan_points']} sampled lengths.")
        else:
            lower, upper = prj._inversion_bounds(prj.l_spec)
            title = (f"Algorithmic automation: Fixed-length designs; {prj.mos_model} {prj.corner}; "
                 f"L={_fmt_num(prj.l_spec)} m; I_spec={_fmt_num(prj.i_max, 'unset')} A; "
                 f"A_spec={_fmt_num(prj.a_max, 'unset')} m^2 (total input stage); "
                 f"N_in={getattr(prj, 'n_in', 1)}; "
                 f"IC [{_fmt_num(lower)}, {_fmt_num(upper)}].")
        rows = []
        results = run['results'] if run is not None else prj.results
        statuses = run['statuses'] if run is not None else prj.strategy_status
        for label, key in DESIGN_STRATEGIES:
            row = deepcopy(results.get(key) or {})
            status = statuses.get(key, {})
            if 'model_feasible' in status:
                row.setdefault('model_feasible', status['model_feasible'])
            if 'reference' in status:
                row.setdefault('reference', status['reference'])
            if row.get('id') is None and status:
                row['display_status'] = status.get('status', 'no_candidate') + ': ' + status.get('reason', '')
            rows.append((label, row))
        self._replace_result_kind('design')
        self._design_results_widget = self._present_rows(prj, 'design', title, rows, verify=True)
        if scanning:
            card = self._results_cards[-1]
            card['length_scan'] = deepcopy(run)

    def _accept_design_run(self, run):
        self._design_run, self._design_run_context = run, self._result_context()
        self._design_summary_visible = True
        self._summary_length = None if scan_enabled(run['settings']) else run['settings']['l_spec']
        self._summary_context = None
        self._show_design_results(self.prj)
        self._update_q1_summary()

    def _show_verify_results(self, prj):
        p = prj.params or {}
        self._verification_counter += 1
        bias = ''.join(f'{label}={_fmt_num(p[key])} V; '
                       for key, label in (('VDS', 'Vds'), ('VSB', 'Vsb')) if p.get(key) is not None)
        title = (f"{_circled_number(self._verification_counter)} Verification: "
                 f"{_strategy_tag(self._verify_strategy_label or 'Custom design')}; {prj.mos_model} {prj.corner}; "
                 f"W={_fmt_num(p.get('W', 0)*p.get('M', 1))} m; "
                 f"L={_fmt_num(p.get('L'))} m; Ids={_fmt_num(p.get('ID'))} A/device; "
                 f"{bias}N_in={getattr(prj, 'n_in', 1)}.")
        rows = [('SLiCAP', prj.ver_results.get('SLiCAP') or {})]
        result = prj.ver_results.get('NGspice') or {}
        if result.get('devices'):
            rows.extend((f'NGspice {device["name"]}', dict(result, **device))
                        for device in result['devices'])
        else:
            rows.append(('NGspice', result))
        self._verify_results_widget = self._present_rows(prj, 'verify', title, rows)
        self._results_cards[-1]['plot_data'] = self._plot_snapshot(prj)

    def _show_lut_results(self, prj):
        results = getattr(prj, 'lut_results', None) or {}
        if not results:
            return
        context = prj.lut_search_context
        title = (f"LUT design results: {prj.mos_model} {prj.corner}; "
                 f"I [{context['i_range'][0]:.3g}, {context['i_range'][1]:.3g}] A; "
                 f"W [{context['w_range'][0]:.3g}, {context['w_range'][1]:.3g}] m; "
                 f"L [{context['l_range'][0]:.3g}, {context['l_range'][1]:.3g}] m.")
        rows = []
        for label, key in DESIGN_STRATEGIES:
            row = deepcopy(results.get(key) or {})
            status = getattr(prj, "lut_strategy_status", {}).get(key, {})
            if 'model_feasible' in status:
                row.setdefault('model_feasible', status['model_feasible'])
            if 'reference' in status:
                row.setdefault('reference', status['reference'])
            if row.get('id') is None and status:
                row['display_status'] = status['status'] + ': ' + status['reason']
            rows.append((label, row))
        self._replace_result_kind('lookup')
        self._lut_results_widget = self._present_rows(prj, 'lookup', title, rows, verify=True)

    # ── Button handlers ───────────────────────────────────────────────

    def _on_application_data(self):
        ApplicationDataWindow(self)

    def _step_done(self, key: str) -> bool:
        """True when the current prj has actually completed step `key`.

        Gates on the live prj.status rather than the status label, so a stale
        "OK" label left over from a previous prj (after re-running an earlier
        step) can't open a dialog against a half-initialised prj.
        """
        return (not self._schematic_dirty and self.prj is not None and
                (getattr(self.prj, "status", None) or {}).get(key) is True)

    def _on_cmos_process(self):
        if not self._step_done("application"):
            QMessageBox.critical(self, "Step 1 incomplete",
                                 "Complete 'Edit application data' without errors first.")
            return
        CMOSProcessWindow(self).exec()

    def _on_design_space(self):
        if not self._step_done("process"):
            QMessageBox.critical(self, "CMOS process required",
                                 "Complete 'Edit CMOS process data' first.")
            return
        window = self._design_space_window
        if window is not None and window._prj is self.prj:
            window.show()
            window.raise_()
            window.activateWindow()
            return
        self._discard_lut_window()
        if self._lut_run is not None and self._lut_run['project'] is self.prj:
            self._design_space_window = DesignSpaceWindow(
                self, self._lut_run['settings'], lut=self._lut_run['data'])
            return
        self._configure_lut()

    def _configure_lut(self, window=None):
        if window is not None and window._prj is not self.prj:
            self._discard_lut_window()
            window = None
        dlg = LUTSettingsDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        self._lut_params = dict(dlg.config)
        self._lut_summary_visible = True
        self._lut_use_algorithmic_length = dlg.checks['use_algorithmic_length'].isChecked()
        self._update_q1_summary()
        self._lut_run = None
        if window is None:
            self._design_space_window = DesignSpaceWindow(self, dlg.config)
        else:
            window._settings = dict(dlg.config)
            window._start_lut()

    def _on_design_cs(self):
        if not self._step_done("process"):
            QMessageBox.critical(self, "Step 2 incomplete",
                                 "Complete 'Edit CMOS process data' without errors first.")
            return
        try:
            DesignCSWindow(self)
        except Exception:
            QMessageBox.critical(self, "Design CS stage", traceback.format_exc())

    def _on_verify_design(self):
        if not self._step_done("process"):
            QMessageBox.critical(self, "Process required",
                                 "Complete 'Edit CMOS process data' first.")
            return
        try:
            VerifyDesignWindow(self)
        except Exception:
            QMessageBox.critical(self, "Verify design", traceback.format_exc())

    def _on_plot_results(self):
        # Plotting depends only on whether verification spectra exist, NOT on the
        # verify step's pass/fail status: an SLiCAP-verified design can still be
        # plotted even when NGspice verification failed (its error is reported by
        # the verify step itself).
        if self.prj is None:
            QMessageBox.critical(self, "Verify design first",
                                 "Run 'Select and verify design' first.")
            return
        if not self._plot_candidates():
            QMessageBox.critical(self, "Nothing to plot",
                                 "No verification spectra are available.\n"
                                 "Run 'Select and verify design' first.")
            return
        PlotSpectraWindow(self)

    def _on_execute_design(self):
        if not self._app_params:
            QMessageBox.warning(self, "No data", "Load input data first.")
            return
        self._check_schematic(self._app_params.get('slicap_sch', ''), self._execute_design_checked)

    def _execute_design_checked(self):
        if not self._confirm_run_summary(length=self._design_params.get('l_spec')):
            return
        self._prepare_analysis_source()
        self._pending_design_run = None
        design_steps = 1 if self._cmos_params and self._design_params else 0
        if scan_enabled(self._design_params):
            try:
                lengths = length_plan(self._design_params, self._cmos_params['l_min'], self._cmos_params['l_max'])
            except (KeyError, TypeError, ValueError) as exc:
                QMessageBox.warning(self, 'Invalid L scan', str(exc))
                return
            design_steps = len(lengths)
        self._exec_design_offset = 1 + int(bool(self._cmos_params))
        self._exec_progress.setRange(0, self._exec_design_offset + design_steps)
        self._exec_progress.setValue(0)
        self._exec_progress.show()
        self._exec_btn.setEnabled(False)
        for lbl in (self._status_lbl, self._cmos_status_lbl, self._design_status_lbl, self._lut_status_lbl,
                    self._verify_status_lbl, self._plot_status_lbl):
            lbl.setText("")
            lbl.setStyleSheet("")
        self._log_set("")
        _pre_thread_cleanup()
        sigs = _WorkerSignals()
        self._worker_sigs = sigs
        _lbls = {"app":    self._status_lbl,        "cmos":   self._cmos_status_lbl,
                 "design": self._design_status_lbl}
        sigs.exec_status.connect(lambda g, step, ok: g._exec_set_status(_lbls[step], ok))
        sigs.design_progress.connect(lambda done, total, length:
            self._exec_progress.setValue(self._exec_design_offset + done))
        sigs.exec_done.connect(
            lambda g, prj, log, ok1, ok2, ok3:
                g._exec_done(prj, log, ok1, ok2, ok3))
        threading.Thread(target=MOSDesignGUI._execute_worker,
                         args=(self, sigs), daemon=True).start()

    @staticmethod
    def _execute_worker(gui, sigs):
        buf = io.StringIO()
        old_cwd = os.getcwd()
        prj = None
        ok1 = ok2 = ok3 = False
        gui._pending_design_run = None
        try:
            with redirect_stdout(buf):
                os.chdir(_BASE_DIR)
                sl.initProject("MOS design", report_dirs=False)
                _ctor_keys = {"slicap_sch", "f_min", "f_max", "points", "rms_noise", "nullor",
                              "i_max", "a_max", "r", "n_in", "temperature"}
                app_params = {k: v for k, v in gui._app_params.items() if k in _ctor_keys}
                app_params["filters"] = gui.filters
                prj = MOSdesignProject(**app_params)
            ok1 = prj.status.get("application") is True
        except Exception:
            buf.write("\n" + traceback.format_exc())
        finally:
            os.chdir(old_cwd)
        sigs.exec_status.emit(gui, "app", ok1)
        if not ok1:
            sigs.exec_done.emit(gui, prj, buf.getvalue(), ok1, ok2, ok3)
            return
        if gui._cmos_params:
            try:
                with redirect_stdout(buf):
                    prj.select_mos_process(**gui._cmos_params)
                ok2 = prj.status.get("process") is True
            except Exception:
                buf.write("\n" + traceback.format_exc())
            sigs.exec_status.emit(gui, "cmos", ok2)
            if not ok2:
                sigs.exec_done.emit(gui, prj, buf.getvalue(), ok1, ok2, ok3)
                return
        if ok2 and gui._design_params:
            try:
                with redirect_stdout(buf):
                    gui._pending_design_run = run_length_design(prj, gui._design_params, sigs.design_progress.emit)
                ok3 = (gui._pending_design_run['has_results'] if scan_enabled(gui._design_params)
                       else prj.status.get("design") is True)
            except Exception:
                buf.write("\n" + traceback.format_exc())
            sigs.exec_status.emit(gui, "design", ok3)
        sigs.exec_done.emit(gui, prj, buf.getvalue(), ok1, ok2, ok3)

    def _exec_done(self, prj, log_text, ok1, ok2, ok3):
        self._worker_sigs = None
        self._exec_btn.setEnabled(True)
        if log_text:
            self._log_set(log_text)
        if prj is None:
            self._show_exception_popup()
            return
        self.prj = prj
        if self._reject_changed_schematic():
            return
        self._discard_lut_window()
        self._lut_run = None
        units = getattr(prj, "units", None)
        if units:
            self._app_params["units"] = units
        if ok1:
            self._show_results(prj)
            self._set_schematic_source(self._app_params.get('slicap_sch', ''))
        if ok2:
            self._show_cmos_results(prj)
        if self._pending_design_run is not None:
            self._accept_design_run(self._pending_design_run)
        self._update_q1_summary()
        # LUT, verification and spectra are explicit user actions.
        failed = (
            (not ok1)
            or (bool(self._cmos_params) and not ok2)
            or (ok2 and bool(self._design_params) and not ok3)
        )
        if failed:
            if getattr(prj, "errors", 0):
                self._show_error_popup(prj)              # logical/design errors
            else:
                self._show_exception_popup()            # hard exception in a step
            return

        self._exec_progress.setValue(self._exec_progress.maximum())

    def _on_save_ini(self):
        if not self._app_params:
            QMessageBox.information(self, "Nothing to save",
                                    "Edit application data first.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save input data", str(picker_directory(_BASE_DIR, 'case_ini_dir')),
            "INI files (*.ini);;All files (*)")
        if not path:
            return
        try:
            save_ini(
                path,
                self._app_params,
                self.filters,
                self._cmos_params or None,
                self._design_params or None,
                {key: self._verify_params[key] for key in ('vds', 'vsb')
                 if self._verify_params.get(key) not in (None, '')} or None,
                self._lut_params or None,
            )
            gui_settings = {}
            if self._lut_use_algorithmic_length is not None:
                gui_settings['lut_use_algorithmic_length'] = str(self._lut_use_algorithmic_length)
            if gui_settings:
                cfg = configparser.ConfigParser()
                cfg.read(path)
                cfg['gui'] = gui_settings
                with open(path, 'w', encoding='utf-8') as stream:
                    cfg.write(stream)
        except Exception as exc:
            QMessageBox.critical(self, "Save failed", str(exc))

    def _on_load_ini(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Load input data", str(picker_directory(_BASE_DIR, 'case_ini_dir')),
            "INI files (*.ini);;All files (*)")
        if not path:
            return
        try:
            try:
                data = load_ini(path)
            except LegacyCurrentConfigError:
                answer = QMessageBox.question(
                    self, "Convert fixed-current settings?",
                    "This file specifies a fixed current. Convert it explicitly to a "
                    "current upper bound? This changes the optimization problem. "
                    "The original file will not be modified.",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    return
                data = convert_fixed_current_ini(path)
            config = configparser.ConfigParser()
            config.read(path)
            lut_use_algorithmic_length = config.getboolean(
                'gui', 'lut_use_algorithmic_length', fallback=None)
        except Exception as exc:
            QMessageBox.critical(self, "Load failed", str(exc))
            return
        self._app_params    = data.get("application", {})
        self._analysis_source_token = None
        self._schematic_dirty = False
        self.filters        = data.get("filters", {})
        self._cmos_params   = data.get("process", {})
        self._design_params = deepcopy(data.get("design", {}))
        self._design_summary_visible = False
        self._design_run = None
        self._design_run_context = None
        self._pending_design_run = None
        self.prj = None
        self._verify_strategy_label = ''
        self._verify_params = {key: data['verify'][key] for key in ('vds', 'vsb')
                               if data.get('verify', {}).get(key) not in (None, '')}
        self._verify_context = None
        self._summary_length = None
        self._summary_context = None
        self._lut_params = deepcopy(data.get("lut", {}))
        self._lut_summary_visible = False
        self._lut_use_algorithmic_length = lut_use_algorithmic_length
        self._lut_run = None
        self._discard_lut_window()
        self._clear_all_results()
        for label in (self._status_lbl, self._cmos_status_lbl, self._design_status_lbl,
                      self._lut_status_lbl, self._verify_status_lbl, self._plot_status_lbl):
            label.clear()
            label.setStyleSheet('')
        self._update_q1_summary()
        self._set_schematic_source(self._app_params.get('slicap_sch', ''))

    def _exec_set_status(self, lbl: QLabel, ok: bool):
        lbl.setStyleSheet(f"color: {'green' if ok else 'red'}")
        lbl.setText("OK" if ok else "Failed")
        if ok:
            if lbl is self._status_lbl:
                self._exec_progress.setValue(1)
            elif lbl is self._cmos_status_lbl:
                self._exec_progress.setValue(2)
            elif lbl is self._design_status_lbl:
                self._exec_progress.setValue(self._exec_progress.maximum())

    # ── Summary ───────────────────────────────────────────────────────

    def _summary_sections(self, length=None, design_params=None, include_lut=True, include_resource_scope=True,
                          include_saved_settings=False):
        app, process = self._app_params, self._cmos_params
        common = dict(self._run_summary_rows(length=length, design_params=design_params,
                                             include_resource_scope=include_resource_scope))
        application = [('Schematic', Path(app['slicap_sch']).name if app.get('slicap_sch') else '-'),
                       ('Filters', ', '.join(self.filters) if self.filters else '(none)'),
                       ('Nullor', app.get('nullor') or '-')]
        application.extend((key, common[key]) for key in (
            _MAX_RMS_LABEL, 'Noise power allocation r', 'Noise temperature T', 'Input stage N_in', 'f_min / f_max',
            _INPUT_RMS_LABEL, _STRUCTURE_RMS_LABEL) if key in common)
        technology = [('MOS model / corner', common['MOS model / corner'])]
        if process:
            technology.extend([
                ('BSIM library', Path(process.get('bsim_lib', '')).name),
                ('W_f bounds', f"{_fmt_num(process.get('w_min'), '-')} / {_fmt_num(process.get('wf_max'), '-')} m"),
                ('L bounds', f"{_fmt_num(process.get('l_min'), '-')} / {_fmt_num(process.get('l_max'), '-')} m")])
        technology.append(('|VGS| driving range', common['|VGS| driving range']))
        resources = [(key, common[key]) for key in ('I_spec', 'A_spec (channel area)', 'Resource scope')
                     if key in common]
        algorithmic = [(key, common[key]) for key in ('L', 'L scan range', 'L sampling', 'IC interval')
                       if key in common] if self._algorithmic_l_range(design_params) is not None else []
        if not (include_saved_settings or self._design_summary_visible):
            algorithmic = []
        lut = self._lut_params
        lut_rows = []
        if lut and include_lut and (include_saved_settings or self._lut_summary_visible):
            bounds = self._algorithmic_l_range() if self._lut_use_algorithmic_length is not False else None
            def interval(axis, unit):
                lower, upper = bounds if axis == 'l' and bounds is not None else (lut.get(axis+'_min'), lut.get(axis+'_max'))
                return f"{_fmt_num(lower, '-')} / {_fmt_num(upper, '-')} {unit}"
            enabled = [name for name, key in (('I_spec', 'use_current_budget'), ('A_spec', 'use_area_budget')) if lut.get(key)]
            lut_rows = [('W range', interval('w', 'm')),
                        ('L range', interval('l', 'm')),
                        ('L source', 'Algorithmic automation' if bounds is not None else 'Local range'),
                        ('Ids range (per device)', interval('i', 'A')),
                        ('VGS bounds', 'Default IC interval' if lut.get('vgs_min') is None else interval('vgs', 'V')),
                        ('Sampling', ' / '.join(_fmt_plain(lut.get('points_'+axis), '-') for axis in ('w', 'i', 'l'))+' points/decade (W / Ids / L)'),
                        ('Resource limits', ', '.join(enabled) or 'None')]
        sections = []
        if app:
            sections.append(('Application', application))
        if process:
            sections.append(('CMOS process', technology))
        if any(app.get(key) is not None for key in ('i_max', 'a_max')):
            sections.append(('Resource limits', resources))
        if algorithmic:
            sections.append(('Algorithmic automation', algorithmic))
        if lut_rows:
            sections.append(('LUT', lut_rows))
        return sections

    def _update_q1_summary(self):
        _set_summary_sections(self._summary_content, self._summary_sections())
        self._design_space_btn.setEnabled(bool(self._cmos_params))


def main():
    _set_windows_app_id()
    app = QApplication([])
    app.setApplicationName("MOS Noise Design")
    if _APP_ICON_PATH.is_file():
        app.setWindowIcon(QIcon(str(_APP_ICON_PATH)))
    window = MOSDesignGUI()
    if _APP_ICON_PATH.is_file():
        window.setWindowIcon(QIcon(str(_APP_ICON_PATH)))
    window.show()
    from GUI.runtime.healthcheck import notify_ready
    QTimer.singleShot(150, notify_ready)
    app.exec()




if __name__ == "__main__":
    main()
