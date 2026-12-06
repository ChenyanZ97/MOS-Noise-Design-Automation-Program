#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Sat Apr 19 13:02:51 2025

@author: anton
"""

from GUI.runtime.paths import ROOT, RUNTIME, bootstrap
bootstrap()
import SLiCAP as sl
import os
import configparser
import json
import sympy as sp
import numpy as np
from scipy.optimize import brentq, minimize, minimize_scalar
from copy import deepcopy
from SLiCAP.SLiCAPprotos import _DEVICES
from SLiCAP.SLiCAPlex import _replaceScaleFactors
from time import time
import math
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Mapping
import ctypes
import io
import re
import shutil
import subprocess
import tempfile

# Numerical search and isolated simulator execution live with the design backend.
_IS_WINDOWS = os.name == "nt"

_IDENTIFIER = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*\Z")

class NgspiceRunError(RuntimeError):
    """A failed run, with its stage and retained diagnostic directory."""

    def __init__(self, message, *, stage, artifacts):
        self.stage = stage
        self.artifacts = Path(artifacts)
        super().__init__(f"ngspice {stage}: {message} (artifacts: {self.artifacts})")

@dataclass
class NgspiceResult:
    scale: np.ndarray
    vectors: dict[str, np.ndarray]
    artifacts: Path

    def scalars(self) -> dict[str, float]:
        """Return scalar values only for a single-row result."""
        if self.scale.shape != (1,) or any(v.shape != (1,) for v in self.vectors.values()):
            raise NgspiceRunError("scalars() requires exactly one row",
                                  stage="result", artifacts=self.artifacts)
        return {name: float(values[0]) for name, values in self.vectors.items()}

def _line(value):
    value = str(value)
    if not value.strip() or any(c in value for c in "\r\n;\x00"):
        raise ValueError("expected a nonempty, single ngspice expression")
    return value

def _pairs(values):
    return values.items() if isinstance(values, Mapping) else values or ()

def _console_executable(executable, project):
    configured = os.fspath(executable).strip()
    if not configured:
        raise ValueError("no ngspice executable configured")
    candidate = Path(configured).expanduser()
    if not candidate.is_absolute():
        local = project / candidate
        found = str(local) if local.is_file() else shutil.which(configured)
        if not found:
            raise ValueError(f"ngspice executable not found: {configured}")
        candidate = Path(found)
    if _IS_WINDOWS:
        if candidate.name.lower() == "ngspice.exe":
            candidate = candidate.with_name("ngspice_con.exe")
        if candidate.name.lower() != "ngspice_con.exe" or not candidate.is_file():
            raise ValueError("Windows requires ngspice_con.exe; install the console "
                             "sibling beside ngspice.exe or configure it explicitly. "
                             "The GUI executable will not be launched")
    if not candidate.is_file():
        raise ValueError(f"ngspice executable not found: {candidate}")
    return candidate.resolve()

def _windows_short_path(path):
    if _IS_WINDOWS:
        # Windows wrdata retains filename quotes, so require a space-free alias.
        buffer = ctypes.create_unicode_buffer(32768)
        get_short = ctypes.windll.kernel32.GetShortPathNameW
        get_short.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
        get_short.restype = ctypes.c_uint
        length = get_short(str(path), buffer, len(buffer))
        if 0 < length < len(buffer):
            path = Path(buffer.value)
    return path


def _spice_library_path(path):
    path = Path(path).resolve()
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return _windows_short_path(path).as_posix()


def _short_temp_path(path):
    path = _windows_short_path(path)
    if len(str(path / "out.dat")) >= 200:
        raise ValueError("OS temp path is too long for ngspice; configure a shorter TEMP directory")
    if any(c.isspace() or c in '\"\x00;$' for c in str(path)):
        raise ValueError("OS temp path cannot be represented safely in an ngspice command")
    return path

def _temporary_job():
    candidates = [None, Path(os.environ.get("SystemRoot", "C:/Windows")) / "Temp"] if _IS_WINDOWS else [None, Path("/tmp")]
    failures = []
    for parent in candidates:
        temporary = None
        try:
            temporary = tempfile.TemporaryDirectory(prefix="nv_", dir=parent)
            short = _short_temp_path(Path(temporary.name))
            return temporary, short
        except (OSError, ValueError) as error:
            failures.append(str(error))
            if temporary is not None:
                temporary.cleanup()
    raise ValueError("no safe short OS-temp path for ngspice; configure TEMP: " + "; ".join(failures))

def _number(value):
    """Read numeric SPICE sweep literals, without evaluating parameter expressions."""
    match = re.fullmatch(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(meg|[tgkmunpf])?",
                         value, re.IGNORECASE)
    if not match:
        return None
    powers = {None: 1, "t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3,
              "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}
    suffix = match[2].lower() if match[2] else None
    result = float(match[1]) * powers[suffix]
    if not math.isfinite(result):
        raise ValueError("sweep limits must be finite")
    return result

def _analysis(command):
    fields = _line(command).split()
    kind = fields[0].lower()
    expected_rows = None
    if kind == "op" and len(fields) == 1:
        expected_rows = 1
    elif kind == "ac" and len(fields) == 5 and fields[1].lower() == 'lin':
        count, start, stop = map(_number, fields[2:])
        if None in (count, start, stop) or count < 1 or count != int(count) or start <= 0 or stop < start:
            raise ValueError('AC LIN requires a positive integer count and 0 < start <= stop.')
        if count > 1 and start == stop:
            raise ValueError('Multiple AC points require distinct frequencies.')
        expected_rows = int(count)
    elif kind == "dc" and len(fields) == 5:
        start, stop, step = map(_number, fields[2:])
        if None not in (start, stop, step):
            if step == 0 or (stop - start) / step < 0:
                raise ValueError("DC sweep step must advance from start toward stop")
            expected_rows = math.floor((stop - start) / step + 1e-9) + 1
    elif kind == "noise" and len(fields) in (7, 8) and fields[3].lower() in ("dec", "oct", "lin"):
        count, start, stop = map(_number, fields[4:7])
        if None not in (count, start, stop):
            if count < 1 or count != int(count) or start <= 0 or stop < start:
                raise ValueError("invalid NOISE sweep count or frequency limits")
            sweep = fields[3].lower()
            if sweep == "lin":
                expected_rows = int(count)
            else:
                intervals = (math.log10(stop) - math.log10(start)) if sweep == "dec" else (math.log2(stop) - math.log2(start))
                expected_rows = math.floor(count * intervals + 1e-9) + 1
    else:
        raise ValueError("only OP, AC LIN, single-source DC, and spectral NOISE sweeps are supported")
    return kind, expected_rows

def _deck(source, command, vectors, parameters, squared_noise, options, data_path, nodeset=None):
    lines = source.splitlines()
    if not lines or not lines[0].strip():
        raise ValueError("circuit must start with a SPICE title line")
    kept = [lines[0]]
    depth = 0
    for line in lines[1:]:
        token = line.strip().split(maxsplit=1)[0].lower() if line.strip() else ""
        if token in (".control", ".endc"):
            raise ValueError("raw circuit must not contain a .control block")
        if token == ".subckt":
            depth += 1
        elif token == ".ends":
            depth -= 1
        if token == ".end" and depth == 0:
            continue
        kept.append(line)
    for name, value in _pairs(parameters):
        if not _IDENTIFIER.fullmatch(str(name)):
            raise ValueError(f"invalid parameter name: {name}")
        kept.append(f".param {name}={_line(value)}")
    for name, value in _pairs(options):
        if not _IDENTIFIER.fullmatch(str(name)):
            raise ValueError(f"invalid option name: {name}")
        kept.append(f".option {name}" + ("" if value is None else f"={_line(value)}"))
    for node, voltage in _pairs(nodeset):
        if not re.fullmatch(r"[A-Za-z0-9_.$:+/-]+", str(node)) or not math.isfinite(float(voltage)):
            raise ValueError("nodeset requires safe node names and finite voltage guesses")
        if str(node) != '0':
            kept.append(f".nodeset v({node})={float(voltage):.16g}")
    kept.extend([".control", "set wr_vecnames", "set wr_singlescale", "set numdgt=15"])
    if squared_noise:
        kept.append("set sqrnoise")
    kept.append(command)
    if command.split()[0].lower() == "noise":
        kept.append("setplot noise1")
    aliases = [f"nv{i}" for i in range(len(vectors))]
    for alias, expression in zip(aliases, vectors.values()):
        kept.append(f"let {alias} = {_line(expression)}")
    kept.extend([f"wrdata {data_path.as_posix()} " + " ".join(aliases), "quit", ".endc", ".end"])
    return "\n".join(kept) + "\n", aliases

def _read_result(path, aliases, kind, expected_rows):
    if not path.is_file() or not path.stat().st_size:
        raise ValueError("missing or empty ngspice data file")
    lines = path.read_text(encoding="utf-8").splitlines()
    header = lines[0].split()
    if len(header) != len(aliases) + 1 or [s.lower() for s in header[1:]] != aliases:
        raise ValueError("unexpected data columns or missing requested vectors")
    if kind in ('ac', 'noise') and header[0].lower() != "frequency":
        raise ValueError(f'{kind.upper()} output is not a frequency spectrum')
    if len(lines) < 2:
        raise ValueError("ngspice returned no data rows")
    values = np.loadtxt(io.StringIO("\n".join(lines[1:])), ndmin=2)
    if values.shape[1] != len(aliases) + 1 or values.shape[0] == 0:
        raise ValueError("unexpected data shape")
    if expected_rows is not None and values.shape[0] != expected_rows:
        raise ValueError(f"expected {expected_rows} data rows, received {values.shape[0]}")
    if not np.isfinite(values).all():
        raise ValueError("ngspice returned non-finite scale or vector values")
    scale = values[:, 0]
    if kind in ('ac', 'noise') and (np.any(scale <= 0) or np.any(np.diff(scale) <= 0)):
        raise ValueError(f'{kind.upper()} frequency scale must be positive and strictly increasing')
    if kind == "dc" and len(scale) > 1 and not (np.all(np.diff(scale) > 0) or np.all(np.diff(scale) < 0)):
        raise ValueError("DC scale must be strictly monotonic")
    return values

def _text(value):
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""

def run_ngspice(circuit_file, command, vectors, *, executable, project_dir,
                parameters=None, squared_noise=False, timeout=10, options=None,
                mode="hsa", nodeset=None) -> NgspiceResult:
    """Run one raw analysis, retaining diagnostics on success and failure.

    parameters/options accept mappings or ordered (name, value) pairs. Values
    are emitted verbatim, including braced SPICE expressions; None is allowed
    for flag options. mode is passed via -D ngbehavior, defaulting to hsa.
    No physical bias, noise-budget, or acceptance criteria are changed here.
    """
    project = Path(project_dir).expanduser().resolve()
    artifacts = RUNTIME / "txt" / "ngspice_verification"
    stage = "setup"
    try:
        if not project.is_dir():
            raise ValueError(f"project directory does not exist: {project}")
        artifacts.mkdir(parents=True, exist_ok=True)
        artifacts = Path(tempfile.mkdtemp(prefix="", dir=artifacts))
        temporary_job, short = _temporary_job()
        with temporary_job as temporary:
            job = Path(temporary)
            try:
                circuit = Path(circuit_file)
                if not circuit.is_absolute():
                    circuit = project / circuit
                source = circuit.read_text(encoding="utf-8-sig")
                (job / "source.cir").write_text(source, encoding="utf-8")
                stage = "configuration"
                console = _console_executable(executable, project)
                if not isinstance(vectors, Mapping) or not vectors or not all(isinstance(k, str) for k in vectors):
                    raise ValueError("vectors must be a nonempty mapping of labels to expressions")
                if not math.isfinite(timeout) or timeout <= 0:
                    raise ValueError("timeout must be a positive finite number")
                if not re.fullmatch(r"[a-zA-Z]+", mode):
                    raise ValueError("mode must be an ngbehavior identifier")
                kind, expected_rows = _analysis(command)
                if squared_noise and kind != "noise":
                    raise ValueError("squared_noise is only meaningful for NOISE")
                deck, aliases = _deck(source, command, vectors, parameters, squared_noise,
                                      options, short / "out.dat", nodeset)
                (job / "in.cir").write_text(deck, encoding="utf-8")
                arguments = [str(console), "-b", str(short / "in.cir"), "-D",
                             f"ngbehavior={mode.lower()}", "-o", str(short / "run.log")]
                (job / "args.txt").write_text(repr(arguments) + f"\ncwd={project}\n", encoding="utf-8")
                hidden = {}
                if _IS_WINDOWS:
                    startup = subprocess.STARTUPINFO()
                    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    startup.wShowWindow = subprocess.SW_HIDE
                    hidden = {"startupinfo": startup, "creationflags": subprocess.CREATE_NO_WINDOW}
                stage = "launch"
                try:
                    completed = subprocess.run(arguments, cwd=_windows_short_path(project), capture_output=True,
                                               text=True, encoding="utf-8", errors="replace",
                                               timeout=timeout, **hidden)
                except subprocess.TimeoutExpired as error:
                    (job / "stdout.txt").write_text(_text(error.stdout), encoding="utf-8")
                    (job / "stderr.txt").write_text(_text(error.stderr), encoding="utf-8")
                    stage = "timeout"
                    raise ValueError(f"exceeded {timeout} seconds") from error
                (job / "stdout.txt").write_text(completed.stdout, encoding="utf-8")
                (job / "stderr.txt").write_text(completed.stderr, encoding="utf-8")
                stage = "exit"
                if completed.returncode != 0:
                    raise ValueError(f"console exited with return code {completed.returncode}")
                stage = "parse"
                values = _read_result(job / "out.dat", aliases, kind, expected_rows)
                result = NgspiceResult(values[:, 0].copy(),
                                       {name: values[:, i + 1].copy() for i, name in enumerate(vectors)},
                                       artifacts)
            except Exception as error:
                (job / "error.txt").write_text(f"{stage}: {error}\n", encoding="utf-8")
                raise
            finally:
                for path in job.iterdir():
                    if path.is_file():
                        shutil.copy2(path, artifacts / path.name)
        return result
    except Exception as error:
        raise NgspiceRunError(str(error), stage=stage, artifacts=artifacts) from error

OBJECTIVE_TIE_RTOL = 1e-8

OBJECTIVE_TIE_ATOL = 0.0

def ekv_gate_voltage(ic, ic_crit, n, thermal_voltage, threshold, beta):
    """Fitted-library |VGS|; stable even beyond exp(sqrt(IC_v)) overflow."""
    if not all(math.isfinite(v) and v > 0 for v in
               (ic, ic_crit, n, thermal_voltage, beta)) or not math.isfinite(threshold):
        raise ValueError('Invalid fitted EKV bias parameters')
    log_ic = math.log(ic)
    log_ic_v = log_ic + float(np.logaddexp(
        0.0, beta*(log_ic-math.log(4*ic_crit))))/beta
    q = math.exp(0.5*log_ic_v)
    return threshold + 2*n*thermal_voltage*(q + math.log(-math.expm1(-q)))

def ekv_inversion_from_voltage(voltage, ic_crit, n, thermal_voltage, threshold, beta):
    """Invert the monotone fitted VGS relation, including IC_v refinement."""
    if not math.isfinite(voltage):
        raise ValueError('VGS must be finite')
    ekv_gate_voltage(1.0, ic_crit, n, thermal_voltage, threshold, beta)
    u = (voltage-threshold)/(2*n*thermal_voltage)
    log_q = u if u < -35 else math.log(float(np.logaddexp(0.0, u)))
    target = 2*log_q

    def enhancement(t):
        return float(np.logaddexp(0.0, beta*(t-math.log(4*ic_crit))))/beta

    # IC_v >= IC; its enhancement grows monotonically with log(IC).
    lower = target-enhancement(target)-1.0
    log_ic = brentq(lambda t: t+enhancement(t)-target,
                    lower, target, xtol=1e-12)
    ic = math.exp(log_ic)
    if not math.isfinite(ic) or ic <= 0:
        raise ValueError('VGS maps outside the representable positive IC range')
    return ic

def capacitance_window(a, b, c, budget, lower, upper=math.inf):
    """Intersect the noise inequality with positive size/resource bounds."""
    if not all(math.isfinite(v) for v in (a, b, c, budget, lower)):
        return None
    if a < 0 or c < 0 or lower <= 0:
        raise ValueError('Nonphysical capacitance-window coefficients')
    if math.isnan(upper) or upper <= 0:
        raise ValueError('Capacitance upper bound must be positive')
    if lower > upper * (1 + 1e-12):
        return None
    headroom = budget - b
    if c == 0:
        if headroom < 0 or (headroom == 0 and a > 0):
            return None
        lo = a / headroom if headroom > 0 else 0.0
        lo = max(lower, lo)
        return (min(lo, upper), upper) if lo <= upper * (1 + 1e-12) else None
    if headroom <= 0:
        return None
    relative_disc = 1.0 - 4.0 * (a / headroom) * (c / headroom)
    if relative_disc < -1e-12:
        return None
    root = math.sqrt(max(0.0, relative_disc))
    # Use the product of the roots to avoid subtracting nearly equal numbers.
    noise_hi = headroom * (1.0 + root) / (2.0 * c)
    lo = 2.0 * a / (headroom * (1.0 + root))
    lo = max(lower, lo)
    hi = min(noise_hi, upper)
    if lo > hi * (1.0 + 1e-12):
        return None
    return min(lo, hi), hi

def log_search(evaluate, lower, upper, samples=61, maximize=False, xatol=1e-8,
               secondary_key=None, tie_rtol=OBJECTIVE_TIE_RTOL,
               tie_atol=OBJECTIVE_TIE_ATOL):
    """Retain samples, refine detected extrema and bracket sampled boundaries.

    evaluate(x) returns an objective-bearing point or None for an invalid trial.
    Finite sampling cannot certify an undetected narrow interval or extremum.
    When requested, minimize secondary_key within a tolerance band anchored
    to the best detected primary objective, including local band refinement.
    """
    if not (math.isfinite(lower) and math.isfinite(upper) and 0 < lower <= upper):
        raise ValueError('Search requires finite positive ordered bounds')
    if samples < 3:
        raise ValueError('At least three search samples are required')
    if not all(math.isfinite(v) and v >= 0 for v in (tie_rtol, tie_atol)):
        raise ValueError('Objective tie tolerances must be finite and nonnegative')
    cache = {}
    sign = -1.0 if maximize else 1.0
    log_lower, log_upper = math.log(lower), math.log(upper)

    def point(t):
        t = float(t)
        if t not in cache:
            try:
                # Preserve exact physical endpoints through the log round trip.
                x = lower if t == log_lower else upper if t == log_upper else math.exp(t)
                value = evaluate(x)
                if value is not None and math.isfinite(float(value['objective'])):
                    value = dict(value, search_x=x)
                else:
                    value = None
            except (ValueError, OverflowError, ZeroDivisionError, FloatingPointError):
                value = None
            cache[t] = value
        return cache[t]

    def cost(t):
        value = point(t)
        return sign * value['objective'] if value is not None else math.inf

    grid = np.linspace(log_lower, log_upper, samples) if lower < upper else np.array([log_lower])
    values = [point(t) for t in grid]
    scores = [cost(t) for t in grid]
    boundaries = []
    for left, right, pleft, pright in zip(grid[:-1], grid[1:], values[:-1], values[1:]):
        valid_change = (pleft is None) != (pright is None)
        active_change = (pleft is not None and pright is not None
                         and pleft.get('active') != pright.get('active'))
        if not (valid_change or active_change):
            continue
        initial = (pleft is not None, pleft.get('active') if pleft else None)
        for _ in range(45):
            middle = (left + right) / 2.0
            pmid = point(middle)
            state = (pmid is not None, pmid.get('active') if pmid else None)
            if state == initial:
                left = middle
            else:
                right = middle
        boundaries.extend((left, right))

    minima = []
    for i, score in enumerate(scores):
        if not math.isfinite(score):
            continue
        before = scores[i - 1] if i else math.inf
        after = scores[i + 1] if i + 1 < len(grid) else math.inf
        if score > before or score > after:
            continue
        if score == before == after:
            continue
        left = grid[max(0, i - 1)]
        right = grid[min(len(grid) - 1, i + 1)]
        # Stay on the same sampled feasible component, never across a known gap.
        for invalid, edge in ((not math.isfinite(before), 'left'),
                              (not math.isfinite(after), 'right')):
            if invalid and boundaries:
                if edge == 'left':
                    nearby = [t for t in boundaries if left <= t <= grid[i] and point(t) is not None]
                    if nearby:
                        left = max(nearby)
                else:
                    nearby = [t for t in boundaries if grid[i] <= t <= right and point(t) is not None]
                    if nearby:
                        right = min(nearby)
        picks = [(score, float(grid[i]))]
        if right > left:
            result = minimize_scalar(cost, bounds=(left, right), method='bounded',
                                     options={'xatol': xatol})
            if result.success and math.isfinite(cost(result.x)):
                picks.append((cost(result.x), float(result.x)))
        minima.append(point(min(picks)[1]))

    finite = [p for p in cache.values() if p is not None]
    best = min(finite, key=lambda p: sign * p['objective']) if finite else None
    if best is not None and secondary_key is not None:
        primary_score = sign * best['objective']
        tolerance = tie_atol + tie_rtol * abs(best['objective'])

        def equivalent(t):
            value = point(t)
            return value is not None and sign * value['objective'] <= primary_score + tolerance

        # Locate the edges of every detected primary-equivalence component.
        # Merely sorting coarse samples misses the useful end of a flat plateau.
        nodes = sorted(cache)
        edges = []
        for left, right in zip(nodes[:-1], nodes[1:]):
            initial = equivalent(left)
            if initial == equivalent(right):
                continue
            for _ in range(45):
                middle = (left + right) / 2
                if equivalent(middle) == initial:
                    left = middle
                else:
                    right = middle
            edges.extend((left, right))
        nodes = sorted(set(nodes + edges))

        def secondary_cost(t):
            value = point(t)
            return float(value[secondary_key]) if equivalent(t) else math.inf

        scores_secondary = [secondary_cost(t) for t in nodes]
        for i, score in enumerate(scores_secondary):
            if not math.isfinite(score):
                continue
            before = scores_secondary[i-1] if i else math.inf
            after = scores_secondary[i+1] if i+1 < len(nodes) else math.inf
            if score > before or score > after or score == before == after:
                continue
            left, right = nodes[max(0, i-1)], nodes[min(len(nodes)-1, i+1)]
            if right > left:
                minimize_scalar(secondary_cost, bounds=(left, right), method='bounded',
                                options={'xatol': xatol})
        finite = [p for p in cache.values() if p is not None]
        primary = min(finite, key=lambda p: sign * p['objective'])
        tolerance = tie_atol + tie_rtol * abs(primary['objective'])
        tied = [p for p in finite if sign * (p['objective']-primary['objective']) <= tolerance]
        best = min(tied, key=lambda p: (float(p[secondary_key]),
                                       sign*p['objective'], p['search_x']))
        best = dict(best, selection=dict(
            secondary_key=secondary_key, secondary_objective=best[secondary_key],
            primary_best=primary['objective'], primary_tolerance=tolerance,
            primary_relative_gap=abs(best['objective']/primary['objective']-1)
            if primary['objective'] != 0 else None,
            tie_rtol=tie_rtol, tie_atol=tie_atol))
    else:
        primary, tolerance, tied = best, 0.0, []
    unique = []
    for candidate in sorted(minima, key=lambda p: sign * p['objective']):
        if all(abs(math.log(candidate['search_x'] / p['search_x'])) > 1e-4 for p in unique):
            unique.append(candidate)
    selected_boundary = (best is not None and
                         min(abs(math.log(best['search_x'] / lower)),
                             abs(math.log(best['search_x'] / upper))) < 1e-5)
    return dict(best=best, extrema=unique, lower=lower, upper=upper,
                samples=samples, evaluations=len(cache), boundary_selected=selected_boundary,
                secondary_key=secondary_key,
                primary_best=primary['objective'] if primary is not None else None,
                primary_tolerance=tolerance, tie_rtol=tie_rtol if secondary_key else None,
                tie_atol=tie_atol if secondary_key else None,
                equivalent_candidates=len(tied),
                sampled_x=np.exp(grid).tolist(), sampled_objectives=[
                    p['objective'] if p else None for p in values])


IAP_DEFINITION = "Current-area product (IAP) = n_in^2*abs(Ids)*W*L; Ids and W*L are per-device quantities."
IAP_REFERENCE = (
    "[1] I. Madadi, S. Jafarabadi-Ashtiani, and N. Masoumi, "
    "Optimizing power-area for constant input-referred noise level in MOSFETs, "
    "ECCTD 2009, pp. 507-510. https://doi.org/10.1109/ECCTD.2009.5275028"
)
DESIGN_STRATEGIES = (
    ("2 Lowest noise", "rms_min_budget_L"),
    ("3 Lowest current (smallest-area tie)", "ids_min_L"),
    ("4a Smallest area (lowest-current tie)", "area_min_L"),
    ("4b Largest area (lowest-current tie)", "area_max_L"),
    ("5 Lowest IAP", "iap_min_L"),
)
SEARCH_OBJECTIVES = frozenset(
    ("noise", "current", "current_max", "iap", "area_min", "area_max"))

def str2number(var):
    """
    Returns a number with its value represented by var.

    :param var: Variable that represents a number.
    :type var: str, sympy object, int, float

    :return: number
    :rtype: float, int
    """
    try:
        val = eval(_replaceScaleFactors(str(var)))
        return val
    except:
        raise ValueError("Invalid number representation: '{}'.".format(str(var)))

def validate_temperature(value):
    try:
        temperature = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('Noise temperature T must be a positive finite value in K.') from exc
    if not math.isfinite(temperature) or temperature <= 0:
        raise ValueError('Noise temperature T must be a positive finite value in K.')
    return temperature


class MOSdesignProject():
    IC_SAMPLES = 61
    L_SAMPLES = 61
    SEARCH_TOL = 1e-8
    IC_MIN = 1e-3          # lower bound of the inversion-coefficient search range
    """
    Main class for MOSinput stage design
    
    1. On initialization, the application parameters are passed
    
       - slicap_sch: slicap schematic file
       - nullor    : name of the nullor of which the input stage needs to be 
                     desgined
       - filters   : dictionary with noise weighting filters
       - f_min     : lower limit of frequency range for noise integration
       - f_max     : upper limit of frequency range for noise integration
       - points    : number f points per decade for noise integration
       - rms_noise : noise budget for total contribution of soure, interface,
                     networks, the feedback networks, and the input stage of 
                     the selected nullor
       - i_max, a_max: optional positive current and total W*L upper bounds
       - temperature: common SLiCAP/BSIM circuit temperature in K (default 300)
         
    2. Initialization creates:
    
       - MOSdesignProject.cir         : main circuit object from schematic
       - MOSdesignProject.netlist     : netlist of this circuit
       - MOSdesignProject.mag_sq      : squared magnitude of the transfer of 
                                        the cascaded noise weighting filters
       - MOSdesignProject.rms_concept : total weighted RMS noise of amplifier 
                                        with noise-free nullors
         
    3. select_mos_process() requires the following process parameters
        
       - bsim_lib     : path to library with bsim model
       - mos_model    : mos model name in the above library
       - corner       : model process corner
       - channel      : polarity of the above mos
       - w_min        : minimum channel width
       - wf_max       : maximum channel (finger) width
       - l_min        : minimum channel length
       - l_max        : maximum channel length
       - l_spec       : channel length used for determination of show-stopper 
                        values (defaults to l_min)
       
    4. select_mos_process() creates:
    
       - MOSdesignProject.cir                : SLiCAP circuit object for the 
                                               derivation of the design equation
       - MOSdesignProject.results['concept'] : Weigthed RMS output noise of the
                                               amplifier concept with noise-free
                                               ideal error amplifier (nullor)
       - MOSdesignProject.limits['rms_min_technology']: reference minimum noise
         at L_min over the reference IC interval, without resource/bias caps
                                    
       The MOSdesignProject.results attribute is a nested dictionaries with the 
       following structure:
           
       {<method>: {'id'    : <drain current>,
                   'vgs'   : <gate-source voltage>,
                   'vds'   : <drain-source voltage>,
                   'vsb'   : <source-bulk voltage>,
                   'w'     : <total channel width>,
                   'l'     : <channel length>,
                   'g_m'   : <transconductance>,
                   'c_iss' : <input capacitance at shorted output>,
                   'f_t'   : <cut-off frequency>,
                   'gm_id' : <gm/id ratio>,
                   'ic'    : <inversion coefficient>,
                   'rms_u' : <total unweighted rms noise>,
                   'rms_w' : <total weighted rms noise>,
                   's_u'   : <SLiCAP trace with unweighted noise spectrum>,
                   's_w'   : <SLiCAP trace with weighted noise spectrum>
                   }
       }
       
    5. MOS_design() requires the following arguments
    
       - l_spec
       
       All strategies use this same fixed L and search IC independently.
       Strategy 1 is the separate technology-noise reference. Strategy 2
       minimizes noise under optional caps. Strategies 3, 4a/4b and 5 optimize
       current, channel-area endpoints and current-area product (IAP = Ids*W*L),
       respectively, under the noise inequality and optional caps. Related
       noise-constrained device optimization: Madadi et al., ECCTD 2009,
       doi:10.1109/ECCTD.2009.5275028 (abstract verified; not a universal FoM).
       Missing caps impose no ceiling. The selected-L unconstrained-noise
       reference and maximum-current diagnostic remain backend-only.
       Strategies 3 and 4a/4b use area/current as secondary objectives.
           
       Results are stored in the MOSdesignProject.results dictionary.
       The method names (keys) are: "area_min_L" and "area_max_L" for the
       minimum and the maximum areas, respectively.
       
    6. verify_design() requires the following arguments:
        
       - w   : finger width
       - m   : number of fingers
       - l   : channel length
       - id  : drain current
       - vds : drain-source voltage
       - vsb : source-bulk voltage
       
       These attributes are stored in MOSdesignProject.params (dict) 
       
       All parameter values are positive (vsb can be zero) for both n-channel
       and p-channel devices.
       
       This method returns the noise solutions: .results['sl_ver'] and 
       .results['sp_ver']
    """
    
    # MOS input stage design project class
    def __init__(self, **kwargs):
        # Application data and technology data is passed
        self.errors    = 0
        # Last error message; set by _print_error and shown by the GUI pop-up.
        self.error_message = ""
        required_keys = ["slicap_sch", "filters", "f_min", "f_max", "points", 
                         "rms_noise", "nullor"]
        
        self.r = float(kwargs.pop('r', 1.0))
        count = kwargs.pop('n_in', 1)
        if not math.isfinite(self.r) or not 0 < self.r <= 1:
            raise ValueError('Noise allocation r must satisfy 0 < r <= 1.')
        if isinstance(count, bool) or count not in (1, 2):
            raise ValueError('n_in must be 1 (single CS) or 2 (matched differential CS).')
        self.n_in = int(count)
        self.temperature = validate_temperature(kwargs.pop('temperature', 300.0))
        self.i_max = kwargs.pop('i_max', None)
        self.a_max = kwargs.pop('a_max', None)
        self._validate_resource_budgets()
        self._check_args(required_keys, kwargs)
        
        if not self.errors:
            # RESULT prototype
            RESULT =                 {'id'    : None,
                                      'w'     : None,
                                      'l'     : None,
                                      'wli'   : None,
                                      'vgs'   : None,
                                      'vds'   : None,
                                      'vsb'   : None,
                                      'g_m'   : None,
                                      'c_iss' : None,
                                      'f_t'   : None,
                                      'gm_id' : None,
                                      'ic'    : None,
                                      'rms_u' : None,
                                      'rms_w' : None,
                                      's_u'   : None,
                                      's_w'   : None}
            self.limits            = {'concept'   : deepcopy(RESULT), # noise-free controller
                                      'rms_min_technology': deepcopy(RESULT),
                                     }
            self.results           = {'rms_min_L'   : deepcopy(RESULT), # lowest detected noise at specified length
                                      'rms_min_budget_L': deepcopy(RESULT), # resource-constrained noise
                                      'ids_min_L'   : deepcopy(RESULT), # lowest current at specified length
                                      'ids_max_L'   : deepcopy(RESULT), # largest current at specified length
                                      'iap_min_L'   : deepcopy(RESULT), # lowest IAP at specified length
                                      'area_min_L' : deepcopy(RESULT), # lowest area at specified length
                                      'area_max_L' : deepcopy(RESULT), # largest area at specified length
                                      }
            self.ver_results       = {'SLiCAP'  : deepcopy(RESULT), # SLiCAP verification of final design
                                      'NGspice' : deepcopy(RESULT)  # NGspice verification of final design
                                     }
            self.cir               = None  # SLiCAP circuit object from SLiCAP schematic
            self.nn_cir            = None  # SLiCAP circuit with noisy nullor
            self.bsim_lib          = None
            self.bsim_lib_short    = None
            self.mos_model         = None
            self.corner            = None
            self.channel           = None
            self.slicap_mode       = None
            self.w_min             = None
            self.wf_max            = None
            self.l_min             = None
            self.l_max             = None
            self.l_spec            = None
            self.strategy_status   = {}
            self.search_diagnostics = []
            self._trial_failure_states = set()
            self.ic                = None
            self.params            = {'W'     : None,
                                      'M'     : None,
                                      'L'     : None,
                                      'VGS'   : None,
                                      'VDS'   : None,
                                      'VSB'   : None,
                                      'ID'    : None,
                                      'g_m'   : None,
                                      'c_iss' : None

                                     }
            self.source            = None  # Signal source
            self.detector          = None  # Signal detector 
            self.units             = None  # Detetctor units "V" or "A"
            self.freqs             = None  # numpy array with frequencies for noise
                                           # integration
            self.ic_crit           = None
            self.hv                = None
            self.hi                = None
            self.zn                = None
            self.sq_mag_wf         = 1     # Squared magnitude of weighting function
            self.coeffs            = {}    # Coefficients of noise equation (IC, g_m, c_iss)
            self.coeffs_ID_W_L     = {}    # Coefficients of noise equation (ID, W, L)"
            self.rms_f_ID_W_L      = None  # Output rms noise function of ID, W, L
            self.nullor_gain       = None  # Transimpedance gain in the noisy nullor (None=infinite: true nullor)  
            self.max_bias_error    = 1e-3  # Maximum VGS error in noisy nullor subcircuit
            self._nullor_transresistance = 1.0
            self.verification_artifacts = []
            self.lib_type          = "lib" # "lib" for semiconductor libraries with preprocessing of geometry data
                                           # "inc" for include files without preprocessing
            self.ic_crit_L         = None  # Critical inversion coefficient as a numeric function of L
            self.gmID_ID_W_L       = None  # g_m/ID a numeric function of L 
            self.fT_ID_W_L         = None  # fT as a numeric function of ID, W, L 
            self.ciss_ID_W_L       = None  # c_iss as a numericfunction of ID, W, L
            self.gm_ID_W_L         = None  # g_m as a numeric function of ID, W, L

            self.status            = {"application": None, "process": None, "design": None, "verified": None}
            # Check if the SLiCAP schematic file exists
            self._check_slicap_sch()
        
            # Create a netlist file and a SLiCAP circuit object form the SLiCAP
            # schematic file. The location of the netlist file is stored in
            # self._netlist_file, and the circuit object in self._cir.
            self._create_netlist()
            
            # Check if the circuit with the nullor has numeric parameters, a source,
            # and detector and if the selected nullor exists in the circuit, and
            # if souce and detector are defined
            self._check_circuit()
            
            # Check the filter definition and generate the expression for their
            # cascaded transfer
            self._check_filters()
            
            # Check if the frequency range is defined properly
            self._check_freq_range()
            
            # Check if the noise of the feedback amplifier concept does't
            # exceed the noise budget
            self._check_concept_noise()
            if not self.errors:
                self.status["application"] = True
                self._print_application_data()
            else:
                self.status["application"] = False

    def _print_error(self, msg):
        print(msg)
        self.error_message = msg
        self.errors += 1
            
    def select_mos_process(self, **kwargs):
        if self.status["application"] == True:
            self.errors = 0
            self.status["process"]   = None
            self.status["design"]    = None
            self.status["verified"]  = None
            required_keys = ["bsim_lib", "mos_model", "corner", "channel",
                            "w_min", "wf_max", "l_min", "l_max"]
            # Omitted optional bounds must not survive process reselection.
            self.vgs_min = kwargs.get('vgs_min')
            self.vgs_max = kwargs.get('vgs_max')
            self._check_args(required_keys, kwargs, extra=True)
            self._validate_voltage_bounds()
            self.l_spec = self.l_min
            if not self.errors:
                self._check_bsim_lib()
                self._check_mos_model()
                self._check_mos_channel()
            if not self.errors:
                self._SLiCAP_nullor2noisynullor()
                self._H_v()
                self._H_i()
                self._Z_n()
                self._make_noise_eqn()
                self.l_spec = self.l_min

                if not self.errors:
                    self._technology_noise()
            if not self.errors:
                self.status["process"] = True
                self._print_design_limits()
            else:
                self.status["process"] = False
            
    def MOS_design(self, **kwargs):
        if self.status["process"] == True:
            self.errors = 0
            self.error_message = ''
            self.status["design"]   = None
            self.status["verified"] = None
            required_keys = ["l_spec"]
            self._check_args(required_keys, kwargs)
            if not self.errors and (not isinstance(self.l_spec, (int, float))
                    or not math.isfinite(self.l_spec)
                    or not self.l_min <= self.l_spec <= self.l_max):
                self._print_error('Selected L must be within the process length bounds.')
            if not self.errors:
                self.strategy_status = {}
                self.search_diagnostics = []
                self.results = {key: None for key in self.results}
                self._min_noise_L()    # Searches IC at l_spec
                self._min_noise_budget_L()
                self._min_ids_L()      # Uses l_spec, finds IC
                self._max_ids_L()      # Largest feasible current; smallest-area tie
                self._min_iap_L()      # Lowest IAP under the noise budget
                self._area_L()         # Both area endpoints at the same l_spec
            if not self.errors:
                self.status["design"] = True
            else:
                self.status["design"] = False
            self._print_results()

    @property
    def input_noise_budget_squared(self):
        return self.r * (self.rms_noise**2 - float(self.coeffs['delta']))

    @property
    def noise_ceiling_squared(self):
        return float(self.coeffs['delta']) + self.input_noise_budget_squared

    @property
    def current_limit_per_device(self):
        return None if self.i_max is None else self.i_max / self.n_in

    @property
    def area_limit_per_device(self):
        return None if self.a_max is None else self.a_max / self.n_in

    def _validate_resource_budgets(self):
        for name in ('i_max', 'a_max'):
            value = getattr(self, name)
            if value is None:
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                self._print_error(f'{name} must be a finite positive number or omitted.')
                continue
            if isinstance(value, bool) or not math.isfinite(numeric) or numeric <= 0:
                self._print_error(f'{name} must be a finite positive number or omitted.')
            else:
                setattr(self, name, numeric)
            
    def _check_args(self, required_keys, kwargs, extra=False):    
        input_keys = kwargs.keys()
        input_keys = [key.lower() for key in input_keys]
        for key in required_keys:
            key = key.lower()
            if key not in input_keys:
                self._print_error("Error: missing input argument: {}.\n\n Please enter it in the dialog window.".format(key))
        if not self.errors:
            for key, value in kwargs.items():
                key = key.lower()
                if key in required_keys:
                    setattr(self, key, value)
                elif not extra:
                    self._print_error("Error: unknown input argument: {}.\n\n Please correct it in the dialog window.".format(key))
                else:
                    setattr(self, key, value)
        out = {}
        for key in kwargs.keys():
            out[key.lower()]=kwargs[key]
        return out
    
    def _check_slicap_sch(self):
        self.slicap_sch = self.slicap_sch.replace("\\", "/")
        if not os.path.isfile(self.slicap_sch):
            raise FileNotFoundError(self.slicap_sch)
        else:
            file_parts = self.slicap_sch.split(".")
            ext        = file_parts[-1]
            if ext != "slicap_sch":
                self._print_error("Error: expected a SLiCAP schematic file, got: {}.".format(self.slicap_sch))

    def _create_netlist(self):
        if not self.errors:
            self.cir = sl.makeCircuit(self.slicap_sch)
            self.cir.defPar('T', self.temperature)
            self.netlist = Path(self.slicap_sch).stem + ".slicap_cir"
            
    def _check_circuit(self):
        if not self.errors:
            if not isinstance(self.cir, sl.SLiCAPprotos.circuit):
                self._print_error("Error: expected a SLiCAP circuit object, got {}.".format(type(self.cir)))
            else:
                for el in self.cir.elements.keys():
                    el_id, n_nodes, n_refs, need_value, models = _DEVICES[self.cir.elements[el].type]
                    if need_value == True:
                        value = sp.N(sl.fullSubs(self.cir.elements[el].params["value"], self.cir.parDefs))
                        atoms = list(value.atoms(sp.Symbol))
                        if len(atoms) == 0 or (len(atoms) == 1 and atoms[0] == sl.ini.laplace):
                            pass
                        else:
                            self._print_error("Error: cannot determine numeric value for {}.".format(atoms) +
                                              "\n\nPlease define the value in the SLiCAP schematic file.")
            self._check_source()
            self._check_detector()
            self._check_nullor()
            
    def _check_nullor(self):
        elements = self.cir.elements.keys()
        if self.nullor not in elements:
            self._print_error("Error: cannot find nullor {} in the circuit.".format(self.nullor) +
                              "\n\nPlease check the SLiCAP schematic file.")
        elif self.cir.elements[self.nullor].model != "N":
            self._print_error("Error: {} is not a nullor.".format(self.nullor))
    def _check_source(self):
        if self.cir.source == [None, None] or self.cir.source is None:
            self._print_error("Error: missing source definition." +
                              "\n\nPlease define a source in the SLiCAP schematic file.")
        elif isinstance(self.cir.source, list):
            if len(self.cir.source) != 2:
                self._print_error("Error: wrong source definition '{}'.".format(self.cir.source) +
                                  "\n\nPlease define a source in the SLiCAP schematic file.")
            elif None not in self.cir.source:
                for source in self.cir.source:
                    if source not in self.cir.elements:
                        self._print_error(f'Unknown differential source: {source}')
            else:
                for src in self.cir.source:
                    if src is not None:
                        if src not in self.cir.elements.keys():
                            self._print_error("Error: cannot find the signal source '{}' in the circuit.".format(src) +
                                              "\n\nPlease define a valid source in the SLiCAP schematic file.")

    def _check_detector(self):
        if self.cir.detector == [None, None] or self.cir.detector is None:
            self._print_error("Error: missing detector definition." +
                              "\n\nPlease define a detector in the SLiCAP schematic file.")
        elif isinstance(self.cir.detector, list):
            if len(self.cir.detector) != 2:
                self._print_error("Error: wrong detector definition '{}'.".format(self.cir.detector) +
                                  "\n\nPlease define a valid detector in the SLiCAP schematic file.")
            elif None not in self.cir.detector:
                if self.cir.detector[0].upper() == "I":
                    self._print_error("Error: Differential current detector is not implemented." +
                                      "\n\nPlease define a single current detector in the SLiCAP schematic file.")
                else:
                    nodeP = self.cir.detector[0].split("_")[1]
                    nodeN = self.cir.detector[1].split("_")[1]
                    if nodeP not in self.cir.nodes or nodeN not in self.cir.nodes:
                        self._print_error("Error: invalid detector specification: '{}'.".format(self.cir.detector) +
                                          "\n\nPlease define a valid detector in the SLiCAP schematic file.")
            else:
                for i in range(2):
                    if self.cir.detector[i] is not None:
                        det_type, det_val = self.cir.detector[i].split("_")
                        if det_type.upper() == "I":
                            if det_val not in self.cir.elements.keys():
                                self._print_error("Error: unknown current detector {}.".format(det_val) +
                                                  "\n\nPlease define a valid current detector in the SLiCAP schematic file.")
                        elif det_type.upper() == "V":
                            if det_val not in self.cir.nodes:
                                self._print_error("Error: unknown circuit node {}.".format(det_val) +
                                                  "\n\nPlease define a valid voltage detector in the SLiCAP schematic file.")
    def _check_filters(self):
        f = sp.Symbol("f", positive=True)
        keys = list(self.filters.keys())
        imag_part = 0
        for i in range(len(keys)):
            if keys[i].lower() == "cds":
                par_keys = list(self.filters[keys[i]].keys())
                for j in range(len(par_keys)):
                    if par_keys[j].lower() == "tau":
                        tau  = self.filters[keys[i]][par_keys[j]]
                        real_part = 2*sp.sin(np.pi*f*tau)
                        break
            elif keys[i].lower() =="din_a":
                real_part = sl.DIN_A()
            else:
                fi = self._create_filter(keys[i].lower(), self.filters[keys[i]])
                fi.create_expr()
                expr = sp.N(fi.expr.subs(sl.ini.laplace, 2*sp.I*sp.pi*f))
                real_part, imag_part = expr.as_real_imag()
            self.sq_mag_wf *= real_part**2 + imag_part**2
    
    def _create_filter(self, f_type, f_pardict):
        par_dict = {k.lower(): v for k, v in f_pardict.items()}
        return WeightingFilter(f_type,
                               char=par_dict.get("char"),
                               f_c=par_dict.get("f_c"),
                               B=par_dict.get("b"),
                               order=par_dict.get("order"),
                               ripple=par_dict.get("ripple"),
                               expr=par_dict.get("expr"))

    def _check_freq_range(self):
        try:
            f_min = float(self.f_min)
            f_max = float(self.f_max)
            if f_min <= 0 or f_max <= f_min:
                self._print_error("Error in frequency range (f_min > 0, f_max > f_min)." +
                                  "\n\nPlease correct the frequency range in the dialog window.")
        except ValueError:
            self._print_error("Error: f_min and f_max should be numeric." +
                              "\n\nPlease correct the frequency range in the dialog window.")
        try: 
            points = int(self.points)
            if points < 50:
                self._print_error("Error: use minimum of 50 frequency points per decade." +
                                  "\n\nPlease correct the number of points in the dialog window.")
        except ValueError:
            self._print_error("Error: number of points per decade must be numeric and > 50." +
                              "\n\nPlease correct the number of points in the dialog window.")
        if not self.errors:
            num_points = int(np.log10(self.f_max/self.f_min) * self.points) + 2
            self.freqs = np.geomspace(self.f_min, self.f_max, num_points)
    
    def _check_concept_noise(self):
        if not self.errors:
            noise_result = sl.doNoise(self.cir, pardefs="circuit")
            Su = noise_result.onoise.subs(sl.ini.frequency, sp.Symbol("f", positive=True))
            self.units = noise_result.detUnits
            rms_u, s_u = self._num_results(Su)
            s_u.label  = 'su_concept'
            self.limits['concept']['rms_u'] = float(rms_u)
            self.limits['concept']['s_u']   = s_u
            Sw = Su * self.sq_mag_wf
            rms_w, s_w = self._num_results(Sw)
            s_w.label  = 'sw_concept'
            self.limits['concept']['rms_w'] = float(rms_w)
            self.limits['concept']['s_w']   = s_w
            self.coeffs["delta"] = float(rms_w**2)
            self.coeffs_ID_W_L["delta"] = self.coeffs["delta"]
            if rms_w > self.rms_noise:
                self._print_error("Error: weighted RMS noise of concept exceeds budget."+
                      "\n\nPlease increase the noise budget, or decrease the noise bandwidth.")
            
    def _num_results(self, s_f, label=""):
        f = sp.Symbol("f", positive=True)
        if f not in s_f.free_symbols:
            try: 
                s_f = float(s_f)
                s_vals = np.array([s_f for f in self.freqs])
                rms    = np.sqrt(s_f*(self.f_max - self.f_min))
            except TypeError:
                sp.pprint(sp.N(s_f,3))
                self._print_error("Error: cannot determine numeric noise." +
                                  "\n\nPlease check if all circuit parameters are numerically defined.")
        else:
            s_func        = sp.lambdify(f, s_f)
            s_vals        = s_func(self.freqs)
            rms           = np.sqrt(np.trapezoid(s_vals, self.freqs))
        s_trace       = sl.trace([self.freqs, np.sqrt(s_vals)])
        s_trace.label = label
        return rms, s_trace

    def _check_bsim_lib(self):
        if not os.path.isfile(self.bsim_lib):
            self._print_error("Error: cannot find BSIM library file: '{}'.".format(self.bsim_lib) +
                              "\n\nPlease correct the path to the BSIM library file in the dialog window.")
        else:
            self.bsim_lib_short = os.path.splitext(self.bsim_lib.replace("\\", "/").split("/")[-1])[0]
        
    def _check_mos_model(self):
        # Not yet implemented
        return
    
    def _check_mos_channel(self):
        try:
            self.channel = self.channel.upper()
            if self.channel == "N" or self.channel == "P":
                pass
            else:
                self._print_error("Error: mos_channel must be 'N' or 'P', got '{}'.".format(self.channel) +
                                  "\n\nPlease correct the MOS channel in the dialog window.")
        except SyntaxError:
            self._print_error("Error: mos_channel must be 'N' or 'P', got '{}'.".format(self.channel) +
                              "\n\nPlease correct the MOS channel in the dialog window.")

    def _SLiCAP_nullor2noisynullor(self):
        # Replace the selected nullor with a nullor with MOS noise sources
        if not self.errors:
            with open(sl.ini.cir_path + self.netlist, "r") as fi:
                netlist_lines = fi.readlines()
            for i in range(len(netlist_lines)):
                fields = netlist_lines[i].split()
                if fields and fields[0] == self.nullor:
                    fields[0] = "X_" + fields[0]
                    fields.append("noisy_nullor\n")
                    netlist_lines[i] = " ".join(fields)
                    break
            netlist_lines[-1] = ".{} lib/EKV/EKV_{}_{}_{}.lib\n".format(self.lib_type, self.bsim_lib_short, self.mos_model, self.corner)
            netlist_lines.append(".end")
            with open(sl.ini.cir_path + "SLiCAP_nn_{}_{}.cir".format(self.mos_model, self.corner), "w") as fi:
                fi.writelines(netlist_lines) 
            cir = sl.makeCircuit("SLiCAP_nn_{}_{}.cir".format(self.mos_model, self.corner))
            cir.defPar('T', self.temperature)
            self.errors += cir.errors
            if not self.errors:
                # Keep fitted bias data intact; all EKV noise paths use CGBO=0.
                self.full_nn_cir = deepcopy(cir)
                self.nn_cir = deepcopy(cir)
                self.nn_cir.defPar("CGBO_X_{}".format(self.nullor), 0)
                if self.n_in == 2:
                    # Preserve the voltage/current cross spectrum at the differential port.
                    for name in ('V1', 'V2'):
                        element = self.nn_cir.elements[f'{name}_X_{self.nullor}']
                        element.params['noise'] *= self.n_in
                    for name in ('G1', 'G2'):
                        element = self.nn_cir.elements[f'{name}_X_{self.nullor}']
                        element.params['value'] /= self.n_in
                self.ic_crit_L = sp.lambdify(sp.Symbol("L"), self.nn_cir.getParValue("IC_CRIT_X_{}".format(self.nullor)), modules='numpy')
                
    def _H_v(self):
        # Pure network transfer from a series voltage source at the nullator
        # input to the detector, obtained from the dedicated probe source V3,
        # which has no associated controlled (correlated) current source. The
        # referral factor is constructed analytically in _make_noise_eqn.
        f = sp.Symbol("f", positive=True)
        Hv = sl.doLaplace(self.nn_cir, pardefs=self.cir.parDefs, source="V3_X_{}".format(self.nullor), numeric=True).laplace
        Hv = Hv.subs(sl.ini.laplace, 2*sp.pi*sp.I*f)
        self.hv = Hv.as_real_imag()

    def _H_i(self):
        # Pure network transfer from a shunt current source at the nullator
        # input to the detector; I1 carries no noise and no controlled
        # companion, so it serves as the current probe.
        f = sp.Symbol("f", positive=True)
        Hi = sl.doLaplace(self.nn_cir, pardefs=self.cir.parDefs, source="I1_X_{}".format(self.nullor), numeric=True).laplace
        Hi = Hi.subs(sl.ini.laplace, 2*sp.pi*sp.I*f)
        self.hi = Hi.as_real_imag()

    def _Z_n(self):
        voltage = sp.simplify(self.hv[0] + sp.I*self.hv[1])
        self.zn = None if voltage == 0 else (self.hi[0] + sp.I*self.hi[1])/voltage
    
    def _make_noise_eqn(self):
        # Process reselection must invalidate lambdified search parameters.
        self.__dict__.pop('_ic_functions', None)
        self.__dict__.pop('_bias_parameters', None)
        f            = sp.Symbol("f", positive=True)
        IC, ID, W, L = sp.symbols("IC, ID, W, L")
        
        gm   = self.nn_cir.getParValue("g_m_X_{}".format(self.nullor))
        ciss = self.nn_cir.getParValue("c_iss_X_{}".format(self.nullor))
        
        ic_def = self.nn_cir.getParValue("IC_X_{}".format(self.nullor), substitute=False)
        self.nn_cir.defPar("IC_X_{}".format(self.nullor), "IC")
        
        KF   = self.nn_cir.getParValue("K_F_X_{}".format(self.nullor))
        COX  = self.nn_cir.getParValue("C_OX_X_{}".format(self.nullor))
        chi  = self.nn_cir.getParValue("chi_X_{}".format(self.nullor))
        k    = self.nn_cir.getParValue("k")
        T    = self.nn_cir.getParValue("T")
        ns   = self.nn_cir.getParValue("N_s_X_{}".format(self.nullor))
        Gam  = self.nn_cir.getParValue("Gamma_X_{}".format(self.nullor))
        I0   = self.nn_cir.getParValue("I_0_X_{}".format(self.nullor))
        AF   = self.nn_cir.getParValue("AF_X_{}".format(self.nullor))
        
        self.nn_cir.defPar("IC_X_{}".format(self.nullor), ic_def)
        
        coeff_fl = chi * KF / COX
        coeff_th = 4 * k * T * ns * Gam

        def _wf_integral(expr):
            # Numeric integration of a weighted spectral expression over
            # self.freqs. The integrand is real by construction; np.real
            # removes spurious numerical imaginary residues from the
            # lambdified H_v/H_i products.
            expr = sp.N(expr)
            if not expr:
                return 0
            if f in expr.free_symbols:
                fun  = sp.lambdify(f, expr)
                vals = np.asarray(fun(self.freqs))
                return float(np.trapezoid(np.real(vals), self.freqs))
            return float(sp.re(expr))*(self.f_max - self.f_min)

        # Correlation function Xi = Im(Hv)Re(Hi) - Re(Hv)Im(Hi) = -Im(Z_n)|Hv|^2
        Xi    = self.hv[1]*self.hi[0] - self.hv[0]*self.hi[1]
        sq_hv = self.hv[0]**2 + self.hv[1]**2
        sq_hi = self.hi[0]**2 + self.hi[1]**2

        f_alpha1 = _wf_integral(f**(-AF)   * self.sq_mag_wf * sq_hv)
        f_alpha2 = _wf_integral(f**(1-AF)  * self.sq_mag_wf * Xi)
        f_alpha3 = _wf_integral(f**(2-AF)  * self.sq_mag_wf * sq_hi)
        f_beta1  = _wf_integral(             self.sq_mag_wf * sq_hv)
        f_beta2  = _wf_integral(f          * self.sq_mag_wf * Xi)
        f_beta3  = _wf_integral(f**2       * self.sq_mag_wf * sq_hi)

        self.coeffs["alpha1"] = self.n_in * coeff_fl * f_alpha1
        self.coeffs["alpha2"] = 4 * sp.pi * coeff_fl * f_alpha2
        self.coeffs["alpha3"] = 4 * sp.pi**2 * coeff_fl * f_alpha3 / self.n_in
        self.coeffs["beta1"]  = self.n_in * coeff_th * f_beta1
        self.coeffs["beta2"]  = 4 * sp.pi * coeff_th * f_beta2
        self.coeffs["beta3"]  = 4 * sp.pi**2 * coeff_th * f_beta3 / self.n_in

        ic_def = ic_def.subs(sp.Symbol("I_0_X_{}".format(self.nullor)), I0)
        self.coeffs_ID_W_L["alpha1"] = sp.N((self.coeffs["alpha1"]/ciss).subs(IC, ic_def))
        self.coeffs_ID_W_L["alpha2"] = sp.N((self.coeffs["alpha2"]).subs(IC, ic_def))
        self.coeffs_ID_W_L["alpha3"] = sp.N((self.coeffs["alpha3"]*ciss).subs(IC, ic_def))
        self.coeffs_ID_W_L["beta1"]  = sp.N((self.coeffs["beta1"]/gm).subs(IC, ic_def))
        self.coeffs_ID_W_L["beta2"]  = sp.N((self.coeffs["beta2"]*ciss/gm).subs(IC, ic_def))
        self.coeffs_ID_W_L["beta3"]  = sp.N((self.coeffs["beta3"]*ciss**2/gm).subs(IC, ic_def))
        
        ovar_ID_W_L = 0
        for coeff in self.coeffs_ID_W_L.keys():
            ovar_ID_W_L += self.coeffs_ID_W_L[coeff]
            
        self.rms_f_ID_W_L = sp.lambdify((ID, W, L), sp.N(sp.sqrt(ovar_ID_W_L)), modules='numpy')

        gmID_ID_W_L      = self.nn_cir.getParValue("g_m_X_{}".format(self.nullor))/ID
        self.gmID_ID_W_L = sp.lambdify((ID, W, L), sp.N(gmID_ID_W_L), modules='numpy')

        fT_ID_W_L        = self.nn_cir.getParValue("f_T_X_{}".format(self.nullor))
        self.fT_ID_W_L   = sp.lambdify((ID, W, L), sp.N(fT_ID_W_L), modules='numpy')

        ciss_ID_W_L      = self.nn_cir.getParValue("c_iss_X_{}".format(self.nullor))
        self.ciss_ID_W_L = sp.lambdify((ID, W, L), sp.N(ciss_ID_W_L), modules='numpy')

        gm_ID_W_L        = self.nn_cir.getParValue("g_m_X_{}".format(self.nullor))
        self.gm_ID_W_L   = sp.lambdify((ID, W, L), sp.N(gm_ID_W_L), modules='numpy')

    def _search_parameters(self):
        if not hasattr(self, '_ic_functions'):
            ic, length = sp.symbols('IC L')
            self._ic_functions = {
                key: sp.lambdify((ic, length), sp.N(value), modules='numpy')
                for key, value in self.coeffs.items()}
            self._design_i0 = float(self.nn_cir.getParValue(f'I_0_X_{self.nullor}'))
        return self._ic_functions, self._design_i0

    def _validate_voltage_bounds(self):
        if self.vgs_min is None and self.vgs_max is None:
            return
        try:
            lo, hi = float(self.vgs_min), float(self.vgs_max)
            if not (np.isfinite(lo) and np.isfinite(hi) and 0 <= lo < hi):
                raise ValueError
            self.vgs_min, self.vgs_max = lo, hi
        except (TypeError, ValueError):
            self._print_error('Provide both vgs_min and vgs_max as finite '
                              '|VGS| magnitudes in volts, with 0 <= min < max.')

    def _voltage_limited(self):
        return getattr(self, 'vgs_min', None) is not None

    def _bias_args(self, length):
        if not hasattr(self, '_bias_parameters'):
            tag = f'_X_{self.nullor}'
            self._bias_parameters = tuple(float(self.full_nn_cir.getParValue(name+tag))
                                          for name in ('N_s', 'Vth', 'beta_1'))
            self._bias_thermal_voltage = float(self.full_nn_cir.getParValue('U_T'))
        n, threshold, beta = self._bias_parameters
        return float(self.ic_crit_L(length)), n, self._bias_thermal_voltage, threshold, beta

    def _bias_voltage(self, ic, length):
        return ekv_gate_voltage(ic, *self._bias_args(length))

    def _inversion_bounds(self, length, reference=False):
        if reference or not self._voltage_limited():
            return self.IC_MIN, float(self.ic_crit_L(length))
        args = self._bias_args(length)
        return tuple(ekv_inversion_from_voltage(v, *args)
                     for v in (self.vgs_min, self.vgs_max))

    def _inversion_envelope(self):
        # IC_CRIT and both voltage-converted IC endpoints increase with L.
        return self._inversion_bounds(self.l_min)[0], self._inversion_bounds(self.l_max)[1]

    def _voltage_pass(self, voltage):
        if not self._voltage_limited():
            return None
        return bool(np.isfinite(voltage) and
                    self.vgs_min-1e-9 <= abs(voltage) <= self.vgs_max+1e-9)

    def _bias_length_window(self, ic, lower, upper):
        """At fixed IC the fitted |VGS| decreases with L: clip before sampling."""
        if not self._voltage_limited():
            return lower, upper
        vlo, vhi = self._bias_voltage(ic, lower), self._bias_voltage(ic, upper)
        if vlo < self.vgs_min-1e-10 or vhi > self.vgs_max+1e-10:
            return None
        # Retain an endpoint when inversion roundoff leaves the whole slice
        # microscopically outside the bound; do not bracket a nonexistent root.
        if vlo < self.vgs_min:
            return lower, lower
        if vhi > self.vgs_max:
            return upper, upper
        if vlo > self.vgs_max:
            lower = float(np.exp(brentq(
                lambda t: self._bias_voltage(ic, np.exp(t))-self.vgs_max,
                np.log(lower), np.log(upper), xtol=1e-12)))
        if vhi < self.vgs_min:
            upper = float(np.exp(brentq(
                lambda t: self._bias_voltage(ic, np.exp(t))-self.vgs_min,
                np.log(lower), np.log(upper), xtol=1e-12)))
        return lower, upper

    def _trial_model(self, ic, length, reference=False):
        functions, i0 = self._search_parameters()
        if not (self.l_min*(1-1e-12) <= length <= self.l_max*(1+1e-12)):
            return None
        if self._voltage_limited() and not reference:
            if not self._voltage_pass(self._bias_voltage(ic, length)):
                return None
        elif not (self.IC_MIN*(1-1e-12) <= ic <= float(self.ic_crit_L(length))*(1+1e-12)):
            return None
        reference_current = ic*i0*self.w_min/length
        d = float(self.ciss_ID_W_L(reference_current, self.w_min, length))/self.w_min
        ft = float(self.fT_ID_W_L(reference_current, self.w_min, length))
        if not (np.isfinite(d) and d > 0 and np.isfinite(ft) and ft > 0):
            return None
        coefficients = {key: float(fun(ic, length)) for key, fun in functions.items()}
        omega = 2*np.pi*ft
        a = coefficients['alpha1'] + coefficients['beta1']/omega
        b = coefficients['alpha2'] + coefficients['beta2']/omega
        c = coefficients['alpha3'] + coefficients['beta3']/omega
        return dict(ic=ic, l=length, i0=i0, d=d, f_t=ft, omega=omega,
                    a=a, b=b, c=c, delta=coefficients['delta'],
                    c_min=d*self.w_min, coefficients=coefficients)

    @staticmethod
    def _trial_point(model, capacitance):
        width = capacitance/model['d']
        current = model['ic']*model['i0']*width/model['l']
        gm = model['omega']*capacitance
        variance = (model['delta'] + model['a']/capacitance
                    + model['b'] + model['c']*capacitance)
        return dict(ic=model['ic'], l=model['l'], w=width, id=current,
                    g_m=gm, c_iss=capacitance, f_t=model['f_t'],
                    variance=variance, area=width*model['l'],
                    active='W_min' if capacitance <= model['c_min']*(1+1e-9) else 'noise')

    def _resource_capacitance_upper(self, model):
        width = math.inf
        if self.i_max is not None:
            width = min(width, self.current_limit_per_device * model['l'] / (model['i0'] * model['ic']))
        if self.a_max is not None:
            width = min(width, self.area_limit_per_device / model['l'])
        return width * model['d']

    def _fixed_length_trial(self, ic, length, objective, resources=True, reference=False):
        if objective not in SEARCH_OBJECTIVES:
            raise ValueError(f"Unknown search objective: {objective}")
        model = self._trial_model(ic, length, reference=reference)
        if model is None:
            return None
        upper = self._resource_capacitance_upper(model) if resources else math.inf
        if upper < model['c_min'] * (1 - 1e-12):
            return None
        upper = max(upper, model['c_min'])
        window = None
        if objective == 'noise':
            if model['c'] > 0:
                ideal = math.sqrt(model['a'] / model['c'])
            elif model['a'] == 0:
                ideal = model['c_min']
            elif math.isfinite(upper):
                ideal = upper
            else:
                self._trial_failure_states.add('no_finite_minimum')
                return None  # Feasible widths may exist without an attained minimum.
            capacitance = min(upper, max(ideal, model['c_min']))
        else:
            window = capacitance_window(model['a'], model['b'], model['c'],
                self.noise_ceiling_squared-model['delta'], model['c_min'], upper)
            if window is None:
                return None
            capacitance = window[1] if objective in ('area_max', 'current_max') else window[0]
            if not math.isfinite(capacitance):
                self._trial_failure_states.add('unbounded_objective')
                return None
        point = self._trial_point(model, capacitance)
        if not np.isfinite(point['variance']) or point['variance'] < 0:
            return None
        if objective != 'noise' and point['variance'] > self.noise_ceiling_squared * (1 + 1e-12):
            return None
        labels = []
        near = lambda x, y: abs(x-y) <= 1e-8*max(abs(y), 1e-300)
        if near(capacitance, model['c_min']):
            labels.append('W_min')
        if resources and self.i_max is not None and near(point['id'], self.current_limit_per_device):
            labels.append('I_max')
        if resources and self.a_max is not None and near(point['area'], self.area_limit_per_device):
            labels.append('A_max')
        if near(point['variance'], self.noise_ceiling_squared):
            labels.append('noise_budget')
        point['active'] = '+'.join(labels) or ('noise_optimum' if objective == 'noise' else 'interior')
        point['objective'] = (point['variance'] if objective == 'noise' else
                              point['id'] if objective in ('current', 'current_max') else
                              self.n_in**2*point['id']*point['area'] if objective == 'iap' else point['area'])
        if window is not None:
            point['capacitance_window'] = window
        return point

    def _record_search(self, method, search, length=None, resources=True, reference=False):
        record = {key: search[key] for key in (
            'lower', 'upper', 'samples', 'evaluations', 'boundary_selected',
            'sampled_x', 'sampled_objectives', 'secondary_key', 'primary_best',
            'primary_tolerance', 'tie_rtol', 'tie_atol', 'equivalent_candidates')}
        record.update(failure_states=search.get('failure_states', []),
                      method=method, length=length, extrema=len(search['extrema']),
                      resource_limits=resources, reference=reference,
                      i_max=self.current_limit_per_device if resources else None,
                      a_max=self.area_limit_per_device if resources else None,
                      range_source='reference' if reference else
                                   'VGS' if self._voltage_limited() else 'default',
                      vgs_range=None if reference or not self._voltage_limited() else
                                [self.vgs_min, self.vgs_max])
        if search['best'] is not None:
            record.update(ic=search['best']['ic'], objective=search['best']['objective'])
            if search['secondary_key'] is not None:
                record['secondary_objective'] = search['best'][search['secondary_key']]
                record['primary_relative_gap'] = abs(
                    search['best']['objective']-search['primary_best'])/max(abs(search['primary_best']), 1e-300)
        self.search_diagnostics.append(record)
        print(f'{method}: {record["extrema"]} detected local extremum candidates; '
              f'{record["samples"]} log samples, {record["evaluations"]} evaluations.')
        if record['boundary_selected']:
            print('Warning: candidate is at the adopted IC search boundary.')

    def _store_search_point(self, key, point, resources=True, reference=False):
        if point is None:
            self.results[key] = None
            flags = set(self.search_diagnostics[-1].get('failure_states', [])) if self.search_diagnostics else set()
            status = ('unbounded_objective' if 'unbounded_objective' in flags else
                      'no_finite_minimum' if 'no_finite_minimum' in flags else 'no_candidate')
            reason = {'unbounded_objective': 'The feasible objective is unbounded without a finite resource ceiling.',
                      'no_finite_minimum': 'Noise-feasible widths may exist, but no finite minimum-noise point is attained.',
                      'no_candidate': 'No candidate found within the adopted range and resolution.'}[status]
            self.strategy_status[key] = dict(status=status, reason=reason)
            print(f'Warning: {key}: {self.strategy_status[key]["reason"]}')
            return
        if abs(point['id']*point['l']/(self._design_i0*point['w'])/point['ic']-1) > 1e-8:
            raise ValueError('Inconsistent inversion coefficient in search candidate')
        result = self._verify_slicap(point['id'], point['w'], point['l'])
        if result is None:
            self.results[key] = None
            self.strategy_status[key] = dict(status='verification_error',
                                             reason='SLiCAP EKV evaluation failed.')
            return
        current_pass = (self.i_max is None or point['id'] <= self.current_limit_per_device*(1+1e-12)) if resources else None
        area_pass = (self.a_max is None or point['area'] <= self.area_limit_per_device*(1+1e-12)) if resources else None
        model_noise_pass = point['variance'] <= self.noise_ceiling_squared*(1+1e-12)
        result.update(n_in=self.n_in, r=self.r, noise_ceiling_squared=self.noise_ceiling_squared,
                      target_ic=point['ic'], search_objective=point['objective'],
                      ic_residual=abs(result['ic']/point['ic']-1),
                      active_constraint=point['active'], area=point['area'],
                      design_g_m=point['g_m'], design_noise_squared=point['variance'],
                      current_budget_pass=current_pass, area_budget_pass=area_pass,
                      resource_constraints_applied=resources,
                      model_noise_pass=model_noise_pass,
                      selection=point.get('selection'),
                      reference=reference, ic_range=list(self._inversion_bounds(point['l'], reference)),
                      i_max=self.current_limit_per_device if resources else None,
                      a_max=self.area_limit_per_device if resources else None)
        if reference:
            result['vgs_pass'] = None
        result['constraint_context'] = dict(
            i_max=self.current_limit_per_device if resources else None,
            a_max=self.area_limit_per_device if resources else None,
            vgs_min=None if reference else self.vgs_min,
            vgs_max=None if reference else self.vgs_max,
            noise_budget_applied=not reference)
        feasible = model_noise_pass and (not resources or current_pass and area_pass)
        self.strategy_status[key] = dict(status='candidate' if feasible else 'budget_not_met',
            reason=('No budget-compatible candidate found in the reference interval and resolution.'
                    if reference and not model_noise_pass else
                    'EKV candidate; independent BSIM verification remains separate.'),
            model_feasible=feasible, ekv_noise_pass=result['budget_pass'],
            reference=reference, resources_applied=resources)
        self.results[key] = result
        self._check_budget(key, result)

    def _search_length_objective(self, objective, resources=True, reference=False, length=None,
                                 maximize=False, secondary_key=None):
        if objective not in SEARCH_OBJECTIVES:
            raise ValueError(f"Unknown search objective: {objective}")
        length = self.l_spec if length is None else length
        lower, upper = self._inversion_bounds(length, reference)
        self._trial_failure_states = set()
        search = log_search(lambda ic: self._fixed_length_trial(
            ic, length, objective, resources, reference), lower, upper,
            samples=self.IC_SAMPLES, xatol=self.SEARCH_TOL,
            maximize=maximize, secondary_key=secondary_key)
        search['failure_states'] = sorted(self._trial_failure_states)
        if 'unbounded_objective' in self._trial_failure_states:
            search['best'] = None
        self._record_search(objective, search, length, resources, reference)
        return search

    def _technology_noise(self):
        search = self._search_length_objective('noise', resources=False,
                                               reference=True, length=self.l_min)
        self._store_search_point('rms_min_technology', search['best'],
                                 resources=False, reference=True)
        self.limits['rms_min_technology'] = self.results.pop('rms_min_technology')
        self.limits['technology_search'] = deepcopy(self.search_diagnostics[-1])

    def _min_noise_L(self):
        search = self._search_length_objective('noise', resources=False)
        self.results.pop('rms_min_L2', None)
        self._store_search_point('rms_min_L', search['best'], resources=False)
        for point in search['extrema']:
            if search['best'] is not None and max(
                    point['ic']/search['best']['ic'], search['best']['ic']/point['ic']) > 1.5:
                self._store_search_point('rms_min_L2', point, resources=False)
                break

    def _min_noise_budget_L(self):
        if self.i_max is None and self.a_max is None:
            self.results['rms_min_budget_L'] = deepcopy(self.results['rms_min_L'])
            self.strategy_status['rms_min_budget_L'] = dict(
                self.strategy_status['rms_min_L'], reused_from='rms_min_L')
            return
        search = self._search_length_objective('noise')
        self._store_search_point('rms_min_budget_L', search['best'])

    def _min_ids_L(self):
        search = self._search_length_objective('current', secondary_key='area')
        self._store_search_point('ids_min_L', search['best'])

    def _max_ids_L(self):
        search = self._search_length_objective('current_max', maximize=True, secondary_key='area')
        self._store_search_point('ids_max_L', search['best'])

    def _min_iap_L(self):
        search = self._search_length_objective('iap')
        self._store_search_point('iap_min_L', search['best'])

    def _area_L(self):
        for key, objective, maximum in (('area_min_L', 'area_min', False),
                                         ('area_max_L', 'area_max', True)):
            search = self._search_length_objective(objective, maximize=maximum, secondary_key='id')
            self._store_search_point(key, search['best'])

    def lut_current_floor(self, length_min=None):
        """Conservative grid bound, independent of a sampled minimum-current result."""
        length_min = self.l_min if length_min is None else max(self.l_min, length_min)
        _, i0 = self._search_parameters()
        # Both reference and fitted-voltage IC lower endpoints increase with L.
        ic_lower = self._inversion_bounds(length_min)[0]
        return ic_lower * i0 * self.w_min / self.l_max

    def _check_budget(self, label, result):
        # Numerical evaluation must remain consistent with analytical sizing.
        if result is None:
            return
        if result["rms_w"] > 1.001 * math.sqrt(self.noise_ceiling_squared):
            print("Warning: SLiCAP evaluation of the {} candidate exceeds "
                  "the noise budget: rms = {:.2e} {} > "
                  "budget = {:.2e} {}.".format(label, result["rms_w"],
                  self.units, math.sqrt(self.noise_ceiling_squared), self.units))

    def _verify_slicap(self, ID, W, L, label=""):
        if not self.errors:
            ID = abs(ID)
            # Sizing, LUTs and SLiCAP spectra share CGBO=0; BSIM stays independent.
            cir = deepcopy(self.nn_cir)
            cir.defPars({"ID": ID, "W": W, "L": L})
            IC      = float(sp.N(cir.getParValue("IC_X_{}".format(self.nullor))))
            VGS     = float(sp.N(cir.getParValue("VGS_X_{}".format(self.nullor))))
            n_result   = sl.doNoise(cir, pardefs="circuit", numeric=True)
            s_u        = sp.N(n_result.onoise.subs(sl.ini.frequency, sp.Symbol("f", positive=True)))
            s_w        = s_u * self.sq_mag_wf
            rms_u, s_u = self._num_results(s_u, label="Su" + label)
            rms_w, s_w = self._num_results(s_w, label="Sw" + label)
            g_m        = float(sp.N(cir.getParValue("g_m_X_{}".format(self.nullor))))
            c_iss      = float(sp.N(cir.getParValue("c_iss_X_{}".format(self.nullor))))
            design_c   = float(self.ciss_ID_W_L(ID, W, L))
            result     = {'id'    : float(ID),
                          'w'     : W,
                          'l'     : L,
                          'wli'   : float(self.n_in**2 * W * L * ID),
                          'vgs'   : VGS,
                          'vds'   : None,
                          'vsb'   : None,
                          'g_m'   : g_m,
                          'c_iss' : c_iss,
                          'f_t'   : float(sp.N(cir.getParValue("f_T_X_{}".format(self.nullor)))),
                          'gm_id' : g_m/ID,
                          'ic'    : IC,
                          'rms_u' : float(rms_u),
                          'rms_w' : float(rms_w),
                          's_u'   : s_u,
                          's_w'   : s_w}
            result.update(n_in=self.n_in, r=self.r, noise_ceiling_squared=self.noise_ceiling_squared,
                          design_c_iss=design_c,
                          vgs_pass=self._voltage_pass(VGS),
                          design_f_t=float(self.fT_ID_W_L(ID, W, L)),
                          design_rms_w=float(self.rms_f_ID_W_L(ID, W, L)),
                          overlap_fraction=(c_iss-design_c)/design_c,
                          budget_pass=float(rms_w) <= math.sqrt(self.noise_ceiling_squared)*(1+1e-9),
                          budget_pass_tol=float(rms_w) <= 1.001*math.sqrt(self.noise_ceiling_squared),
                          geometry_pass=W >= self.w_min*(1-1e-9)
                              and self.l_min*(1-1e-9) <= L <= self.l_max*(1+1e-9))
            return result
        
    def _check_slicap(self, ID, W, L):
        ID = abs(ID)
        if W < self.w_min:
            self._print_error("Error: channel finger width must be larger than {:.2e} m.".format(self.w_min))
        if W > self.wf_max:
            self._print_error("Error: channel finger width must be smaller than {:.2e} m.".format(self.wf_max))
        if L < self.l_min:
            self._print_error("Error: length must be larger than {:.2e} m.".format(self.l_min))
        if L > self.l_max:
            self._print_error("Error: length must be smaller than {:.2e} m.".format(self.l_max))
        if not self.errors:
            return self._verify_slicap(ID, W, L)
        return None

    def verify_design(self, *, context=None, allow_repartition=False, **kwargs):
        if not isinstance(allow_repartition, bool):
            raise ValueError('allow_repartition must be a boolean.')
        self._allow_repartition = allow_repartition
        if self.status["process"] == True:
            self.errors = 0
            self.error_message = ''
            self.ver_results = {'SLiCAP': None, 'NGspice': None}
            self.verification_artifacts = []
            self.status["verified"] = None
            print("\nVerifying design with NGspice and SLiCAP.")
            required_keys = ["w", "l", "m", "id", "vds", "vsb"]
            args  = self._check_args(required_keys, kwargs)
            W     = args["w"]
            L     = args["l"]
            M     = args["m"]
            ID    = args["id"]
            VDS   = args["vds"]
            VSB   = args["vsb"]
            if isinstance(M, bool) or not isinstance(M, (int, np.integer)) or M < 1:
                self._print_error('Error: M must be a positive integer.')
            if not all(math.isfinite(float(v)) for v in (W, L, ID, VDS, VSB)):
                self._print_error('Error: verification inputs must be finite.')
            if W < self.w_min:
                self._print_error("Error: channel finger width must be larger than {:.2e} m.".format(self.w_min))
            if W > self.wf_max:
                self._print_error("Error: channel finger width must be smaller than {:.2e} m.".format(self.wf_max))
            if L < self.l_min:
                self._print_error("Error: length must be larger than {:.2e} m.".format(self.l_min))
            if L > self.l_max:
                self._print_error("Error: length must be smaller than {:.2e} m.".format(self.l_max))
            if ID <= 0:
                self._print_error("Error: drain current must be positive.")
            if VDS <= 0:
                self._print_error("Error: VDS must be positive.")
            if VSB < 0:
                self._print_error("Error: VSB must be positive.")
            if self.channel.upper() == "P":
                VSB = -VSB
                VDS = -VDS
                ID  = -ID
            self.params = {"W": W, "L": L, "M": M, "ID": ID, "VDS": VDS, "VSB": VSB}
            if not self.errors:
                self.ver_results["SLiCAP"] = self._verify_slicap(ID, W*M, L, label="_slicap")
                self.ver_results["NGspice"] = self._doNoiseNoisyNullorNGspice()
                bounds = dict(i_max=self.current_limit_per_device, a_max=self.area_limit_per_device,
                              vgs_min=self.vgs_min, vgs_max=self.vgs_max,
                              noise_budget_applied=True) if context is None else dict(context)
                predicted = float(self.rms_f_ID_W_L(abs(ID), W*M, L))
                for engine, result in self.ver_results.items():
                    if isinstance(result, dict) and result.get('vgs') is not None:
                        devices = result.get('devices') or [result]
                        vlo, vhi = bounds.get('vgs_min'), bounds.get('vgs_max')
                        result['vgs_pass'] = (None if vlo is None else all(
                            vlo-1e-9 <= abs(device['vgs']) <= vhi+1e-9 for device in devices))
                        result['budget_pass'] = (result['rms_w'] <= math.sqrt(self.noise_ceiling_squared)*(1+1e-9)
                            if bounds.get('noise_budget_applied', True) else None)
                        result['area'] = result['w'] * result['l']
                        imax, amax = bounds.get('i_max'), bounds.get('a_max')
                        result['i_max'], result['a_max'] = imax, amax
                        result['current_budget_pass'] = None if imax is None else all(
                            abs(device['id']) <= imax*(1+1e-12) for device in devices)
                        result['area_budget_pass'] = None if amax is None else all(
                            device['w']*device['l'] <= amax*(1+1e-12) for device in devices)
                        result['constraint_context'] = dict(bounds)
                        result['rms_error_percent'] = 100*(result['rms_w']/predicted-1) if predicted > 0 else None
            if not self.errors:
                self.status["verified"] = True
            else:
                self.status["verified"] = False
            self._print_ver_results()     
            
    def _print_application_data(self):
        print("\n\n=============================================")
        print("Application data")
        print("=============================================")
        print("\nRequired RMS weighted output noise           : {:.2e} {}".format(self.rms_noise, self.units))
        print("Minimum noise amplifier concept              : {:.2e} {}".format(self.limits["concept"]["rms_w"], self.units))
        print("Frequency range                              : {:.2e} ... {:.2e} Hz".format(self.f_min, self.f_max))
        print("Common circuit temperature                    : {:.6g} K".format(self.temperature))
        print("\nNoise weighting filters")
        for key in self.filters.keys():
            print("---------------------------------------------")
            print("Type  :", key)
            for subkey, value in self.filters[key].items():
                label = (subkey + " " * max(0, 6 - len(subkey)))
                if subkey.lower() == "f_c" or subkey.upper() == 'B':
                    print("{}: {:.2e}".format(label, value))
                else:
                    print("{}: {}".format(label, value))
        print("=============================================\n")
    
    def _print_design_limits(self):
        print(f'\nTechnology noise assessment: {self.mos_model} {self.corner}')
        row = self.limits.get('rms_min_technology')
        search = self.limits.get('technology_search', {})
        if row:
            print(f'L = {row["l"]:.3e} m; IC range '
                  f'[{search["lower"]:.3e}, {search["upper"]:.3e}]')
            print(f'RMS = {row["rms_w"]:.3e} {self.units}')
        else:
            print('No finite candidate found in the adopted search.')
        print('Application resource and driving-voltage constraints are not applied.')

    def _print_result_dict(self, result_dict, heading):
        for method, result in result_dict.items():
            print("\n\n===================================")
            print("{}: {}".format(heading, method))
            print("===================================")
            try:
                for key, value in result.items():
                    if key in ("s_u", "s_w", "design_rms_w", "reference") or value is None:
                        continue
                    label = key + "." * max(0, 8 - len(key))
                    try:
                        print("{} : {:.2e}".format(label, value))
                    except (TypeError, ValueError):
                        pass
            except AttributeError:
                pass

    def _print_results(self):
        print(IAP_DEFINITION)
        self._print_result_dict(
            {label: self.results.get(key) for label, key in DESIGN_STRATEGIES}, "Strategy")

    def _print_ver_results(self):
        self._print_result_dict(self.ver_results, "Verified results method")

    #####################################################################################
    # Functions for noise verification with NGspice
    #
    def _doNoiseNoisyNullorNGspice(self):
        original = dict(self.params)
        errors, message = self.errors, self.error_message
        attempts = []
        self.verification_attempts = attempts
        factors = (1, 2, 4, 8) if getattr(self, '_allow_repartition', False) else (1,)
        try:
            for factor in factors:
                width = original['W']/factor
                if width < self.w_min:
                    break
                self.params = dict(original, W=width, M=original['M']*factor)
                self.errors, self.error_message = errors, message
                self._bias_failure_kind = None
                self._bias_reference = None
                self._fixed_bias_cache = {}
                self._verification_nodeset = None
                self._bias_solver_method = 'original'
                self._nullor_solver_method = 'original'
                first_artifact = len(self.verification_artifacts)
                result = self._noise_nullor_attempt()
                attempts.append(dict(factor=factor, instance_width=width,
                    multiplicity=self.params['M'], success=result is not None,
                    bias_solver=self._bias_solver_method, network_solver=self._nullor_solver_method,
                    reference=deepcopy(self._bias_reference),
                    error=self.error_message[len(message):],
                    artifacts=self.verification_artifacts[first_artifact:]))
                if result is not None:
                    self.errors, self.error_message = errors, message
                    result.update(repartition_factor=factor,
                        original_decomposition=dict(instance_width=original['W'], multiplicity=original['M']),
                        effective_decomposition=dict(instance_width=width, multiplicity=self.params['M']),
                        verification_attempts=deepcopy(attempts))
                    start, end = attempts[0]['reference'], attempts[-1]['reference']
                    if start and end:
                        result['reference_changes'] = dict(
                            vgs_delta=end['V_GS']-start['V_GS'],
                            gm_percent=100*(end['gm']/start['gm']-1))
                    if factor != 1:
                        print(f'BSIM verification recovered with width/M repartition k={factor}.')
                    return result
                if self._bias_failure_kind == 'outside_bias_range':
                    break
            self.errors, self.error_message = errors, message
            detail = attempts[-1]['error'] if attempts else 'No legal width decomposition.'
            self._print_error('Error: BSIM verification recovery exhausted. '+detail)
            return None
        finally:
            self.params = original

    def _noise_nullor_attempt(self):
        source = self.cir.source
        if source[0] is not None:
            source = source[0]
        elif source[1] is not None:
            source = source[1]
        out = None   # ensure defined even if an early error skips the body
        # Determine the bias voltage VGS
        VGS = self._find_VGS()
        self.params["VGS"] = VGS
        self.params['f_min'] = self.f_min
        self.params['f_max'] = self.f_max
        if VGS is None:
            return None
        if self.n_in == 2:
            try:
                self._prepare_differential_bias()
            except (NgspiceRunError, ValueError) as exc:
                self._print_error('Error: differential tail bias failed. ' + str(exc))
                return None
        if not self.errors:
            # Create the spice noisy-nullor circuit
            self._slicap2spice_noisy_nullor()
            circuit = self.mos_model + "_" + self.corner + "_nn"
            names = self._verification_device_names()
            bias, last_error = None, "No valid NoisyNullor operating point."
            # Retry the same F1=1, H1=1 circuit with initial guesses, not a new gain.
            scales = (False, True) if self.nullor_gain is None else (False,)
            self._verification_nodeset = None
            self._nullor_solver_method = 'original'
            for assisted in scales:
                self._nullor_transresistance = 1.0
                if assisted:
                    self._verification_nodeset = self._nullor_seed_guesses()
                    self._nullor_solver_method = 'original_nodeset'
                self._create_spice_noisy_nullor_subcircuit()
                try:
                    trial = self._verification_spice(circuit, "OP", names).scalars()
                    self._validate_verification_bias(trial)
                    bias = trial
                    break
                except (NgspiceRunError, ValueError) as exc:
                    last_error = str(exc)
            if bias is None:
                self._print_error("Error: NoisyNullor DC verification failed. " + last_error)
                return None
            try:
                out = {}
                # Run noise (unweighted) analysis with NGspice
                simCmd                      = "NOISE V(OUT_unweighted_noise) {} dec {} {} {}".format(source, self.points, self.f_min, self.f_max)
                noise_names = {"S_u_spice": "onoise_spectrum"}
                for key, expression in names.items():
                    if key.endswith('_ext') or '_ext' in key:
                        expression = re.sub(r'(?<![\w.])([vi])\(', r'op1.\1(', expression)
                    noise_names[key] = f'0*frequency+({expression})'
                if self.n_in == 2:
                    simCmd += ' 1'
                    noise_names.update({f'S_u_m{i}': f'onoise.m.x_{self.nullor.lower()}.m{i}'
                                        for i in (1, 2)})
                try:
                    unweighted_spectrum = self._verification_spice(circuit, simCmd, noise_names, squared_noise=True)
                    noise_bias = {key: float(unweighted_spectrum.vectors[key][0]) for key in names}
                    self._validate_verification_bias(noise_bias)
                    self._verification_noise_power(unweighted_spectrum.scale, unweighted_spectrum.vectors['S_u_spice'])
                except (NgspiceRunError, ValueError):
                    self._verification_nodeset = self._nullor_seed_guesses()
                    self._nullor_solver_method = 'original_nodeset'
                    unweighted_spectrum = self._verification_spice(circuit, simCmd, noise_names, squared_noise=True)
                # NOISE performs its own OP solve; validate that actual bias too.
                bias = {key: float(unweighted_spectrum.vectors[key][0]) for key in names}
                self._validate_verification_bias(bias)
                frequencies                 = unweighted_spectrum.scale
                u_spectrum                  = unweighted_spectrum.vectors["S_u_spice"]
                RMSnoise_u                  = math.sqrt(self._verification_noise_power(frequencies, u_spectrum))
                # Apply noise weighting filters and calculate weighted spectrum and weighted RMS
                f = sp.Symbol("f", positive=True)
                mag_sq_func                 = sp.lambdify(f, self.sq_mag_wf)
                mag_sq_num                  = mag_sq_func(frequencies)
                w_spectrum                  = mag_sq_num * u_spectrum
                u_spectrum_trace            = sl.trace([frequencies, np.sqrt(u_spectrum)])
                u_spectrum_trace.label      = "Su_spice"
                w_spectrum_trace            = sl.trace([frequencies, np.sqrt(w_spectrum)])
                w_spectrum_trace.label      = "Sw_spice"
                # Put output in dictionary
                out["s_u"]                  = u_spectrum_trace
                out["s_w"]                  = w_spectrum_trace
                out["l"]                    = self.params["L"]
                out["id"]                   = bias["I_DS"]
                out["g_m"]                  = bias["gm"]
                out['gm_id']                = out['g_m']/abs(out['id'])
                out["w"]                    = self.params["W"] * self.params["M"]
                out["l"]                    = self.params["L"]
                out["wli"]                  = self.n_in**2 * self.params["W"] * self.params["L"] * abs(bias["I_DS"]) * self.params["M"]
                out["vgs"]                  = bias["V_GS"]
                out["vds"]                  = bias["V_DS"]
                out["vsb"]                  = bias["V_SB"]
                out["rms_u"]                = RMSnoise_u
                out["rms_w"]                = math.sqrt(self._verification_noise_power(frequencies, u_spectrum, mag_sq_num))
                out['devices']              = self._verification_device_results(bias)
                out.update(out['devices'][0]['capacitance_report'])
                out["dc_vgs_error"]          = self._verification_bias_error(bias)
                out["dc_channel_current_relative_difference"] = max(
                    abs(abs(device['id'])/abs(self.params['ID'])-1) for device in out['devices'])
                out["bias_current_relative_error"] = self._bsim_bias_current_residual
                out["nullor_transresistance"] = self._nullor_transresistance
                out['bias_solver'] = self._bias_solver_method
                out['network_solver'] = self._nullor_solver_method
                out['n_in'] = self.n_in
                out['r'] = self.r
                out['bsim_implementation'] = 'matched_pair' if self.n_in == 2 else 'single_device'
                out['parameter_scope'] = 'per_device'
                out['rms_scope'] = 'total_output'
                out['dc_success'] = True
                out['terminal_current_source'] = 'fixed_terminal_replay'
                out['vdsat'] = bias['V_DSAT']
                # BSIM instance voltages use the device-type-normalized convention.
                out['voltage_convention'] = 'ngspice_type_normalized_internal'
                out['forward_saturation_estimate'] = all(
                    device['forward_saturation_estimate'] for device in out['devices'])
                if self.n_in == 2:
                    out['tail_current'] = self._differential_tail_current
                    for i, device in enumerate(out['devices'], 1):
                        power = float(np.trapezoid(
                            unweighted_spectrum.vectors[f'S_u_m{i}'] * mag_sq_num, frequencies))
                        device['noise_mean_square'] = power
                        device['noise_power_fraction'] = power/out['rms_w']**2 if out['rms_w'] else None
                out["verification_artifacts"] = list(self.verification_artifacts)
            except (NgspiceRunError, ValueError, KeyError) as exc:
                self._print_error("Error: NoisyNullor noise simulation failed. " + str(exc))
                return None
        return out

    def _nullor_seed_guesses(self):
        tag = f'x_{self.nullor}.'
        if self.n_in == 2:
            return {tag+'g1': self.params['VGS'], tag+'g2': self.params['VGS'],
                    tag+'gc': self.params['VGS'], tag+'d1': self.params['VDS'],
                    tag+'d2': self.params['VDS'], tag+'s': 0,
                    tag+'b': -self.params['VSB'], tag+'q': 0}
        # The signal-model input differential dc voltage is zero; no new bias source is added.
        return {tag+'g': self.params['VGS'], tag+'d': self.params['VDS'],
                tag+'b': -self.params['VSB']}

    def _verification_spice(self, circuit, command, names, *, parameters=None, squared_noise=False):
        options = ({"reltol": 1e-6, "abstol": 1e-15, "vntol": 1e-9}
                   if circuit.endswith('_bias') or self.n_in == 2 else {})
        options['temp'] = self.temperature - 273.15
        if squared_noise:
            options['keepopinfo'] = None
        try:
            result = run_ngspice(
                Path(sl.ini.cir_path) / (circuit + ".cir"), command, names,
                executable=sl.ini.ngspice, project_dir=Path.cwd(),
                parameters=self.params if parameters is None else parameters,
                squared_noise=squared_noise, timeout=10,
                nodeset=getattr(self, '_verification_nodeset', None), options=options)
        except NgspiceRunError as exc:
            self.verification_artifacts.append(str(exc.artifacts))
            raise
        self.verification_artifacts.append(str(result.artifacts))
        if circuit.endswith("_nn"):
            subcircuit = Path(sl.ini.cir_path) / (
                f"SPICE_{self.bsim_lib_short}_{self.mos_model}_{self.corner}.lib")
            (result.artifacts / "noisy_nullor.lib").write_text(subcircuit.read_text())
        return result

    def _verification_device_names(self):
        fields = {'I_DS': 'id', 'V_DS': 'vds', 'V_GS': 'vgs',
                  'V_DSAT': 'vdsat', 'gm': 'gm'}
        names = {}
        tag = f'x_{self.nullor}.'
        source = tag+'s' if self.n_in == 2 else self.cir.elements[self.nullor].nodes[3]
        source_voltage = '0' if source == '0' else f'v({source})'
        for i in range(1, self.n_in+1):
            suffix = '' if i == 1 else str(i)
            prefix = f'@m.x_{self.nullor}.m{i}'
            names.update({key+suffix: f'{prefix}[{field}]' for key, field in fields.items()})
            names['V_SB'+suffix] = f'-{prefix}[vbs]'
            drain = tag+(f'd{i}' if self.n_in == 2 else 'd')
            gate = tag+(f'g{i}' if self.n_in == 2 else 'g')
            names['V_DS_ext'+suffix] = f'v({drain})-({source_voltage})'
            names['V_GS_ext'+suffix] = f'v({gate})-({source_voltage})'
            names['V_SB_ext'+suffix] = f'({source_voltage})-v({tag}b)'
        return names

    @staticmethod
    def _verification_current_close(actual, target):
        return math.isfinite(actual) and abs(actual-target) <= 1e-12+1e-3*abs(target)

    @staticmethod
    def _verification_noise_power(frequencies, spectrum, weight=1):
        f = np.asarray(frequencies, dtype=float)
        s = np.asarray(spectrum, dtype=float)
        w = np.broadcast_to(np.asarray(weight, dtype=float), s.shape)
        if (f.ndim != 1 or s.shape != f.shape or len(f) < 2 or
                not np.all(np.isfinite(f)) or not np.all(np.isfinite(s)) or
                not np.all(np.isfinite(w)) or np.any(f <= 0) or
                np.any(np.diff(f) <= 0) or np.any(s < 0) or np.any(w < 0)):
            raise ValueError('Invalid BSIM noise spectrum, frequency grid or weighting.')
        power = float(np.trapezoid(s*w, f))
        if not math.isfinite(power) or power < 0:
            raise ValueError('Invalid integrated BSIM noise power.')
        return power

    def _validate_verification_bias(self, bias):
        if self._verification_bias_error(bias) > self.max_bias_error:
            raise ValueError('NoisyNullor internal VGS differs from its independent BSIM reference.')
        for i in range(1, self.n_in+1):
            suffix = '' if i == 1 else str(i)
            vd, vb, vg = (bias[key+suffix] for key in ('V_DS_ext', 'V_SB_ext', 'V_GS_ext'))
            if abs(vd-self.params['VDS']) > 1e-3 or abs(vb-self.params['VSB']) > 1e-3:
                raise ValueError(f'M{i} external VDS/VSB does not reproduce the requested bias.')
            # Replay actual terminal voltages without inserting a source in the feedback network.
            reference = self._fixed_terminal_point(vg, vds=vd, vsb=vb)
            if (not self._verification_current_close(reference['I_terminal'], self.params['ID']) or
                    not self._verification_current_close(bias['I_DS'+suffix], reference['I_DS']) or
                    abs(bias['V_GS'+suffix]-reference['V_int']) > self.max_bias_error or
                    abs(bias['V_DS'+suffix]-reference['V_DS_int']) > 1e-3 or
                    abs(bias['V_SB'+suffix]-reference['V_SB_int']) > 1e-3):
                raise ValueError(f'M{i} does not reproduce the fixed-terminal BSIM working point.')
            bias['I_terminal'+suffix] = reference['I_terminal']
            bias['terminal_error'+suffix] = abs(reference['I_terminal']-self.params['ID'])
        return bias

    def _verification_bias_error(self, bias):
        return max(abs(bias['V_GS'+('' if i == 1 else str(i))]-self.params['V_int'])
                   for i in range(1, self.n_in+1))

    @staticmethod
    def _verification_capacitance_result(bias, suffix=''):
        device = 'M' + (suffix or '1')
        raw = {}
        for field in ('ciss', 'cgso', 'cgdo', 'cgbo', 'gm'):
            try:
                value = float(bias[field+suffix])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f'{device}: required BSIM OP field {field+suffix!r} '
                                 'is missing or invalid; capacitance reporting requires '
                                 'cgg, cgso, cgdo and cgbo instance outputs.') from exc
            if not math.isfinite(value):
                raise ValueError(f'{device}: BSIM OP field {field+suffix!r} must be finite.')
            raw[field] = value
        # OP outputs already include M; do not scale by M or N_in again.
        try:
            overlap = math.fsum(raw[field] for field in ('cgso', 'cgdo', 'cgbo'))
            total = math.fsum((raw['ciss'], overlap))
        except OverflowError as exc:
            raise ValueError(f'{device}: total BSIM input capacitance must be finite.') from exc
        if not math.isfinite(total) or total <= 0:
            raise ValueError(f'{device}: total BSIM input capacitance must be finite and positive.')
        ft = raw['gm']/(2*math.pi)/total
        if not math.isfinite(ft):
            raise ValueError(f'{device}: total-capacitance BSIM f_t must be finite.')
        intrinsic_ft = raw['gm']/(2*math.pi)/raw['ciss'] if raw['ciss'] > 0 else None
        if intrinsic_ft is not None and not math.isfinite(intrinsic_ft):
            intrinsic_ft = None
        return dict(c_gg=raw['ciss'], c_gso=raw['cgso'], c_gdo=raw['cgdo'],
                    c_gbo=raw['cgbo'], c_overlap=overlap, c_iss=total, f_t=ft,
                    f_t_intrinsic=intrinsic_ft,
                    capacitance_definition='ngspice_op_cgg_plus_overlap',
                    capacitance_source='op_fields', capacitance_status='available',
                    capacitance_detail='BSIM OP cgg + cgso + cgdo + cgbo at the verified terminal bias.')

    def _capacitance_probe_circuit(self, bias, suffix):
        vgs, vds, vsb = (float(bias[key+suffix]) for key in ('V_GS_ext', 'V_DS_ext', 'V_SB_ext'))
        if not all(math.isfinite(value) for value in (vgs, vds, vsb)):
            raise ValueError('Capacitance probe requires finite verified terminal voltages.')
        circuit = self.mos_model+self.corner+'_capacitance_'+(suffix or '1')+'_bias'
        lines = self._spice_fixed_terminal_bias_circuit()[:2]
        lines.extend([
            f'M_cap D G S B {self.mos_model} W={self.params["W"]} '
            f'L={self.params["L"]} M={self.params["M"]}\n',
            f'VDS D 0 DC {vds}\n', f'VGS G 0 DC {vgs} AC 1\n',
            'VS S 0 DC 0\n', f'VB B 0 DC {-vsb}\n', '.end\n'])
        (Path(sl.ini.cir_path)/(circuit+'.cir')).write_text(''.join(lines), encoding='utf-8')
        return circuit

    def _validate_capacitance_probe(self, point, bias, suffix):
        if not self._verification_current_close(point['I_DS'], bias['I_DS'+suffix]):
            raise ValueError('Capacitance probe did not reproduce the verified drain current.')
        for key in ('V_GS', 'V_DS', 'V_SB'):
            if not math.isclose(point[key], bias[key+suffix], rel_tol=0., abs_tol=1e-5):
                raise ValueError('Capacitance probe did not reproduce verified '+key+'.')

    def _verification_capacitance(self, bias, suffix='', *, method='auto'):
        if method not in ('auto', 'op', 'port'):
            raise ValueError('Capacitance method must be auto, op or port.')
        errors = []
        core = dict(I_DS='@m_cap[id]', V_GS='@m_cap[vgs]',
                    V_DS='@m_cap[vds]', V_SB='-@m_cap[vbs]')
        try:
            circuit = self._capacitance_probe_circuit(bias, suffix)
            gm = float(bias['gm'+suffix])
            if not math.isfinite(gm) or gm <= 0:
                raise ValueError('Capacitance reporting requires positive verified gm.')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors.append('Probe setup: '+str(exc))
        else:
            if method in ('auto', 'op'):
                names = dict(core, ciss='@m_cap[cgg]', cgso='@m_cap[cgso]',
                             cgdo='@m_cap[cgdo]', cgbo='@m_cap[cgbo]')
                try:
                    point = self._verification_spice(circuit, 'OP', names, parameters={}).scalars()
                    self._validate_capacitance_probe(point, bias, suffix)
                    return self._verification_capacitance_result(dict(point, gm=gm))
                except (NgspiceRunError, ValueError, KeyError, TypeError) as exc:
                    errors.append('OP fields: '+str(exc))
            if method in ('auto', 'port'):
                names = {key: f'real(0*frequency+({expression}))' for key, expression in core.items()}
                names['capacitance'] = 'real(-imag(i(VGS))/(2*pi*frequency))'
                try:
                    result = self._verification_spice(circuit, 'AC LIN 3 10 100', names, parameters={})
                    for index in range(len(result.scale)):
                        self._validate_capacitance_probe(
                            {key: float(result.vectors[key][index]) for key in core}, bias, suffix)
                    caps = np.asarray(result.vectors['capacitance'], dtype=float)
                    if not np.all(np.isfinite(caps)) or np.any(caps <= 0):
                        raise ValueError('Port capacitance must be finite and positive.')
                    spread = float(np.ptp(caps)/np.max(caps))
                    if spread > 1e-3:
                        raise ValueError('Port capacitance is not stable between 10 and 100 Hz.')
                    capacitance = float(caps[-1])
                    ft = gm/(2*math.pi)/capacitance
                    if not math.isfinite(ft):
                        raise ValueError('Port-derived fT is not finite.')
                    return dict(c_gg=None, c_gso=None, c_gdo=None, c_gbo=None, c_overlap=None,
                        c_iss=capacitance, f_t=ft, f_t_intrinsic=None,
                        capacitance_definition='verified_bias_port_admittance',
                        capacitance_source='port_admittance', capacitance_status='available',
                        capacitance_frequency_hz=float(result.scale[-1]),
                        capacitance_relative_spread=spread,
                        capacitance_detail='Port capacitance at the verified terminal bias; '
                            'stable between 10 and 100 Hz. '+(' '.join(errors) if errors else ''))
                except (NgspiceRunError, ValueError, KeyError, TypeError) as exc:
                    errors.append('Port extraction: '+str(exc))
        detail = 'ciss/fT unavailable; DC and noise verification remain independent. '+' '.join(errors)
        print(detail)
        return dict(c_gg=None, c_gso=None, c_gdo=None, c_gbo=None, c_overlap=None,
                    c_iss=None, f_t=None, f_t_intrinsic=None,
                    capacitance_definition=None, capacitance_source='unavailable',
                    capacitance_status='unavailable', capacitance_detail=detail)

    def _verification_device_results(self, bias):
        devices = []
        for i in range(1, self.n_in+1):
            suffix = '' if i == 1 else str(i)
            values = {key: bias[name+suffix] for key, name in {
                'id': 'I_DS', 'g_m': 'gm', 'vgs': 'V_GS',
                'vds': 'V_DS', 'vsb': 'V_SB', 'vdsat': 'V_DSAT'}.items()}
            values.update(name=f'M{i}', w=self.params['W']*self.params['M'],
                          l=self.params['L'], parameter_scope='per_device')
            values['area'] = values['w']*values['l']
            report = self._verification_capacitance(bias, suffix)
            values.update(report, capacitance_report=report)
            values['gm_id'] = values['g_m']/abs(values['id'])
            values['dc_vgs_error'] = abs(values['vgs']-self.params['V_int'])
            values.update(vgs_external=bias['V_GS_ext'+suffix],
                          vds_external=bias['V_DS_ext'+suffix],
                          vsb_external=bias['V_SB_ext'+suffix],
                          terminal_current=bias['I_terminal'+suffix],
                          terminal_current_error=bias['terminal_error'+suffix],
                          terminal_current_source='fixed_terminal_replay')
            values['forward_saturation_estimate'] = bool(
                values['vds'] > 0 and abs(values['vds']) >= abs(values['vdsat']))
            devices.append(values)
        return devices

    def _prepare_differential_bias(self):
        reference = self._fixed_terminal_point(self.params['VGS'])
        tail = 2*reference['I_source']
        if not math.isfinite(tail) or tail*self.params['ID'] <= 0:
            raise ValueError('The independent BSIM source current has invalid polarity.')
        self._differential_tail_current = tail
        self.params['V_int'] = reference['V_int']

    def _R_noise_suffix(self, param_fields, ref_des):
        # Map SLiCAP resistor noise parameters to NGspice:
        # noisetemp = 0 (or absent) -> ' noisy=0' (noiseless resistor);
        # noisetemp = T             -> standard thermal noise (no suffix).
        # Other noise temperatures and noiseflow != 0 cannot be represented
        # by a plain NGspice resistor: a warning is printed and standard
        # thermal noise is used.
        pars = {}
        for field in param_fields:
            if "=" in field:
                name, expr = field.split("=", 1)
                pars[name.lower()] = expr.strip("{}")

        def _num(name):
            if name not in pars:
                return 0.0
            try:
                return float(sp.N(sl.fullSubs(sp.sympify(pars[name]),
                                              self.cir.parDefs)))
            except (TypeError, ValueError):
                return None

        try:
            T_val = float(sp.N(sl.fullSubs(sp.Symbol("T"), self.cir.parDefs)))
        except (TypeError, ValueError):
            T_val = None

        ntemp = _num("noisetemp")
        nflow = _num("noiseflow")
        if ntemp == 0:
            return " noisy=0"
        if (T_val is not None and ntemp is not None and nflow == 0 and
                abs(ntemp - T_val) <= 1e-9 * T_val):
            return ""
        print("Warning: {}: noise model (noisetemp={}, noiseflow={}) cannot be "
              "represented in NGspice; verified with standard thermal noise.".format(
              ref_des, pars.get("noisetemp", "0"), pars.get("noiseflow", "0")))
        return ""

    def _slicap2spice_noisy_nullor(self):
        source  = self.cir.source
        params  = self.params | self.cir.parDefs
        if source[0] != None:
            source = source[0]
        elif source[1] != None:
            source = source[1]
        detector = self.cir.detector
        # Create a simple spice netlist of the expanded circuit, only copying
        # elements with their nodes, refs and value parameter
        netlist = self._createSPICEnetlist()
        # Replace some elements with sub circuits
        # Name of noisy-nullor subcircuit must be "noisy_nullor"
        SUBCIRCUITS = {"W": ["Gyrator", "g"], "T": ["Transformer", "n"], "N": ["Nullor", ""]}
        lines = netlist.splitlines()
        spice_lines = [lines[0]]
        for i in range(1, len(lines) - 1):
            fields = lines[i].split()
            if lines[i][0] != ".":
                ref_des = fields[0]
                device_type = ref_des[0].upper()
                # Determine the structure if the input line for this device
                id, n_nodes, n_refs, value, models = _DEVICES[device_type]
                if device_type in SUBCIRCUITS.keys():
                    # convert the selected nullor into a noisy nullor and pass the values to this subcircuit
                    if ref_des == self.nullor:
                        value   = "noisy_nullor"
                        par_def = ""
                    elif device_type == "N":
                        value = SUBCIRCUITS[device_type][0]
                        par_def = ""
                    elif value != None:
                        # Transformer and gyrator subcircuits have one parameter
                        par_def = SUBCIRCUITS[device_type][1] + "=" + value
                    else:
                        par_def = ""
                    # make it a subcircuit
                    ref_des = "X_" + ref_des
                elif ref_des == source:
                    # NGspice requires AC analysis with noise analysis
                    value = "DC 0 AC 1 0"
                else:
                    value = fields[2+n_nodes+n_refs].split("=")[1]
                    if device_type == "R":
                        value += self._R_noise_suffix(fields[2+n_nodes+n_refs:], ref_des)
                # Create the line 
                spice_line = ref_des
                for j in range(1, n_nodes + 1):
                    spice_line += " " + fields[j]
                for j in range(n_refs):
                    spice_line += " " + fields[j+1+n_nodes]
                if value != None:
                    if device_type in SUBCIRCUITS.keys():
                        spice_line += " " + value + " " + par_def
                    else:
                        spice_line += " " + value
                spice_lines.append("" + spice_line)
            elif fields[0].lower() == ".param":
                line = ".param " + fields[1] + " = {" + fields[2] + "}"
                spice_lines.append(line)
        spice_lines.append('.inc "{}SPICE.lib"'.format(sl.ini.main_lib_path))
        if detector[0][0].lower() == "i":
            v_src = detector[0].split("_")[1]
            spice_lines.append("H_unweighted_output OUT_unweighted_noise 0 {} 1".format(v_src))
        else:
            if detector[0][0].lower() == "v":
                nodeP = detector[0].split("_")[1]
            else:
                nodeP = '0'
            if detector[1] is not None:
                if detector[1][0].lower() == "v":
                    nodeN = detector[1].split("_", 1)[1]
            else:
                nodeN = '0'
            spice_lines.append("E_unweighted_output OUT_unweighted_noise 0 {} {} 1".format(nodeP, nodeN))
        for i in range(len(spice_lines)):
            if spice_lines[i] == ".end":
                spice_lines[i] = ""
        # Include the subcircuit definition
        library = Path(sl.ini.cir_path) / f'SPICE_{self.bsim_lib_short}_{self.mos_model}_{self.corner}.lib'
        spice_lines.append(f'.inc "{_spice_library_path(library)}"')
        spice_lines += [".end"]
        netlist = "\n".join(spice_lines)
        with open(sl.ini.cir_path + self.mos_model + "_" + self.corner + "_nn.cir", "w") as f:
            f.write(netlist)
        return
       
    def _spice_fixed_terminal_bias_circuit(self):
        # Fixed terminal voltages avoid the singular tanh/current-nullor servo.
        cir_lines = ["bias circuit\n"]
        wrap_file_name = sl.ini.user_lib_path + 'Wrappers/' + self.bsim_lib_short + '_wrapper.l'
        if os.path.isfile(wrap_file_name):
            cir_lines.append('.{} "{}" {}\n'.format(self.lib_type, _spice_library_path(wrap_file_name), self.corner))
        else: 
            cir_lines.append('.{} "{}" {}\n'.format(self.lib_type, _spice_library_path(self.bsim_lib), self.corner))
        cir_lines.append("M_bias D G S 0 {} W={} L={} M={}\n".format(self.mos_model, self.params["W"], self.params["L"], self.params["M"]))
        cir_lines.append("VDS D S DC {}\n".format(self.params["VDS"]))
        cir_lines.append("VSB S 0 DC {}\n".format(self.params["VSB"]))
        cir_lines.append("VGS G S DC {VGS}\n")
        cir_lines.append(".end\n")
        return cir_lines
    
    def _spice_noisy_nullor_bias_circuit(self):
        lines = self._spice_fixed_terminal_bias_circuit()
        lines = [line for line in lines if not line.startswith('VGS ')]
        lines.insert(-1, "ID S D DC {}\n".format(self.params['ID']))
        lines.insert(-1, "F1 S D VDS 1\n")
        sign = '-' if self.channel.upper() == 'P' else '+'
        lines.insert(-1, "B1 G S V={%s*(1%stanh(I(VDS)))}\n" % (self.params['VDS'], sign))
        return lines

    def _fixed_terminal_point(self, vgs, *, vds=None, vsb=None):
        vds = self.params['VDS'] if vds is None else float(vds)
        vsb = self.params['VSB'] if vsb is None else float(vsb)
        vgs = float(vgs)
        cache = getattr(self, '_fixed_bias_cache', None)
        if cache is None:
            self._fixed_bias_cache = cache = {}
        key = (self.params['W'], self.params['L'], self.params['M'], vgs, vds, vsb, self.temperature)
        if key not in cache:
            circuit = self.mos_model+self.corner+'_reference_bias'
            path = Path(sl.ini.cir_path)/(circuit+'.cir')
            lines = self._spice_fixed_terminal_bias_circuit()[:2]
            # Separate supply returns allow direct drain/source current observation here.
            lines.extend([
                f'M_bias D G S B {self.mos_model} W={self.params["W"]} '
                f'L={self.params["L"]} M={self.params["M"]}\n',
                f'VDS D 0 DC {vds}\n', f'VGS G 0 DC {vgs}\n',
                'VS S 0 DC 0\n', f'VB B 0 DC {-vsb}\n', '.end\n'])
            path.write_text(''.join(lines), encoding='utf-8')
            names = dict(V_GS='v(G)-v(S)', V_DS_ext='v(D)-v(S)', V_SB_ext='v(S)-v(B)',
                V_int='@m_bias[vgs]', V_DS_int='@m_bias[vds]', V_SB_int='-@m_bias[vbs]',
                I_DS='@m_bias[id]', I_terminal='-i(VDS)', I_source='i(VS)',
                gm='@m_bias[gm]')
            nodeset = getattr(self, '_verification_nodeset', None)
            self._verification_nodeset = None
            try:
                point = self._verification_spice(circuit, 'OP', names, parameters={}).scalars()
            finally:
                self._verification_nodeset = nodeset
            if abs(point['V_DS_ext']-vds) > 1e-3 or abs(point['V_SB_ext']-vsb) > 1e-3:
                raise ValueError('Independent BSIM reference did not preserve external terminal voltages.')
            cache[key] = point
        return cache[key]

    def _accept_bias_reference(self, point, method):
        self._bias_reference = dict(point)
        self.params.update(VGS=point['V_GS'], V_int=point['V_int'], g_m=point['gm'])
        self._bsim_bias_current_residual = abs(point['I_terminal']-self.params['ID'])/abs(self.params['ID'])
        self._bias_solver_method = method
        self._verification_nodeset = None
        return point['V_GS']

    def _find_VGS(self):
        circuit = self.mos_model + self.corner + '_bias'
        path = Path(sl.ini.cir_path) / (circuit + '.cir')
        names = {'V_GS': 'v(G)-v(S)', 'V_DS_ext': 'v(D)-v(S)', 'V_SB_ext': 'v(S)',
                 'V_int': '@m_bias[vgs]',
                 'I_DS': '@m_bias[id]', 'gm': '@m_bias[gm]'}
        self._verification_nodeset = None
        self._bias_solver_method = 'original'
        path.write_text(''.join(self._spice_noisy_nullor_bias_circuit()), encoding='utf-8')
        try:
            out = self._verification_spice(circuit, 'OP', names).scalars()
            if (abs(out['V_DS_ext']-self.params['VDS']) > 1e-3 or
                    abs(out['V_SB_ext']-self.params['VSB']) > 1e-3 or
                    not 0 < abs(out['V_GS']) < 2*abs(self.params['VDS'])):
                raise ValueError('Original BSIM bias has inconsistent external voltages.')
            reference = self._fixed_terminal_point(out['V_GS'], vds=out['V_DS_ext'], vsb=out['V_SB_ext'])
            if (not self._verification_current_close(reference['I_terminal'], self.params['ID']) or
                    not self._verification_current_close(out['I_DS'], reference['I_DS']) or
                    abs(out['V_int']-reference['V_int']) > self.max_bias_error):
                raise ValueError('Original BSIM bias does not reproduce the target drain current.')
            return self._accept_bias_reference(reference, 'original')
        except (NgspiceRunError, ValueError, KeyError) as exc:
            print('Original BSIM bias rejected; trying fixed-terminal Brent: '+str(exc))
        return self._find_fixed_VGS()

    def _find_fixed_VGS(self):
        try:
            target = abs(self.params["ID"])
            if target <= 0:
                raise ValueError("A positive drain-current magnitude is required for bias solving.")
            polarity = -1 if self.channel.upper() == "P" else 1
            def evaluate(magnitude):
                point = self._fixed_terminal_point(polarity*float(magnitude))
                return polarity*point['I_terminal']-target

            lower, upper = 0.0, 2*abs(self.params['VDS'])
            flo, fhi = evaluate(lower), evaluate(upper)
            if not flo <= 0 <= fhi:
                self._bias_failure_kind = 'outside_bias_range'
                raise ValueError('Target current is unavailable within the original gate-voltage range.')
            magnitude = brentq(evaluate, lower, upper, xtol=1e-12, rtol=1e-12)
            point = self._fixed_terminal_point(polarity*magnitude)
            if not self._verification_current_close(point['I_terminal'], self.params['ID']):
                raise ValueError('Independent BSIM root failed the target-current check.')
            return self._accept_bias_reference(point, 'brent')
        except (NgspiceRunError, ValueError, KeyError, TypeError) as exc:
            self._print_error("Error: standalone BSIM bias solve failed. " + str(exc))
            return None
    
    def _create_spice_noisy_nullor_subcircuit(self):
        cir_lines = []
        cir_lines.append(".subckt noisy_nullor outP outN inP inN\n")
        wrap_file_name = sl.ini.user_lib_path + 'Wrappers/' + self.bsim_lib_short + '_wrapper.l'
        if os.path.isfile(wrap_file_name):
            cir_lines.append('.{} "{}" {}\n'.format(self.lib_type, _spice_library_path(wrap_file_name), self.corner))
        else: 
            cir_lines.append('.{} "{}" {}\n'.format(self.lib_type, _spice_library_path(self.bsim_lib), self.corner))
        if self.n_in == 2:
            if self.nullor_gain is not None:
                raise ValueError('Matched-pair verification requires the ideal NoisyNullor configuration.')
            # Bidirectional differential coordinates preserve gate-current noise.
            for i in (1, 2):
                cir_lines.append(f'M{i} d{i} g{i} s b {self.mos_model} '
                                 f'W={self.params["W"]} L={self.params["L"]} M={self.params["M"]}\n')
            cir_lines.extend([
                f'VGC gc 0 DC {self.params["VGS"]}\n',
                'EG1 g1 gc inP inN 0.5\n', 'EG2 g2 gc inP inN -0.5\n',
                'FI1 inP inN EG1 -0.5\n', 'FI2 inP inN EG2 0.5\n',
                f'VD1 d1 0 DC {self.params["VDS"]}\n',
                f'VD2 d2 0 DC {self.params["VDS"]}\n',
                f'VB b 0 DC {-self.params["VSB"]}\n',
                f'IT s 0 DC {self._differential_tail_current}\n',
                # Only the half-difference is compensated; the source remains free.
                'FD11 0 d1 VD1 0.5\n', 'FD12 0 d1 VD2 -0.5\n',
                'FD21 0 d2 VD1 -0.5\n', 'FD22 0 d2 VD2 0.5\n',
                'FQ1 0 q VD1 0.5\n', 'FQ2 0 q VD2 -0.5\n',
                'VQ q 0 DC 0\n', 'H1 outP outN VQ -1\n', '.ends\n'])
            path = Path(sl.ini.cir_path)/(
                f'SPICE_{self.bsim_lib_short}_{self.mos_model}_{self.corner}.lib')
            path.write_text(''.join(cir_lines), encoding='utf-8')
            return
        cir_lines.append("M1 D G inN B {} W={} L={} M={}\n".format(self.mos_model, self.params["W"], self.params["L"], self.params["M"]))
        gate_input = 'inP'
        cir_lines.append("VGS G {} DC {}\n".format(gate_input, self.params["VGS"]))
        cir_lines.append("VDS D inN DC {}\n".format(self.params["VDS"]))
        cir_lines.append("VSB inN B DC {}\n".format(self.params["VSB"]))
        cir_lines.append("ID inN D DC {}\n".format(self.params["ID"]))
        if self.nullor_gain == None:
            cir_lines.append("F1 inN D VDS 1\n")
            cir_lines.append("H1 outP outN VDS {}\n".format(self._nullor_transresistance))
        else:
            # Not implemented in the GUI
            try: 
                gain = float(self.nullor_gain)
            except ValueError:
                print("Error: gain must be a number.")
                gain = 1e9
            cir_lines.append("H1 outP outN VDS {}\n".format(gain))
        cir_lines.append(".ends\n")
        with open(sl.ini.cir_path + "SPICE_" +self.bsim_lib_short + "_" + self.mos_model + "_" + self.corner + ".lib", "w") as f:
            f.writelines(cir_lines)
        return
    
    def _createSPICEnetlist(self):
        netlist = self.cir.title
        for key in self.cir.elements.keys():
            el = self.cir.elements[key]
            netlist_line = "\n" + el.refDes
            for node in el.nodes:
                netlist_line += " " + node
            for ref in el.refs:
                netlist_line += " " + ref
            netlist_line += " " + el.model
            for param in el.params.keys():
                try:
                    value = str(float(el.params[param]))
                except TypeError:
                    value = "{" + str(el.params[param]) + "}"
                netlist_line += " " + param + "=" + value
            netlist += netlist_line
        for key in self.cir.parDefs.keys():
            netlist += "\n.param {} {}".format(key, self.cir.parDefs[key])
        netlist += "\n.end"
        return netlist
    #
    # End functions for noise verification with NGspice
    ######################################################################################

    def plot_verified(self, name, plots, show=False):
        # Plot whenever verification has been attempted (status not None), not
        # only on full success: an SLiCAP-verified design must still be
        # plottable when NGspice verification failed. The trace selection below
        # only adds spectra that are actually available.
        if self.status["verified"] is not None:
            trace_dict={}
            if self.ver_results["NGspice"] != None:
                if "sp_sw" in plots:
                    trace_dict["sp_sw"] = self.ver_results["NGspice"]["s_w"]
                    trace_dict["sp_sw"].label = "Sw_spice, RMS = {:.2e} {}".format(self.ver_results["NGspice"]["rms_w"], self.units)
                if "sp_su" in plots:
                    trace_dict["sp_su"] = self.ver_results["NGspice"]["s_u"]
                    trace_dict["sp_su"].label = "Su_spice, RMS = {:.2e} {}".format(self.ver_results["NGspice"]["rms_u"], self.units)
            if self.ver_results["SLiCAP"] != None:
                if "sl_sw" in plots:
                    trace_dict["sl_sw"] = self.ver_results["SLiCAP"]["s_w"]
                    trace_dict["sl_sw"].label = "Sw_SLiCAP, RMS = {:.2e} {}".format(self.ver_results["SLiCAP"]["rms_w"], self.units)
                if "sl_su" in plots:
                    trace_dict["sl_su"] = self.ver_results["SLiCAP"]["s_u"]
                    trace_dict["sl_su"].label = "Su_SLiCAP, RMS = {:.2e} {}".format(self.ver_results["SLiCAP"]["rms_u"], self.units)
            if trace_dict != {}:
                txt = "\nUnweighted (Su) and weighted (Sw) output noise spectra of:"
                self.fig_spectra = sl.plot(name, "{}\n {} with  {} {} CS input stage: \n$I_{{DS}}$={:.2e}, $W$={:.2e}, $L$={:.2e}".format(txt, self.nn_cir.title,
                                   self.mos_model, self.corner, abs(self.params["ID"]), 
                                   self.params["W"]*self.params["M"], self.params["L"]),                                                                               
                                   "log", trace_dict, xName="Frequency", xUnits="Hz", 
                                   yName="Noise spectral densities", 
                                   yUnits="${}/\\sqrt{{Hz}}$".format(self.units), show=show, save=False)
                

    def lut_defaults(self):
        """Local scan settings; application/process data supply editable defaults."""
        return dict(w_min=self.w_min, w_max=1e-3, l_min=self.l_min, l_max=self.l_max,
                    i_min=self.lut_current_floor(), i_max=self.current_limit_per_device or 1e-3,
                    vgs_min=self.vgs_min, vgs_max=self.vgs_max,
                    points_w=50, points_i=50, points_l=50,
                    use_current_budget=False, use_area_budget=False, use_voltage_bounds=False)

    def prepare_lut_settings(self, settings):
        config = self.lut_defaults()
        unknown = set(settings)-set(config)
        if unknown:
            raise ValueError(f'Unknown LUT settings: {sorted(unknown)}')
        config.update(settings)
        for key in ('use_current_budget', 'use_area_budget', 'use_voltage_bounds'):
            if not isinstance(config[key], bool):
                raise ValueError(f'{key} must be a boolean')
        if config['use_current_budget']:
            if self.i_max is None:
                raise ValueError('No application current budget is available.')
            config['i_max'] = self.current_limit_per_device
        if config['use_area_budget'] and self.a_max is None:
            raise ValueError('No application area budget is available.')
        if config['use_voltage_bounds']:
            if self.vgs_min is None or self.vgs_max is None:
                raise ValueError('No process driving-voltage range is available.')
            config.update(vgs_min=self.vgs_min, vgs_max=self.vgs_max)
        for axis in ('w', 'l', 'i'):
            for end in ('min', 'max'):
                key = f'{axis}_{end}'
                value = config[key]
                if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                    raise ValueError(f'{key} must be finite and positive.')
                config[key] = float(value)
            lower, upper = config[f'{axis}_min'], config[f'{axis}_max']
            if lower > upper or (axis != 'l' and lower == upper):
                relation = 'at or below' if axis == 'l' else 'below'
                raise ValueError(f'{axis.upper()} minimum must be {relation} its maximum.')
            points = config[f'points_{axis}']
            if not isinstance(points, (int, float)) or not math.isfinite(points) or points < 1:
                raise ValueError(f'{axis.upper()} points/decade must be at least 1.')
            config[f'points_{axis}'] = float(points)
        if config['w_min'] < self.w_min:
            raise ValueError('Total scan width cannot be below the minimum finger width.')
        if config['l_min'] < self.l_min or config['l_max'] > self.l_max:
            raise ValueError('LUT lengths must remain inside the process bounds.')
        vlo, vhi = config['vgs_min'], config['vgs_max']
        if (vlo is None) != (vhi is None):
            raise ValueError('Provide both driving-voltage endpoints, or leave both empty.')
        if vlo is not None:
            if not all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in (vlo, vhi)) or vlo >= vhi:
                raise ValueError('Driving-voltage magnitudes must satisfy 0 <= min < max.')
        return config

    @staticmethod
    def lut_grid_shape(config):
        return tuple(int(np.ceil(np.log10(config[f'{axis}_max']/config[f'{axis}_min'])
                                 * config[f'points_{axis}']))+1 for axis in ('i', 'w', 'l'))

    def create_lut_niwl(self, **settings):
        """Sample I,W,L using local settings without changing application state."""
        # Public settings use the same lower-case keys as the GUI/INI.
        config = self.prepare_lut_settings(settings)
        nI, nW, nL = self.lut_grid_shape(config)
        Is, Ws, Ls = (np.geomspace(config[f'{axis}_min'], config[f'{axis}_max'], count)
                      for axis, count in zip(('i', 'w', 'l'), (nI, nW, nL)))
        _, i0 = self._search_parameters()
        vlo, vhi = config['vgs_min'], config['vgs_max']
        amax = self.area_limit_per_device if config['use_area_budget'] else None
        print(f'\nCreating a max. {nI*nW*nL}-rows EKV look-up table.')
        started = time()
        rows = []
        I_g, W_g = np.meshgrid(Is, Ws, indexing='ij')
        # Process one length at a time, avoiding three full 3-D mesh arrays.
        for length in Ls:
            bounds = (self._inversion_bounds(length, reference=True) if vlo is None else
                      tuple(ekv_inversion_from_voltage(v, *self._bias_args(length)) for v in (vlo, vhi)))
            ic = I_g*length/(i0*W_g)
            valid = (ic >= bounds[0]) & (ic <= bounds[1])
            if amax is not None:
                valid &= W_g*length <= amax
            currents, widths = I_g[valid], W_g[valid]
            rms = np.real(self.rms_f_ID_W_L(currents, widths, length))
            keep = np.isfinite(rms) & (rms <= math.sqrt(self.noise_ceiling_squared)*(1+1e-12))
            currents, widths = currents[keep], widths[keep]
            if not len(currents):
                continue
            lengths = np.full_like(currents, length)
            columns = [rms[keep], currents, widths, lengths]
            for fun in (self.gm_ID_W_L, self.ciss_ID_W_L, self.fT_ID_W_L, self.gmID_ID_W_L):
                columns.append(np.broadcast_to(np.real(fun(currents, widths, lengths)), currents.shape))
            rows.append(np.column_stack(columns))
        lut = np.vstack(rows) if rows else np.empty((0, 8))
        if len(lut):
            lut = lut[np.lexsort((lut[:, 3], lut[:, 2], lut[:, 1]))]
        self.lut_search_context = dict(
            noise_model='EKV_CGBO_zero', sampled_rows=len(lut), grid_shape=[nI, nW, nL],
            i_range=[config['i_min'], config['i_max']], w_range=[config['w_min'], config['w_max']],
            l_range=[config['l_min'], config['l_max']], settings=config,
            constraint_context=dict(i_max=config['i_max'], a_max=amax,
                                    vgs_min=vlo, vgs_max=vhi, noise_budget_applied=True,
                                    source='lut',
                                    current_limit_source='application' if config['use_current_budget'] else 'simulation_range',
                                    scan_i_min=config['i_min'], scan_i_max=config['i_max']))
        print(f'Created a {len(lut)}-rows noise LUT in {time()-started:.2f} s.')
        return lut

    def lut_extremes(self, lut):
        """Find extreme designs in the look-up table by exhaustive search.

        Uses the same five objectives, result keys and tie preferences as
        the fixed-L strategies. Only sampled rows are compared; L may vary
        and the same CGBO=0 EKV model is used as in analytical sizing.

        :param lut: numpy array with shape (N, 8) from create_lut_niwl.

        :return: dict {label: result dict as in the design strategies},
                 also stored as self.lut_results.
        """
        self.lut_results = {key: None for _, key in DESIGN_STRATEGIES}
        self.lut_strategy_status = {
            key: dict(status="no_candidate", reason="No feasible sampled LUT point.")
            for _, key in DESIGN_STRATEGIES}
        if lut is None or len(lut) == 0:
            return self.lut_results
        rms, I, W, L = lut[:, 0], lut[:, 1], lut[:, 2], lut[:, 3]
        area = W * L
        objectives = (
            ("rms_min_budget_L", rms*rms, False, None),
            ("ids_min_L", I, False, area),
            ("area_min_L", area, False, I),
            ("area_max_L", area, True, I),
            ("iap_min_L", self.n_in**2*I*area, False, None),
        )
        for key, values, maximum, secondary in objectives:
            valid = np.isfinite(values)
            if not valid.any():
                continue
            best = float((np.max if maximum else np.min)(values[valid]))
            tolerance = OBJECTIVE_TIE_ATOL + OBJECTIVE_TIE_RTOL*abs(best)
            candidates = np.flatnonzero(valid & (np.abs(values-best) <= tolerance))
            if secondary is None:
                i = int(candidates[np.argmax(values[candidates]) if maximum
                                   else np.argmin(values[candidates])])
            else:
                i = int(min(candidates, key=lambda j: (
                    float(secondary[j]), -float(values[j]) if maximum else float(values[j]), int(j))))
            # A previous BSIM/row failure must not suppress this independent EKV trial.
            self.errors, self.error_message = 0, ""
            result = self._verify_slicap(float(I[i]), float(W[i]), float(L[i]))
            if result is None:
                self.lut_strategy_status[key] = dict(
                    status="verification_error",
                    reason=self.error_message or "SLiCAP EKV row evaluation failed.")
                continue
            # Integrity check: the LUT cell and _verify_slicap evaluate the
            # same EKV noise model along different code paths.
            if abs(result["rms_w"] - rms[i]) > 5e-3 * rms[i]:
                print("Warning: look-up table RMS {:.3e} deviates from the "
                      "recomputed RMS {:.3e} at the '{}' point.".format(
                      rms[i], result["rms_w"], key))
            context = deepcopy(self.lut_search_context['constraint_context'])
            vlo, vhi = context['vgs_min'], context['vgs_max']
            result.update(
                area=float(area[i]), wli=float(self.n_in**2*I[i]*area[i]), n_in=self.n_in, r=self.r,
                search_objective=float(values[i]), noise_model="EKV_CGBO_zero",
                resource_constraints_applied=True,
                constraint_context=context,
                vgs_pass=None if vlo is None else vlo-1e-9 <= abs(result['vgs']) <= vhi+1e-9,
                current_budget_pass=float(I[i]) <= context['i_max']*(1+1e-12),
                area_budget_pass=None if context['a_max'] is None else float(area[i]) <= context['a_max']*(1+1e-12),
                selection=dict(method="sampled_LUT", primary_best=best,
                               primary_tolerance=tolerance, selected_primary=float(values[i]),
                               tie_rtol=OBJECTIVE_TIE_RTOL, tie_atol=OBJECTIVE_TIE_ATOL),
                search_context=deepcopy(getattr(self, "lut_search_context", {})))
            self.lut_results[key] = result
            self.lut_strategy_status[key] = dict(
                status="candidate", reason="Sampled EKV point; verify BSIM.")
        return self.lut_results

    def w2wfm(self, W):
        """Decompose total width W into finger width and number of fingers M.

        :param W: total channel width [m]
        :returns: tuple (w_finger, M) where w_finger * M == W
        """
        M = int(np.ceil(W / self.wf_max))
        return W / M, M

class WeightingFilter():
    def __init__(self, f_type, char=None, f_c=None, B=None, 
                 order=None, ripple=None, expr=None):
        self.f_type  = f_type
        self.char    = char
        self.f_c     = f_c
        self.B       = B
        self.order   = order
        self.ripple  = ripple
        self.expr    = expr
        self.circuit = None
        self.errors  = False
        
    def create_expr(self):
        f = sp.Symbol("f", positive=True)
        CHARS = ["butterworth", "bessel", "chebyshev1"]
        TYPES = ["lp", "hp", "ap", "bp", "bs", "custom"]
        self.errors = False
        try:
            self.f_type = self.f_type.lower()
        except:
            print("Error: unknown filter type.")
            self.errors = True
        if self.f_type not in TYPES:
            print("Error: unknown filter type.")
            self.errors = True
        elif self.f_type == "custom":
            try:
                self.expr = sp.sympify(self.expr)
            except sp.SympifyError:
                print("Error in expression")
                self.errors = True
        else:
            try:
                self.char = self.char.lower()
                if self.char not in CHARS:
                    print("Error: unknown filter characteristic")
                    self.errors = True
            except:
                print("Error: unknown filter characteristic")
                self.errors = True  
            try:
                self.f_c = float(self.f_c)
                if self.f_c <= 0:
                    print("Error: f_c must be > 0.")
                    self.errors = True
                if self.f_type == "lp" or self.f_type == "ap":
                    f_h = self.f_c
                    f_l = None
                elif self.f_type == "hp" :
                    f_l = self.f_c
                    f_h = None
            except SyntaxError:
                print("Error or missing 'f_c'.")
                self.errors = True
            try:
                self.order = int(self.order)
                if self.order <= 0:
                    print("Error: order must be > 0.")
                    self.errors = True
            except SyntaxError:
                print("Error or missing weighting filter order.")
                self.errors = True
            if self.f_type == "bp" or self.f_type == "bs":
                try:
                    self.B = float(self.B)
                    if self.B <= 0:
                        print("Error: bandwidth must be > 0.")
                        self.errors = True
                    elif self.B > self.f_c:
                        print("Error: bandwidth must be smaller than center frequency.\n" +
                              "Use cascaded low-pass - high-pass filters.")
                        self.errors = True
                    else:
                        f_low  = sp.Symbol("f_low", positive=True)
                        f_l    = sp.solve(f_low * self.B + f_low**2 - self.f_c**2, f_low)[0]
                        f_h    = f_l + self.B
                except SyntaxError:
                    print("Error or missing filter bandwidth.")
                    self.errors = True
            if self.char == "chebyshev1":
                try:
                    self.ripple = float(self.ripple)
                    if self.ripple <= 0:
                        print("Error: passband ripple must be positive.")
                        self.errors = True
                except SyntaxError:
                    print("Error or missing passband ripple.")
                    self.errors = True              
            if self.errors == False:
                num, den = sl.filterFunc(self.char, self.f_type, self.order, f_high=f_h, f_low=f_l, ripple=self.ripple).as_numer_denom()
                self.expr = sp.expand(num)/sp.expand(den)
        return not self.errors


def save_ini(filename, app_params, filters, cmos_params=None,
             design_params=None, verify_params=None, lut_params=None):
    """
    Save GUI input data to an INI file.

    :param filename:      Path to the INI file to write.
    :param app_params:    Dict with application parameters (keys: slicap_sch,
                          f_min, f_max, points, rms_noise, nullor).
    :param filters:       Dict mapping filter-type keys to parameter dicts.
    :param cmos_params:   Dict with CMOS process parameters (optional).
    :param design_params: Dict with CS design parameters (optional).
    :param verify_params: Dict with verification parameters (optional).
    :param lut_params:    Dict with design-space LUT parameters (optional).
    """
    cfg = configparser.ConfigParser()

    if design_params and 'i_spec' in design_params:
        raise ValueError('Fixed i_spec is unsupported. Explicitly migrate it to application.i_max.')
    cfg["application"] = {k: str(v) for k, v in app_params.items() if v is not None}

    cfg["filters"] = {k: json.dumps(v) for k, v in filters.items()}

    if cmos_params:
        cfg["process"] = {k: str(v) for k, v in cmos_params.items()}

    if design_params:
        cfg["design"] = {k: str(v) for k, v in design_params.items()}

    if verify_params:
        cfg["verify"] = {k: str(v) for k, v in verify_params.items()}

    if lut_params:
        cfg["lut"] = {k: '' if v is None else str(v) for k, v in lut_params.items()}

    with open(filename, "w") as fh:
        cfg.write(fh)


def _read_ini_data(filename):
    """
    Load GUI input data from an sl.ini.project_path + INI file written by :func:`save_ini`.

    :param filename: Path to the INI file to read.
    :return: Dict with keys 'application', 'filters', 'process', 'design',
             'verify'.  Each value is itself a dict; absent sections are
             returned as empty dicts.
    :rtype: dict
    """
    cfg = configparser.ConfigParser()
    cfg.read(filename)

    def _section(name):
        return dict(cfg[name]) if name in cfg else {}

    app_raw = _section("application")
    app = {}
    for k, v in app_raw.items():
        try:
            app[k] = str2number(v)
        except ValueError:
            app[k] = v

    flt_raw = _section("filters")
    filters = {k: json.loads(v) for k, v in flt_raw.items()}

    def _numeric_section(name):
        raw = _section(name)
        result = {}
        for k, v in raw.items():
            if name == 'lut' and k in ('vgs_min', 'vgs_max') and not v.strip():
                result[k] = None
                continue
            if (name == 'lut' and k.startswith('use_')) or (name == 'verify' and k == 'allow_repartition'):
                result[k] = cfg.getboolean(name, k)
                continue
            try:
                result[k] = str2number(v)
            except ValueError:
                result[k] = v
        return result

    return dict(
        application=app,
        filters=filters,
        process=_numeric_section("process"),
        design=_numeric_section("design"),
        verify=_numeric_section("verify"),
        lut=_numeric_section("lut"),
    )


class LegacyCurrentConfigError(ValueError):
    """A fixed-current configuration needs an explicit change of semantics."""


def load_ini(filename):
    data = _read_ini_data(filename)
    if 'i_spec' in data['design']:
        raise LegacyCurrentConfigError('This file uses fixed design.i_spec. Explicitly '
            'convert it to application.i_max to use the resource-budget strategies.')
    return data


def convert_fixed_current_ini(filename):
    """Explicit one-time migration; never alter the user's source INI file."""
    data = _read_ini_data(filename)
    if 'i_spec' not in data['design']:
        raise ValueError('No fixed i_spec exists to convert.')
    if data['application'].get('i_max') is not None:
        raise ValueError('Both fixed i_spec and i_max are present; resolve the ambiguity.')
    data['application']['i_max'] = data['design'].pop('i_spec')
    return data


# ── LUT utilities ─────────────────────────────────────────────────────────────

_E24 = [1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
        3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1]


def lut_bins(lut):
    """Split LUT rows into E24-series noise bins.

    Returns a list of (rms_lo, rms_hi, sub_array) for non-empty bins only.
    Each bin spans one E24 step (~1/24 decade): [e_k, e_{k+1}) x 10^n.

    :param lut: numpy array with shape (N, 8); column 0 is RMS noise.
    :return:    list of (rms_lo, rms_hi, sub_array) tuples.
    """
    if lut is None or lut.size == 0:
        return []
    rms = lut[:, 0]
    rms_lo, rms_hi = rms.min(), rms.max()
    decade = 10.0 ** np.floor(np.log10(rms_lo))
    edges = []
    while not edges or edges[-1] <= rms_hi:
        for e in _E24:
            edges.append(e * decade)
        decade *= 10
    edges.append(_E24[0] * decade)
    bins = []
    for i in range(len(edges) - 1):
        lo, hi = edges[i], edges[i + 1]
        mask = (rms >= lo) & (rms < hi)
        if mask.any():
            bins.append((lo, hi, lut[mask]))
    return bins

def save_lut_csv(lut, filename):
    """Save the design-space LUT to a CSV file.

    :param lut:      numpy array with shape (N, 8); columns are
                     rms_noise, I_ds, W, L, gm, ciss, fT, gmID.
    :param filename: path to the output CSV file.
    """
    header = "rms_noise,I_ds,W,L,gm,ciss,fT,gmID"
    np.savetxt(filename, lut, delimiter=",", header=header, comments="")

# Result-table columns: key -> (header, unit text, siunitx unit).
# The "rms_w" unit depends on the detector quantity and is passed separately.
TABLE_COLUMNS = {
    "rms_w": ("RMS",   None,    None),
    "id":    ("Ids",   "A",     r"\ampere"),
    "w":     ("W",     "m",     r"\metre"),
    "l":     ("L",     "m",     r"\metre"),
    "area":  ("Area",  "m^2",   r"\square\metre"),
    "vgs":   ("Vgs",   "V",     r"\volt"),
    "g_m":   ("gm",    "S",     r"\siemens"),
    "c_iss": ("ciss",  "F",     r"\farad"),
    "ic":    ("IC",    "",      ""),
    "gm_id": ("gm/Id", "1/V",   r"\per\volt"),
    "f_t":   ("fT",    "Hz",    r"\hertz"),
    "wli":   ("IAP",   "Am^2",  r"\ampere\square\metre"),
}

# Default column set and order of the paper's example tables. L is included
# because strategies 5a/5b scale W and L at constant ratio: their L differs
# from L_spec when clipped to the technology limits. IC documents the
# operating point and IAP the current-area product of each design.
PAPER_TABLE_COLUMNS = ["id", "w", "l", "ic", "g_m", "c_iss", "f_t", "rms_w", "wli"]

_SI_UNIT_NAMES = {"V": r"\volt", "A": r"\ampere"}

# Engineering-prefix letters as plain text (the paper table header carries
# the unit letter); \textmu needs the textcomp package.
_SI_PREFIXES = {-24: "y", -21: "z", -18: "a", -15: "f", -12: "p", -9: "n",
                -6: r"\textmu{}", -3: "m", 0: "", 3: "k", 6: "M", 9: "G",
                12: "T", 15: "P", 18: "E", 21: "Z", 24: "Y"}

def _si_cell(value, si_unit):
    if value is None:
        return "---"
    v = float(value)
    if v == 0:
        mant, exp = 0.0, 0
    else:
        exp = int(np.floor(np.log10(abs(v)) / 3.0)) * 3
        exp = min(24, max(-24, exp))
        mant = v / 10.0**exp
    # Three significant digits with trailing zeros kept ("2.00", "30.0"),
    # so all cells carry an equal number of digits.
    mant_str = ("%#.3g" % mant).rstrip(".")
    if si_unit:
        # Prefix-only cell ("500 n"); the unit letter lives in the paper's
        # table header ("[m]"), keeping the columns narrow.
        prefix = _SI_PREFIXES[exp]
        if prefix:
            return r"%s\,%s" % (mant_str, prefix)
        return mant_str
    if exp == 0:
        return mant_str
    if -6 < exp < 6:
        # Dimensionless quantity of moderate size (e.g. the inversion
        # coefficient): plain three-significant-digit number.
        return ("%#.3g" % v).rstrip(".")
    return r"\num{%se%d}" % (mant_str, exp)

def save_results_table(data_rows, filename, columns=None, units=""):
    """Export design or verification result rows to a CSV or LaTeX file.

    The format follows from the filename extension. ".csv" writes a header
    line and one row per design with raw values in scientific notation.
    ".tex" writes booktabs-style table rows (no tabular environment) with
    each cell as a number followed by its engineering prefix only (e.g.
    "500\\,\\si{\\nano}"); the unit letters belong in the paper table's
    header row. Ready to be pasted or \\input into a paper table.

    :param data_rows: list of (label, dict) tuples; the dicts hold the
                      result values keyed as in TABLE_COLUMNS.
    :param filename:  path to the output file (.csv or .tex).
    :param columns:   list of TABLE_COLUMNS keys selecting the columns and
                      their order. Defaults to all columns for CSV and to
                      PAPER_TABLE_COLUMNS for LaTeX.
    :param units:     detector units of the "rms_w" column ("V" or "A").
    """
    ext = os.path.splitext(filename)[1].lower()
    if columns is None:
        columns = PAPER_TABLE_COLUMNS if ext == ".tex" else list(TABLE_COLUMNS)
    if ext == ".tex":
        rms_si = _SI_UNIT_NAMES.get(units, "")
        lines = ["% columns: label & " +
                 " & ".join(TABLE_COLUMNS[k][0] for k in columns) + r" \\"]
        for label, row in data_rows:
            cells = []
            for k in columns:
                si_unit = rms_si if k in ("rms_w", "design_rms_w") else TABLE_COLUMNS[k][2]
                cells.append(_si_cell(row.get(k), si_unit))
            lines.append(str(label) + " & " + " & ".join(cells) + r" \\")
    else:
        heads = []
        for k in columns:
            unit = units if k in ("rms_w", "design_rms_w") else TABLE_COLUMNS[k][1]
            heads.append(TABLE_COLUMNS[k][0] + (" [{}]".format(unit) if unit else ""))
        lines = ["label," + ",".join(heads)]
        for label, row in data_rows:
            cells = ["{:.4e}".format(float(row[k])) if row.get(k) is not None
                     else "" for k in columns]
            lines.append(str(label) + "," + ",".join(cells))
    with open(filename, "w") as f:
        f.write("\n".join(lines) + "\n")

# Colour sequence shared by the GUI design-space window and the publication
# figure renderer (low -> high drain current).
DESIGN_SPACE_COLORS = [
    "#006400", "#00CC00", "#FFFF00", "#DAA520", "#FF8C00",
    "#FF4500", "#FF0000", "#8B0000", "#9400D3", "#4B0082",
]

def plot_design_space_figure(lut, filename, title=None, vmin=None, vmax=None,
                             wlim=None, llim=None):
    """Save a publication-quality design-space figure to `filename`.

    Renders a log-log W-L map colored with the lowest drain current per
    (W, L) cell among the given LUT rows, using the same colour sequence
    and logarithmic colour mapping as the GUI design-space window. The
    file format follows the extension (.pdf or .svg).

    :param lut:      numpy array with shape (N, 8); columns are
                     rms_noise, I_ds, W, L, gm, ciss, fT, gmID.
    :param filename: path of the output figure.
    :param title:    optional figure title.
    :param vmin:     lower colour-scale current [A] (default: data minimum).
    :param vmax:     upper colour-scale current [A] (default: data maximum).
    :param wlim:     (min, max) axis limits for W [m] (default: data range);
                     pass the full design-space range to keep the axes fixed
                     across RMS bins, so that the feasible region is seen to
                     grow with the noise budget.
    :param llim:     (min, max) axis limits for L [m] (default: data range).
    """
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.colors import LogNorm, LinearSegmentedColormap
    from matplotlib.ticker import EngFormatter, NullFormatter, LogLocator

    I, W, L = lut[:, 1], lut[:, 2], lut[:, 3]
    Ws, Ls  = np.unique(W), np.unique(L)
    grid    = np.full((Ls.size, Ws.size), np.nan)
    iw      = np.searchsorted(Ws, W)
    il      = np.searchsorted(Ls, L)
    for k in range(W.size):
        v = grid[il[k], iw[k]]
        grid[il[k], iw[k]] = I[k] if np.isnan(v) else min(v, I[k])

    def edges(x):
        if x.size == 1:
            return np.array([x[0]*0.9, x[0]*1.1])
        mid = np.sqrt(x[:-1]*x[1:])
        return np.concatenate(([x[0]**2/mid[0]], mid, [x[-1]**2/mid[-1]]))

    cmap = LinearSegmentedColormap.from_list("slicap_design_space",
                                             DESIGN_SPACE_COLORS)
    fig = Figure(figsize=(3.5, 2.6), dpi=300)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    pm = ax.pcolormesh(edges(Ws), edges(Ls), grid,
                       norm=LogNorm(vmin=vmin, vmax=vmax), cmap=cmap)
    ax.set_xscale("log")
    ax.set_yscale("log")
    if wlim is not None:
        ax.set_xlim(*wlim)
    if llim is not None:
        ax.set_ylim(*llim)
    # Engineering prefixes (n, u, m) on all scales
    ax.xaxis.set_major_formatter(EngFormatter(unit="m", sep=""))
    ax.yaxis.set_major_formatter(EngFormatter(unit="m", sep=""))
    ax.xaxis.set_minor_formatter(NullFormatter())
    ax.yaxis.set_minor_formatter(NullFormatter())
    ax.tick_params(labelsize=11)
    ax.set_xlabel(r"Channel width $W$", fontsize=12)
    ax.set_ylabel(r"Channel length $L$", fontsize=12)
    if title:
        ax.set_title(title, fontsize=11, pad=12)
    cb = fig.colorbar(pm, ax=ax)
    cb.set_label(r"$I_\mathrm{DS}$", fontsize=12)
    cb.ax.tick_params(labelsize=11)
    # Denser tick set only when the colour range is narrower than one decade
    if pm.norm.vmax / pm.norm.vmin < 10:
        cb.ax.yaxis.set_major_locator(LogLocator(subs=(1.0, 2.0, 3.0, 5.0)))
    cb.ax.yaxis.set_major_formatter(EngFormatter(unit="A", sep=""))
    cb.ax.yaxis.set_minor_formatter(NullFormatter())
    fig.tight_layout()
    fig.savefig(filename)

########## EXTRA #############################################################################

def plot_gm_ciss_IC(x_vals, y_vals):
    coeffs = deepcopy(prj.coeffs)
    x, IC = sp.symbols("x, IC")
    for coeff in coeffs.keys():
        if coeff != "delta":
            coeffs[coeff] = sp.N(coeffs[coeff])
    gm_expr = sp.N(x * (coeffs["beta1"] + coeffs["beta2"]*x + coeffs["beta3"]*x**2) / \
                    (x*(prj.input_noise_budget_squared - coeffs["alpha2"]) - coeffs["alpha1"] - coeffs["alpha3"]*x**2))
        
    fun_x_y = sp.lambdify((x, IC), gm_expr)
    
    # create traces
    trace_dict = {}
    for yval in y_vals:
        trace_dict[yval] = sl.trace((x_vals, fun_x_y(x_vals, yval)))
        trace_dict[yval].label = "IC={:.2f}".format(yval)
        num, den = sl.normalizeRational(gm_expr.subs(IC, yval), x).as_numer_denom()
        gm_ciss = -1*num/(-1*den)
        sp.pprint(sp.N(gm_ciss, 3))
    sl.plot("gm_Ciss_IC", "{}: $g_m(c_{{iss}})$ to meet noise requirement, for different values of IC".format(prj.nn_cir.title), 
            "log", trace_dict, xName="$c_{iss}$", xUnits="F", xScale="p",
            yName="$g_m$", yLim=[1e-2, 1], yUnits= "S", yScale="m", show=True)

def plot_ids_ciss_IC(x_vals, y_vals):
    coeffs = deepcopy(prj.coeffs)
    x, IC, ID  = sp.symbols("x, IC, ID")
    cir = deepcopy(prj.nn_cir)
    cir.defPar("IC_X_{}".format(prj.nullor), IC)
    cir.defPar("L", prj.l_spec)
    gm_ID = cir.getParValue("g_m_X_{}".format(prj.nullor))/ID
    for coeff in coeffs.keys():
        if coeff != "delta":
            coeffs[coeff] = sp.N(coeffs[coeff])
    gm_expr = x * (coeffs["beta1"] + coeffs["beta2"]*x + coeffs["beta3"]*x**2) / \
                (x*(prj.input_noise_budget_squared - coeffs["alpha2"]) - coeffs["alpha1"] - coeffs["alpha3"]*x**2)
    
    ID_expr = gm_expr/gm_ID
    
    fun_x_y = sp.lambdify((x, IC), sp.N(ID_expr))
    
    # create traces
    trace_dict = {}
    
    for yval in y_vals:
        trace_dict[yval] = sl.trace((x_vals, fun_x_y(x_vals, yval)))
        trace_dict[yval].label = "IC={:.2f}".format(yval)

    sl.plot("ids_Ciss_IC", "{}: $I_{{ds}}(c_{{iss}})$ to meet noise requirement, for different values of IC".format(prj.nn_cir.title), 
            "semilogx", trace_dict, xName="$c_{iss}$", xUnits="F", xScale="p",
            yName="$I_{ds}$", yLim=[0,1], yUnits= "A", yScale="m", show=True)

if __name__ == "__main__":
    os.chdir(ROOT)

    # Initialize a SLiCAP project #############################################
    sl.initProject("Noise", report_dirs=False)
    
    # Set the variables for the project initialization ########################
    cir_name    = "HearingLoop"
    sch_file    = "Input_Data/sch/{}.slicap_sch".format(cir_name)
    cir_file    = "{}.cir".format(cir_name)

    filters     = {"din_a": {},                                                            # DIN A filter
                   #"cds"  : {"tau": 0.2e-6},                                                 # Correlated Double Sampling filter
                   #"lp"   : {"char": "Chebyshev1", "f_c": 1e6, "ripple": 0.1, "order": 3},  # Low-pass filter, 3-rd order, Chebyshev1, 0.1dB ripple, f_c=500kHz
                   #"hp"   : {"char": "Chebyshev1", "f_c": 1e3, "ripple": 0.1, "order": 2},   # High-pass filter, 3-rd order, Chebyshev1, 0.1dB ripple, f_c=10Hz
                   #"bp"   : {"char": "Bessel", "f_c": 100e3 , "B": 20e3, "order": 2}   # High-pass filter, 3-rd order, Chebyshev1, 0.1dB ripple, f_c=10Hz
                  }
    f_min       = 20
    f_max       = 20e3
    points      = 50
    nullor      = "N1"
    rms_noise   = 5.1e-6
    
    # Initialize the project ##################################################
    prj = MOSdesignProject(slicap_sch=sch_file, filters=filters, 
                           f_min=f_min, f_max=f_max, points=points, 
                           nullor=nullor, rms_noise=rms_noise, i_max=1e-3)
    
    # Define the process parameters ###########################################
        
    #bsim_lib     = "lib/BSIM/log018.l"
    bsim_lib     = sl.ini.project_path + "lib/BSIM/cr018gpii_v1d0.l"
    corner       = "TT"
    mos_model    = "nch"
    channel      = mos_model[0].upper()
    w_min        = 220e-9
    wf_max       = 50e-6
    l_min        = 0.18e-6
    l_max        = 21e-6
    
    # Check the process data and find noise design limits
    prj.select_mos_process(bsim_lib=bsim_lib, corner=corner, mos_model=mos_model, 
                           channel=channel, w_min=w_min, wf_max=wf_max, 
                           l_min=l_min, l_max=l_max)
    
    
    # Execute the design for specified current budget, channel length, and optional inversion level.
    prj.MOS_design(l_spec=0.18e-6)

    prj.nullor_gain = None
    # Verify design for selected W, L, and IDS with SLiCAP and NGspice
    prj.verify_design(w=48.6e-6, l=0.18e-6, m=1, id=210e-6, vds=0.9, vsb=0)

    prj.plot_verified('Noise_verification', ['sp_sw', 'sp_su', 'sl_sw', 'sl_su'], show=False)

    #prj.fig_spectra.show=True
    #prj.fig_spectra.plot()
       
    ciss = np.geomspace(9e-14, 40e-9, 5000)
    IC = np.geomspace(0.01, 31.62, 9)    
    plot_gm_ciss_IC(ciss, IC)
    plot_ids_ciss_IC(ciss, IC)
    
 
    lut = prj.create_lut_niwl(i_max=2e-3, w_max=2e-3)
    save_lut_csv(lut, sl.ini.csv_path + "lut.csv")

