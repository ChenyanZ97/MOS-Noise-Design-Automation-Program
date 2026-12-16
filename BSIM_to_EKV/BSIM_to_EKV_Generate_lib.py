#!/usr/bin/env python3
"""
BSIM -> EKV multi-device, multi-corner fitting driver.

Parser documentation
====================

Positional arguments
--------------------
None.

Optional arguments
------------------
--devices <device_csv> <corner_csv>:
    Fit only selected combinations.
    - device_csv: comma-separated model names, e.g. nch,pch,nch_rf
    - corner_csv: comma-separated corners, e.g. TT,FF,SS
    Execution flow:
      1) Auto-run BSIM discovery display (same as --bsimreading)
      2) Build device x corner Cartesian product
      3) Keep only valid combinations existing in BSIM
      4) Show selected combination table (with polarity)
      5) Ask confirm [Y/N]
      6) Auto BSIM parser preflight (always after confirm):
         - Auto locate/create wrapper params file for current BSIM lib
         - Probe all selected combos, loop-fix Undefined parameters
         - If new params were added this run: print summary and exit
         - If no new params and no failures: continue fitting with wrapper lib
      7) If entering fitting, clean SLiCAP\\fitting\\Log workspace (keep Template/** + .gitkeep), then run fitting

--bsimreading [input_lib]:
    Print BSIM version/metadata + selectable MOS table.
    If omitted, uses current default BSIM input setting.
    Discovery scope is always all recognized model sources.

--fittinglog:
    Show all fitting log files under SLiCAP\\fitting\\Results and ask whether to clear all.
    If user confirms Y/YES, first-layer cleanup clears:
    - fitting logs
    - SLiCAP\\fitting\\Log workspace (keep root .gitkeep)
    - files under SLiCAP/csv/ and SLiCAP/txt/ (keep .gitkeep)
    - `.npz` cache files
    - Plan3 history files
    Then optionally clear BSIM wrapper params files.

--bsimlib_parser [input_lib]:
    Run auto BSIM parser preflight only (no fitting).
    - Auto locate/create wrapper params file
    - Probe all selectable combos and loop-fix Undefined parameters
    - Print summary and exit

--bsimlib [input_lib]:
    Persist default BSIM input library path to EKV_BSIM.ini [paths].
    If called without value, print current default BSIM input setting.

--info:
    Print resolved current BSIM input file and runtime baseline.

Fit-all mode
------------
python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib
    - Auto-discovers all valid combinations (including RF)
    - Shows full selectable table
    - Asks confirm [Y/N]
    - Auto BSIM parser preflight (same as --devices)
    - If entering fitting, cleans SLiCAP\\fitting\\Log workspace (keep .gitkeep)
    - Fits all selected combinations
    - Writes one EKV_<bsim>_<device>_<corner>.lib per successful combination

Examples
--------
python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib --bsimreading lib/BSIM/CMOS18TT.lib
python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib --bsimlib_parser lib/BSIM/CMOS18TT.lib
python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib --fittinglog
python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib --bsimlib lib/BSIM/CMOS18TT.lib --devices nch TT
python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib
"""

import argparse
from GUI.runtime.paths import ROOT, RUNTIME, bootstrap
bootstrap()
import configparser
import contextlib
import json
import os
import re
import shutil
import shlex
import sys
from datetime import datetime
from pathlib import Path

from BSIM_to_EKV.BSIM_to_EKV_BSIM_reading import (
    auto_solve_undefined_parameters_for_combos,
    can_skip_wrapper_parse_probe,
    extract_cdbpw_for_combo,
    extract_model_bounds_for_combo,
    extract_tox_for_combo,
    get_solution_wrapper_lib_path,
    get_available_mos_entries,
    hash_solution_param_file,
    prepare_bsim_parser_input,
    append_signature_mismatch as sig_mismatch_append,
    print_bsim_mos_info,
    read_solution_param_map,
    signature_mismatch_file as sig_mismatch_file,
)
from BSIM_to_EKV.BSIM_to_EKV_Fitting import (
    gmfitting,
    noisefitting,
    load_ekv_parameters,
    load_noise_parameters,
    _resolve_fitting_geometry_range,
)
from BSIM_to_EKV.BSIM_to_EKV_Configuration import (
    SCRIPT_DIR,
    ROOT_LIB_DIR,
    BSIM_LIB_DIR,
    EKV_LIB_DIR,
    SPICE_LIB_DIR,
    WRAPPER_LIB_DIR,
    bsim_library_stem,
    ekv_package_ini_path_for_bsim,
    ekv_lib_path_for_combo,
    spice_lib_path_for_combo,
    FITTING_WORK_DIR,
    FITTING_LOG_DIR,
    DEFAULT_TEMPLATE_EKV_LIB,
    FITTING_CONTROLS,
    FITTING_CFG,
    OPTIMIZER_CFG,
    CORNER_PRIORITY,
    PHYSICAL_CONSTANTS,
    POLARITY_DEFAULTS,
    NOISE_EXTRACTION_CFG,
    NGSPICE_OP_CFG,
    _combo_log_dir,
    _ekv_param_file as ekv_param_file,
    _noise_param_file as noise_param_file,
    read_template_ekv_lib_text,
    template_ekv_lib_signature_id,
    resolve_bsim_input_path,
    build_stage_signature,
    read_signature_from_txt,
    read_stage_signatures_from_txt,
    compare_signature_meta,
    load_cli_defaults,
    save_cli_defaults,
    build_runtime_baseline,
    normalize_bsim_input_spec_for_persistence,
)


STAGE1_N_GEN = FITTING_CONTROLS["stage1_n_gen"]
STAGE2_N_GEN = FITTING_CONTROLS["stage2_n_gen"]
NOISE_N_GEN = FITTING_CONTROLS["noise_n_gen"]
GRID_NUM = FITTING_CONTROLS["grid_num"]
EPSILON_0 = PHYSICAL_CONSTANTS["epsilon_0"]
EPSILON_SIO2 = PHYSICAL_CONSTANTS["epsilon_sio2"]
FITTING_PROGRESS_STEPS = [
    ("gm_vgs", "Fitting gm/VGS"),
    ("ciss", "Fitting ciss"),
    ("thermal", "Fitting thermal"),
    ("flicker", "Fitting flicker"),
]
FITTING_PROGRESS_LIVE_MAX_COMBOS = 8


_NOISYNULLOR_TEMPLATE_CACHE = {}


def _as_windows_path(path_like):
    return str(path_like).replace("/", "\\")


def _to_short_repo_path(path_like):
    """
    Render a short path relative to repo root when possible.
    Falls back to filename for external paths.
    """
    repo_root = SCRIPT_DIR.resolve()
    path = Path(path_like)
    try:
        resolved = path.resolve() if path.is_absolute() else Path.cwd().joinpath(path).resolve()
    except Exception:
        return _as_windows_path(path)
    try:
        rel = resolved.relative_to(repo_root)
        return _as_windows_path(rel)
    except Exception:
        return _as_windows_path(resolved)


def _normalize_input_spec_for_bsim(input_spec):
    """
    Normalize BSIM input spec for persistence in EKV_BSIM.ini.
    Prefer short project-relative path when resolvable.
    """
    return normalize_bsim_input_spec_for_persistence(input_spec)


def _parse_bool_text(value, arg_name):
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{arg_name} expects True/False, got: {value!r}")


def _format_table(rows, headers, indent="  "):
    if not rows:
        return []
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))
    out = []
    out.append(f"{indent}" + "  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))))
    out.append(f"{indent}" + "  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        out.append(f"{indent}" + "  ".join(str(row[i]).ljust(widths[i]) for i in range(len(headers))))
    return out


def _terminal_print(*args, **kwargs):
    kwargs["file"] = sys.__stdout__
    if "flush" not in kwargs:
        kwargs["flush"] = True
    print(*args, **kwargs)


def _gui_progress(stage, percent, detail=""):
    payload = {
        "stage": str(stage or ""),
        "percent": max(0, min(100, int(round(float(percent or 0))))),
        "detail": str(detail or ""),
    }
    _terminal_print("GUI_PROGRESS " + json.dumps(payload, sort_keys=True, separators=(",", ":")))


def _progress_symbols():
    encoding = getattr(sys.__stdout__, "encoding", None) or "utf-8"
    try:
        "✓×".encode(encoding)
        return "✓", "×"
    except Exception:
        return "OK", "X"


def _combo_label(entry):
    return f"{entry['device']}/{entry['corner']}/{entry['polarity']}"


def _new_terminal_output_log_path():
    terminal_output_dir = FITTING_LOG_DIR
    terminal_output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = terminal_output_dir.joinpath(f"fitting_terminal_output_{timestamp}.txt")
    if not base.exists():
        return base
    idx = 1
    while True:
        candidate = terminal_output_dir.joinpath(f"fitting_terminal_output_{timestamp}_{idx:02d}.txt")
        if not candidate.exists():
            return candidate
        idx += 1


def _combo_status_path(entry, source_lib):
    return _combo_log_dir(entry["param_tag"], source_lib) / "fit_status.json"


def _write_combo_status(entry, source_lib, *, state, terminal_output=None, reason="", progress=None):
    status_path = _combo_status_path(entry, source_lib)
    status_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "state": str(state or "").strip().lower() or "unknown",
        "device": str(entry.get("device", "")),
        "corner": str(entry.get("corner", "")),
        "polarity": str(entry.get("polarity", "")),
        "source": Path(str(source_lib)).stem,
        "param_tag": str(entry.get("param_tag", "")),
        "folder": _to_short_repo_path(status_path.parent),
        "terminal_output": _to_short_repo_path(terminal_output) if terminal_output else "",
        "reason": str(reason or ""),
        "progress": progress or {},
        "fitting_range": entry.get("fitting_range", {}),
        "fitting_range_source": entry.get("fitting_range_source", ""),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if payload["state"] == "running":
        payload["started_at"] = payload["updated_at"]
    else:
        previous = {}
        if status_path.exists():
            try:
                previous = json.loads(status_path.read_text(encoding="utf-8"))
            except Exception:
                previous = {}
        if previous.get("started_at"):
            payload["started_at"] = previous["started_at"]
        payload["finished_at"] = payload["updated_at"]
    status_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return status_path


@contextlib.contextmanager
def _redirect_fitting_output(log_path):
    with open(log_path, "w", encoding="utf-8", errors="ignore") as log_fp:
        with contextlib.redirect_stdout(log_fp), contextlib.redirect_stderr(log_fp):
            yield


def _render_fitting_progress_table(combo_labels, progress_status):
    step_headers = {
        "gm_vgs": "gm,VGS",
        "ciss": "ciss",
        "thermal": "thermal",
        "flicker": "flicker",
    }
    headers = ["Combo"] + [step_headers.get(step_key, step_key) for step_key, _ in FITTING_PROGRESS_STEPS]
    rows = []
    for combo in combo_labels:
        row = [combo]
        for step_key, _ in FITTING_PROGRESS_STEPS:
            row.append(progress_status.get(combo, {}).get(step_key, "-"))
        rows.append(tuple(row))
    return _format_table(rows, headers=headers)


def _can_use_live_table_update():
    stream = sys.__stdout__
    try:
        if not stream.isatty():
            return False
    except Exception:
        return False
    if os.name != "nt":
        return os.environ.get("TERM", "").lower() not in ("", "dumb")
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        if handle in (0, -1):
            return False
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)) == 0:
            return False
        enable_vt = 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        if (mode.value & enable_vt) == 0:
            if kernel32.SetConsoleMode(handle, mode.value | enable_vt) == 0:
                return False
        return True
    except Exception:
        return False


class _FittingProgressRenderer:
    def __init__(self, combo_count=0):
        self._stream = sys.__stdout__
        self._live = _can_use_live_table_update() and int(combo_count or 0) <= FITTING_PROGRESS_LIVE_MAX_COMBOS
        self._last_line_count = 0
        self._pending_non_live = False
        self._last_snapshot = None

    def _build_lines(self, combo_labels, progress_status):
        lines = ["=" * 72, "Fitting Progress", "=" * 72]
        lines.extend(_render_fitting_progress_table(combo_labels, progress_status))
        return lines

    def render(self, combo_labels, progress_status):
        snapshot = tuple(
            tuple(progress_status.get(combo, {}).get(step_key, "-") for step_key, _ in FITTING_PROGRESS_STEPS)
            for combo in combo_labels
        )
        if snapshot == self._last_snapshot:
            return
        self._last_snapshot = snapshot
        lines = self._build_lines(combo_labels, progress_status)
        if self._live:
            if self._last_line_count > 0:
                self._stream.write(f"\x1b[{self._last_line_count}F")
            self._stream.write("\n".join(lines))
            self._stream.write("\n")
            self._stream.write("\x1b[J")
            self._stream.flush()
            self._last_line_count = len(lines)
            return
        self._pending_non_live = True

    def finalize(self, combo_labels, progress_status):
        if self._live or not self._pending_non_live:
            return
        _terminal_print("\n" + "=" * 72)
        _terminal_print("Fitting Progress")
        _terminal_print("=" * 72)
        for line in _render_fitting_progress_table(combo_labels, progress_status):
            _terminal_print(line)
        self._pending_non_live = False


def _sanitize_token(text):
    token = re.sub(r"[^A-Za-z0-9_]", "_", str(text).strip())
    token = re.sub(r"_+", "_", token).strip("_")
    if not token:
        token = "X"
    if token[0].isdigit():
        token = f"X_{token}"
    return token


def _corner_sort_key(corner_name):
    upper = str(corner_name).upper()
    root = upper.split("_", 1)[0]
    if root in CORNER_PRIORITY:
        return (0, CORNER_PRIORITY.index(root), upper)
    return (1, upper)


def _entry_sort_key(entry):
    polarity_rank = 0 if str(entry["polarity"]).upper() == "NMOS" else 1
    device = str(entry["device"]).strip()
    return (polarity_rank, len(device), device.upper(), _corner_sort_key(entry["corner"]))


def _dedup_preserve_order(items):
    out = []
    seen = set()
    for item in items:
        key = item.upper()
        if key in seen:
            continue
        out.append(item)
        seen.add(key)
    return out


def _parse_csv_list(csv_text):
    vals = [v.strip() for v in str(csv_text).split(",")]
    vals = [v for v in vals if v]
    return _dedup_preserve_order(vals)


def _combo_param_tag(device, corner):
    return f"{_sanitize_token(device)}_{_sanitize_token(corner)}"


def _combo_subckt_name(device, corner):
    return "noisy_nullor"


def _combo_artifact_dir(package_dir, device, corner):
    return Path(package_dir).joinpath(_combo_param_tag(device, corner))


def _package_rel_path(path_like):
    path = Path(path_like).resolve()
    try:
        return path.relative_to(SCRIPT_DIR.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _json_value(payload):
    return json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _interface_combo_key(device, corner, polarity=None):
    parts = [_sanitize_token(device), _sanitize_token(corner)]
    if polarity:
        parts.append(_sanitize_token(polarity))
    return "__".join(parts)


def _load_interface_config(raw_bsim_path):
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    ini_path = ekv_package_ini_path_for_bsim(raw_bsim_path)
    if ini_path.exists():
        cp.read(ini_path, encoding="utf-8")
    return cp, ini_path


def _write_interface_config(raw_bsim_path, cp):
    package_source = Path(raw_bsim_path).resolve()
    ini_path = ekv_package_ini_path_for_bsim(raw_bsim_path)
    cp.optionxform = str
    if not cp.has_section("main"):
        cp.add_section("main")
    cp["main"]["format_version"] = '"1"'
    cp["main"]["bsimfile"] = f'"{_package_rel_path(package_source)}"'
    cp["main"]["source_bsimfile"] = f'"{_package_rel_path(raw_bsim_path)}"'
    cp["main"]["package_dir"] = f'"{_package_rel_path(ini_path.parent)}"'
    cp["main"]["libtype"] = '"lib"'
    ini_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = configparser.ConfigParser(interpolation=None)
    ordered.optionxform = str
    for section in ("main", "discovery", "parser", "devices"):
        if cp.has_section(section):
            ordered.add_section(section)
            for key, value in cp[section].items():
                ordered[section][key] = value
    for section in cp.sections():
        if section in ordered.sections():
            continue
        ordered.add_section(section)
        for key, value in cp[section].items():
            ordered[section][key] = value
    with open(ini_path, "w", encoding="utf-8") as handle:
        ordered.write(handle)
    text = ini_path.read_text(encoding="utf-8")
    ini_path.write_text(text.rstrip() + "\n", encoding="utf-8")
    return ini_path


def _is_m1_instantiable_entry(entry):
    source = str(entry.get("definition_source", "")).strip().lower()
    return source.startswith(".model")


def _geometry_payload(bsim_path, entry):
    configured_range = _configured_fitting_range(strict=False)
    try:
        result = extract_model_bounds_for_combo(
            bsim_path=bsim_path,
            device_root=entry["device"],
            corner=entry["corner"],
            polarity=entry["polarity"],
        )
    except Exception as exc:
        result = {"ok": False, "reason": str(exc)}
    if result.get("ok"):
        bounds = result.get("bounds", {}) or {}
        return {
            "l_min": float(bounds["lmin"]),
            "l_max": float(bounds["lmax"]),
            "w_min": float(bounds["wmin"]),
            "w_max": float(bounds["wmax"]),
            "geometry_source": "adaptive",
        }
    complete_configured = _complete_range_or_none(configured_range)
    if complete_configured is not None:
        payload = {
            "l_min": float(complete_configured["Lmin"]),
            "l_max": float(complete_configured["Lmax"]),
            "w_min": float(complete_configured["Wmin"]),
            "w_max": float(complete_configured["Wmax"]),
            "geometry_source": "fitting_range",
        }
        payload["geometry_reason"] = str(result.get("reason", "adaptive bounds unavailable"))
        return payload
    payload = {
        "geometry_source": "unavailable",
        "l_min": None,
        "l_max": None,
        "w_min": None,
        "w_max": None,
    }
    payload["geometry_reason"] = str(result.get("reason", "adaptive bounds unavailable"))
    return payload


def _effective_fitting_geometry_payload(payload):
    if any(payload.get(key) is None for key in ("l_min", "l_max", "w_min", "w_max")):
        return dict(payload)
    range_info = _resolve_fitting_geometry_range(
        payload["l_min"],
        payload["l_max"],
        payload["w_min"],
        payload["w_max"],
    )
    effective = range_info.get("effective") or {}
    out = dict(payload)
    out["l_min"] = float(effective.get("Lmin", payload["l_min"]))
    out["l_max"] = float(effective.get("Lmax", payload["l_max"]))
    out["w_min"] = float(effective.get("Wmin", payload["w_min"]))
    out["w_max"] = float(effective.get("Wmax", payload["w_max"]))
    if range_info.get("enabled"):
        out["geometry_effective_source"] = "fitting_range"
    return out


def _parse_metric_length_value(value, label):
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    match = re.fullmatch(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-zµ碌]*)", raw)
    if not match:
        raise ValueError(f"Invalid {label}: {raw}")
    number = float(match.group(1))
    unit = match.group(2).lower()
    scale = {
        "": 1.0,
        "m": 1.0,
        "meter": 1.0,
        "meters": 1.0,
        "nm": 1e-9,
        "um": 1e-6,
        "µm": 1e-6,
        "碌m": 1e-6,
        "mm": 1e-3,
    }.get(unit)
    if scale is None:
        raise ValueError(f"Unsupported unit in {label}: {raw}. Use m, mm, um, or nm.")
    result = number * scale
    if not result > 0:
        raise ValueError(f"{label} must be positive: {raw}")
    return result


def _configured_fitting_range(strict=True):
    cfg = dict(FITTING_CFG.get("fitting_range", {}) or {})
    values = {
        "Lmin": cfg.get("Lmin"),
        "Lmax": cfg.get("Lmax"),
        "Wmin": cfg.get("Wmin"),
        "Wmax": cfg.get("Wmax"),
    }
    if all(value is None for value in values.values()):
        return None
    out = {key: (float(value) if value is not None else None) for key, value in values.items()}
    for key, value in out.items():
        if value is not None and value <= 0.0:
            raise ValueError(f"Invalid fitting range: {key} must be positive.")
    if out["Lmin"] is not None and out["Lmax"] is not None and out["Lmin"] >= out["Lmax"]:
        raise ValueError("Invalid fitting range: fitting_lmax must be greater than fitting_lmin.")
    if out["Wmin"] is not None and out["Wmax"] is not None and out["Wmin"] >= out["Wmax"]:
        raise ValueError("Invalid fitting range: fitting_wmax must be greater than fitting_wmin.")
    return out


def _complete_range_or_none(fitting_range):
    if not fitting_range:
        return None
    if any(fitting_range.get(key) is None for key in ("Lmin", "Lmax", "Wmin", "Wmax")):
        return None
    return dict(fitting_range)


def _format_range_bounds(bounds):
    return (
        f"L=[{bounds['Lmin']:.3e}, {bounds['Lmax']:.3e}], "
        f"W=[{bounds['Wmin']:.3e}, {bounds['Wmax']:.3e}]"
    )


def _validate_effective_fitting_range(bounds, device, corner):
    missing = [key for key in ("Lmin", "Lmax", "Wmin", "Wmax") if bounds.get(key) is None]
    if missing:
        raise ValueError(
            f"Incomplete fitting range for device={device}, corner={corner}: "
            f"missing {', '.join(missing)}."
        )
    out = {key: float(bounds[key]) for key in ("Lmin", "Lmax", "Wmin", "Wmax")}
    for key, value in out.items():
        if not value > 0.0:
            raise ValueError(
                f"Invalid fitting range for device={device}, corner={corner}: {key} must be positive."
            )
    if out["Wmax"] <= out["Wmin"]:
        raise ValueError(
            f"Invalid fitting range for device={device}, corner={corner}: "
            "Wmax must be greater than Wmin."
        )
    if out["Lmax"] <= out["Lmin"]:
        raise ValueError(
            f"Invalid fitting range for device={device}, corner={corner}: "
            "Lmax must be greater than Lmin."
        )
    return out


def _resolve_effective_fitting_range(device, corner, adaptive_bounds, user_range=None, source_label="EKV_BSIM.ini"):
    configured = user_range if user_range is not None else _configured_fitting_range()
    adaptive_ok = bool(adaptive_bounds.get("ok"))
    auto_range = None
    if adaptive_ok:
        bounds = adaptive_bounds.get("bounds", {}) or {}
        auto_range = {
            "Lmin": float(bounds["lmin"]),
            "Lmax": float(bounds["lmax"]),
            "Wmin": float(bounds["wmin"]),
            "Wmax": float(bounds["wmax"]),
        }
    resolved = {}
    sources = {}
    missing = []
    ini_key_map = {
        "Lmin": "fitting_lmin",
        "Lmax": "fitting_lmax",
        "Wmin": "fitting_wmin",
        "Wmax": "fitting_wmax",
    }
    for key in ("Lmin", "Lmax", "Wmin", "Wmax"):
        if configured and configured.get(key) is not None:
            resolved[key] = float(configured[key])
            sources[key] = source_label
        elif auto_range is not None:
            resolved[key] = float(auto_range[key])
            sources[key] = "adaptive"
        else:
            resolved[key] = None
            sources[key] = "missing"
            missing.append(ini_key_map[key])
    if missing:
        reason = adaptive_bounds.get("reason", "adaptive bounds unavailable")
        raise ValueError(
            f"Cannot resolve fitting range for device={device}, corner={corner}: "
            f"{reason}. Fill {', '.join(missing)} in EKV_BSIM.ini [Fitting_cfg_gm_noise] "
            "or provide explicit fitting range values."
        )
    effective = _validate_effective_fitting_range(resolved, device, corner)
    outside_auto = False
    if auto_range is not None:
        outside_auto = _range_outside_auto(effective, auto_range)
    return {
        "effective": effective,
        "auto": auto_range,
        "sources": sources,
        "source_label": source_label if configured else "adaptive",
        "outside_auto": outside_auto,
        "configured": dict(configured) if configured else None,
    }


def _range_outside_auto(fitting_range, auto_range):
    return (
        fitting_range["Lmin"] < auto_range["Lmin"]
        or fitting_range["Lmax"] > auto_range["Lmax"]
        or fitting_range["Wmin"] < auto_range["Wmin"]
        or fitting_range["Wmax"] > auto_range["Wmax"]
    )


def _update_interface_discovery(raw_bsim_path, parser_bsim_path, entries, prepared=None):
    cp, _ini_path = _load_interface_config(raw_bsim_path)
    if not cp.has_section("main"):
        cp.add_section("main")
    if cp.has_section("discovery"):
        cp.remove_section("discovery")
    cp.add_section("discovery")
    package_source = Path(raw_bsim_path).resolve()
    if prepared and prepared.get("changed"):
        cp["main"]["parser_input"] = f'"{_package_rel_path(parser_bsim_path)}"'
    cp["main"]["bsimfile"] = f'"{_package_rel_path(package_source)}"'
    for entry in sorted(entries or [], key=_entry_sort_key):
        instantiable = _is_m1_instantiable_entry(entry)
        payload = {
            "device": str(entry.get("device", "")),
            "corner": str(entry.get("corner", "")),
            "channel": "N" if str(entry.get("polarity", "")).upper() == "NMOS" else "P",
            "polarity": str(entry.get("polarity", "")),
            "definition_source": str(entry.get("definition_source", "")),
            "instantiable": bool(instantiable),
            "status": "candidate" if instantiable else "unsupported",
        }
        if not instantiable:
            payload["reason"] = "subckt_only_or_non_m1_definition"
        key = _interface_combo_key(entry.get("device", ""), entry.get("corner", ""))
        cp["discovery"][key] = _json_value(payload)
    ini_path = _write_interface_config(raw_bsim_path, cp)
    print(f"Interface ini: {_to_short_repo_path(ini_path)}")
    return ini_path


def _entry_map_by_combo(entries):
    mapped = {}
    for entry in entries or []:
        mapped[
            (
                str(entry.get("device", "")).strip().lower(),
                str(entry.get("corner", "")).strip().upper(),
                str(entry.get("polarity", "")).strip().upper(),
            )
        ] = entry
    return mapped


def _update_interface_parser(raw_bsim_path, parser_bsim_path, entries, report):
    cp, _ini_path = _load_interface_config(raw_bsim_path)
    if cp.has_section("parser"):
        cp.remove_section("parser")
    cp.add_section("parser")
    entry_map = _entry_map_by_combo(entries)
    wrapper_path = Path(report.get("wrapper_path", "") or get_solution_wrapper_lib_path(parser_bsim_path)).resolve()
    for item in report.get("combo_results", []) or []:
        key_tuple = _combo_result_key_from_label(item.get("combo", ""))
        if key_tuple is None:
            continue
        entry = entry_map.get(key_tuple)
        if entry is None:
            device, corner, polarity = key_tuple
            entry = {"device": device, "corner": corner, "polarity": polarity}
        status = "success" if item.get("ok") else ("skipped" if item.get("skipped") else "failed")
        payload = {
            "device": str(entry.get("device", "")),
            "corner": str(entry.get("corner", "")),
            "channel": "N" if str(entry.get("polarity", "")).upper() == "NMOS" else "P",
            "polarity": str(entry.get("polarity", "")),
            "status": status,
            "wrapper": _package_rel_path(wrapper_path),
        }
        reason = str(item.get("skip_reason") or item.get("reason") or "").strip()
        if reason:
            payload["reason"] = reason
        if status == "success":
            payload.update(_geometry_payload(parser_bsim_path, entry))
        key = _interface_combo_key(entry.get("device", ""), entry.get("corner", ""))
        cp["parser"][key] = _json_value(payload)
    ini_path = _write_interface_config(raw_bsim_path, cp)
    print(f"Interface parser results: {_to_short_repo_path(ini_path)}")
    return ini_path


def _update_interface_devices(raw_bsim_path, active_bsim_path, written_combos, combo_lib_paths):
    cp, _ini_path = _load_interface_config(raw_bsim_path)
    if not cp.has_section("devices"):
        cp.add_section("devices")
    for combo in sorted(written_combos or [], key=_entry_sort_key):
        device = str(combo.get("device", "")).strip()
        corner = str(combo.get("corner", "")).strip()
        payload = {
            "device": device,
            "corner": corner,
            "channel": "N" if str(combo.get("polarity", "")).upper() == "NMOS" else "P",
            "polarity": str(combo.get("polarity", "")),
            "Vgs_max": float(NGSPICE_OP_CFG["vgs_stop"]),
            "Vgs_min": float(NGSPICE_OP_CFG["vgs_start"]),
        }
        if combo.get("fitting_range"):
            fitting_range = combo.get("fitting_range", {}) or {}
            payload.update(
                {
                    "l_min": float(fitting_range["l_min"]),
                    "l_max": float(fitting_range["l_max"]),
                    "w_min": float(fitting_range["w_min"]),
                    "w_max": float(fitting_range["w_max"]),
                    "geometry_source": combo.get("fitting_range_source", "fitting_range"),
                    "geometry_effective_source": "fitting_range",
                    "geometry_components": fitting_range.get("sources", {}),
                }
            )
        else:
            payload.update(
                _effective_fitting_geometry_payload(_geometry_payload(active_bsim_path, combo))
            )
        lib_path = combo_lib_paths.get(
            (
                str(combo.get("device", "")).strip().lower(),
                str(combo.get("corner", "")).strip().upper(),
            )
        )
        if lib_path is not None:
            payload["slicap_lib"] = _package_rel_path(lib_path)
        for _geom_key in ("geometry_source", "geometry_effective_source", "geometry_components"):
            payload.pop(_geom_key, None)
        legacy_key = device
        if cp.has_option("devices", legacy_key):
            cp.remove_option("devices", legacy_key)
        cp["devices"][_interface_combo_key(device, corner)] = _json_value(payload)
    ini_path = _write_interface_config(raw_bsim_path, cp)
    print(f"Interface devices: {_to_short_repo_path(ini_path)}")
    return ini_path


def _noise_values_for_combo(noise_params, polarity):
    defaults = POLARITY_DEFAULTS[polarity]
    kf = noise_params.get("KF", defaults["KF"])
    af = noise_params.get("AF", defaults["AF"])
    vkf = noise_params.get("V_KF", defaults["V_KF"])
    kf_exp = noise_params.get("KF_EXP", defaults["KF_EXP"])
    noc = noise_params.get("NoC", 1.0)
    return kf, af, vkf, kf_exp, noc


def _param_value_line(name, value, comment):
    return f"+ {name:<24}= {value} ; {comment}"


def _template_noisynullor_identity(polarity):
    if polarity == "NMOS":
        return "noisy_nullor_nch", "_N"
    if polarity == "PMOS":
        return "noisy_nullor_pch", "_P"
    raise ValueError(f"Unsupported polarity for noisyNullor template rendering: {polarity}")


def _load_noisynullor_template_block(polarity, template_lib=DEFAULT_TEMPLATE_EKV_LIB):
    cache_key = (str(template_ekv_lib_signature_id(template_lib)), str(polarity).upper())
    cached = _NOISYNULLOR_TEMPLATE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    subckt_name, _ = _template_noisynullor_identity(str(polarity).upper())
    text = read_template_ekv_lib_text(template_lib)
    pattern = re.compile(
        rf"(?ims)^[ \t]*\.subckt[ \t]+{re.escape(subckt_name)}\b.*?^[ \t]*\.ends\b[^\r\n]*"
    )
    match = pattern.search(text)
    if match is None:
        raise ValueError(
            f"Could not find {subckt_name} in template EKV lib."
        )
    block = match.group(0).strip()
    _NOISYNULLOR_TEMPLATE_CACHE[cache_key] = block
    return block


def _replace_param_assignment(block, param_name, expr_text):
    pattern = re.compile(
        rf"(?im)^(\s*\+\s*{re.escape(param_name)}\s*=\s*)\{{.*?\}}(\s*(?:;.*)?)$"
    )
    replaced, count = pattern.subn(
        lambda m: f"{m.group(1)}{{{expr_text}}}{m.group(2)}",
        block,
        count=1,
    )
    if count != 1:
        raise ValueError(f"Could not rewrite '{param_name}' assignment from template block.")
    return replaced


def _insert_local_param_lines(block, param_lines):
    lines = block.splitlines()
    for idx, line in enumerate(lines):
        if re.match(r"^\s*\.param\b", line, flags=re.IGNORECASE):
            insert = ["* Process parameters", *param_lines, ""]
            return "\n".join(lines[: idx + 1] + insert + lines[idx + 1 :])
    raise ValueError("Could not find .param block in noisy-nullor template.")


def _render_template_based_noisynullor_subckt(
    polarity,
    tag,
    subckt_name,
    template_lib=DEFAULT_TEMPLATE_EKV_LIB,
    local_param_lines=None,
):
    polarity = str(polarity).upper()
    _, suffix = _template_noisynullor_identity(polarity)
    block = _load_noisynullor_template_block(polarity, template_lib=template_lib)

    block = re.sub(
        rf"\b([A-Za-z][A-Za-z0-9_]*){re.escape(suffix)}\b",
        lambda m: m.group(1),
        block,
    )
    block = re.sub(r"\bKF\b", "KF_0", block)
    block = re.sub(r"\bV_GS\b", "VGS", block)
    block = re.sub(
        r"(?im)^(\s*I1\s+inP\s+inN\s+I\s+value=0)\s+noise=\{2\*q\*IG\}(\s*;.*)?$",
        r"\1                                 ; gate shot noise = 0",
        block,
    )
    block = re.sub(
        r"(?im)^\s*\*\s*CMOS\s+[NP]\s+device noise sources:.*(?:\r?\n)?",
        "",
        block,
    )
    block = re.sub(
        r"(?im)^(\s*\.subckt\s+)\S+",
        lambda m: f"{m.group(1)}{subckt_name}",
        block,
        count=1,
    )
    if local_param_lines:
        block = _insert_local_param_lines(block, local_param_lines)
    return block.strip()


def _tox_trace_comment_lines(tox_info):
    info = dict(tox_info or {})
    source_field = str(info.get("source_field", "")).strip()
    source_expr = str(info.get("source_expr", "")).strip()
    status = str(info.get("status", "")).strip()
    resolved = info.get("resolved_terms", {}) or {}
    initialized = info.get("initialized_terms", {}) or {}
    resolved_text = (
        ", ".join(f"{k}={float(v):.6e}" for k, v in sorted(resolved.items()))
        if resolved else "none"
    )
    initialized_text = (
        ", ".join(f"{k}=0" for k in sorted(initialized.keys()))
        if initialized else "none"
    )
    return [
        "* ------------------------------------------------------------------",
        "* Basic expressions:",
        "+ C_OX                    = {epsilon_0*epsilon_SiO2/TOX} ; oxide capacitance [F/m^2]",
        "+ I_0                     = {2*N_s*u_0*C_OX*U_T^2} ; technology current [A]",
        "* ------------------------------------------------------------------",
        "* Process parameters with their values derived from the BSIM model:",
        "* TOX extraction:",
        f"*   source field : {source_field}",
        f"*   source expr  : {source_expr}",
        f"*   resolved     : {resolved_text}",
        f"*   initialized  : {initialized_text}",
        f"*   status       : {status}",
    ]


def _render_combo_library_block(combo, ekv_params, noise_params, template_lib=DEFAULT_TEMPLATE_EKV_LIB):
    device = combo["device"]
    corner = combo["corner"]
    polarity = combo["polarity"]
    tag = combo["param_tag"]
    subckt_name = _combo_subckt_name(device, corner)

    defaults = POLARITY_DEFAULTS[polarity]
    tox = float(ekv_params.get("TOX", EPSILON_0 * EPSILON_SIO2 / ekv_params["C_OX"]))
    beta = ekv_params.get("beta", defaults.get("BETA", 1.0))
    kf, af, vkf, kf_exp, noc = _noise_values_for_combo(noise_params, polarity)

    local_param_lines = _tox_trace_comment_lines(combo.get("tox_info")) + [
        _param_value_line("TOX", f"{tox:.6e}", "oxide thickness [m]"),
        "* ------------------------------------------------------------------",
        "* Parameters fitted or derived by the BSIM-EKV fitting flow:",
        _param_value_line("Vth", f"{ekv_params['Vth']:.6e}", "threshold voltage [V]"),
        _param_value_line("CGSO", f"{ekv_params['CGSO']:.6e}", "gate source/drain overlap [F/m]"),
        _param_value_line("AF", f"{af:.6e}", "flicker noise exponent"),
        _param_value_line("N_s", f"{ekv_params['N_s']:.6e}", "substrate factor [-]"),
        _param_value_line("Theta", f"{ekv_params['Theta']:.6e}", "vertical field mobility reduction [1/V]"),
        _param_value_line("E_CRIT", f"{ekv_params['E_CRIT']:.6e}", "critical lateral field [V/m]"),
        _param_value_line("u_0", f"{ekv_params['u_0']:.6e}", "zero-field mobility [m^2/V/s]"),
        _param_value_line("beta_1", f"{beta:.6e}", "smoothing exponent for VGS transition shaping [-]"),
        _param_value_line("KF_0", f"{kf:.6e}", "flicker noise coefficient"),
        _param_value_line("V_KF", f"{vkf:.6e}", "flicker noise voltage factor [V]"),
        _param_value_line("KF_EXP", f"{kf_exp:.6e}", "exponent applied to EKV flicker gain term [-]"),
        _param_value_line("NoC", f"{noc:.6e}", "thermal noise correction factor [-]"),
    ]

    subckt = _render_template_based_noisynullor_subckt(
        polarity=polarity,
        tag=tag,
        subckt_name=subckt_name,
        template_lib=template_lib,
        local_param_lines=local_param_lines,
    )

    return "\n".join(
        [
            f"* Combo: device={device}, corner={corner}, polarity={polarity}",
            f"* Subckt: {subckt_name}",
            f"* Param tag: {tag}",
            subckt,
        ]
    )


def _build_header_lines(meta):
    lines = []
    lines.append('"BSIM->EKV fitted multi-combo library"')
    lines.append("* ==================================================================")
    lines.append(f"* Generated time: {meta['generated_time']}")
    lines.append(f"* BSIM input library: {meta['bsim_input']}")
    lines.append(f"* Output library: {meta['output_lib']}")
    lines.append("* Fitting controls:")
    lines.append(f"*   STAGE1_N_GEN = {STAGE1_N_GEN}")
    lines.append(f"*   STAGE2_N_GEN = {STAGE2_N_GEN}")
    lines.append(f"*   NOISE_N_GEN  = {NOISE_N_GEN}")
    lines.append(f"*   GRID_NUM     = {GRID_NUM}")

    gm = FITTING_CFG["gm"]
    nz = FITTING_CFG["noise"]
    configured_range = _configured_fitting_range(strict=False)
    if configured_range is None:
        range_text = "adaptive BSIM geometry per combo"
    else:
        range_text = (
            f"L=[{configured_range['Lmin']:.3e}, {configured_range['Lmax']:.3e}], "
            f"W=[{configured_range['Wmin']:.3e}, {configured_range['Wmax']:.3e}]"
        )
    lines.append("* Fitting ranges:")
    lines.append(
        f"*   GM: {range_text}, "
        f"rule: W>{gm.get('wl_ratio_min', 1.0):g}*L, "
        f"VGS_ext_magnitude=[{NGSPICE_OP_CFG['vgs_start']}, {NGSPICE_OP_CFG['vgs_stop']}], Npts={gm['Npts']}"
    )
    lines.append(
        f"*   Noise: {range_text}, "
        f"rule: W>{nz.get('wl_ratio_min', 1.0):g}*L, "
        f"ID source=gm-traces(log, <= {nz['Npts_ID']} pts/WL), fmin={nz['fmin']}"
    )
    lines.append(
        f"*   Bias: vdd={NGSPICE_OP_CFG['vdd']}, vs={NGSPICE_OP_CFG['vs']}, "
        f"vds={NGSPICE_OP_CFG['vds']}, vbs={NGSPICE_OP_CFG['vbs']}"
    )
    lines.append("* ==================================================================")
    return lines


def _polarity_to_fitting_dev(polarity):
    p = str(polarity).upper()
    if p == "NMOS":
        return "nch"
    if p == "PMOS":
        return "pch"
    raise ValueError(f"Unsupported polarity: {polarity}")


def _normalize_lib_stmt_for_combo(bsim_path, corner):
    # Keep the host identity; fitting renders the simulator token at launch.
    return f'.lib "{Path(bsim_path).resolve().as_posix()}" {corner}'


def _rms_error_file(param_tag, source_lib=None):
    # Legacy helper kept for compatibility; staged reuse now uses single Fitted_parameters file.
    return _combo_log_dir(param_tag, source_lib) / f"rms_errors_{param_tag}.md"


def _signature_mismatch_file(file_path):
    return sig_mismatch_file(Path(file_path).parent)


def _append_signature_mismatch(stage_label, file_path, diffs, combo_label=None):
    return sig_mismatch_append(
        Path(file_path).parent,
        stage_label=stage_label,
        file_path=file_path,
        diffs=diffs,
        combo_label=combo_label,
        path_formatter=_to_short_repo_path,
    )


def _build_dc_signature(
    entry,
    bsim_path,
    ekvlib_path,
    gm_bounds=None,
    solution_param_hash=None,
    solution_param_count=None,
):
    gm = FITTING_CFG["gm"]
    gm_bounds = gm_bounds or {
        "Lmin": gm["Lmin"],
        "Lmax": gm["Lmax"],
        "Wmin": gm["Wmin"],
        "Wmax": gm["Wmax"],
    }
    range_payload = {
        "Lmin": gm_bounds["Lmin"],
        "Lmax": gm_bounds["Lmax"],
        "Wmin": gm_bounds["Wmin"],
        "Wmax": gm_bounds["Wmax"],
        "wl_ratio_min": float(gm.get("wl_ratio_min", 1.0)),
        "gridnumL": GRID_NUM,
        "gridnumW": GRID_NUM,
        "Npts": gm["Npts"],
        "bias_mode": "VGS",
        "vgs_start": NGSPICE_OP_CFG["vgs_start"],
        "vgs_stop": NGSPICE_OP_CFG["vgs_stop"],
        "vdd": NGSPICE_OP_CFG["vdd"],
        "vs": NGSPICE_OP_CFG["vs"],
        "vds": NGSPICE_OP_CFG["vds"],
        "vbs": NGSPICE_OP_CFG["vbs"],
        "freq_in": NGSPICE_OP_CFG["freq_in"],
        "stage1_obj_weights": list(OPTIMIZER_CFG["stage1"]["obj_weights"]),
        "stage1_tiebreak_enable": bool(OPTIMIZER_CFG["stage1"]["tiebreak_enable"]),
        "stage1_tiebreak_rel_tol": float(OPTIMIZER_CFG["stage1"]["tiebreak_rel_tol"]),
        "stage1_tiebreak_top_k": int(OPTIMIZER_CFG["stage1"]["tiebreak_top_k"]),
        "stage1_tiebreak_vgs_error_mode": str(OPTIMIZER_CFG["stage1"]["tiebreak_vgs_error_mode"]),
        "stage1_tiebreak_rel_eps": float(OPTIMIZER_CFG["stage1"]["tiebreak_rel_eps"]),
        "fitting_Lmin": gm_bounds["Lmin"],
        "fitting_Lmax": gm_bounds["Lmax"],
        "fitting_Wmin": gm_bounds["Wmin"],
        "fitting_Wmax": gm_bounds["Wmax"],
    }
    if solution_param_hash:
        range_payload["solution_param_hash"] = str(solution_param_hash).strip()
    if solution_param_count is not None:
        range_payload["solution_param_count"] = int(solution_param_count)
    if entry.get("tox_info"):
        range_payload["tox_value"] = float(entry["tox_info"]["value"])
        range_payload["tox_status"] = str(entry["tox_info"].get("status", ""))
    return build_stage_signature(
        stage="gm",
        model_name=entry["device"],
        corner=entry["corner"],
        fitting_range=range_payload,
        bsim_path=bsim_path,
        ekv_path=ekvlib_path,
    )


def _build_noise_signature(
    entry,
    bsim_path,
    ekvlib_path,
    noise_bounds=None,
    solution_param_hash=None,
    solution_param_count=None,
):
    nz = FITTING_CFG["noise"]
    noise_bounds = noise_bounds or {
        "Lmin": nz["Lmin"],
        "Lmax": nz["Lmax"],
        "Wmin": nz["Wmin"],
        "Wmax": nz["Wmax"],
    }
    range_payload = {
        "Lmin": noise_bounds["Lmin"],
        "Lmax": noise_bounds["Lmax"],
        "Wmin": noise_bounds["Wmin"],
        "Wmax": noise_bounds["Wmax"],
        "wl_ratio_min": float(nz.get("wl_ratio_min", 1.0)),
        "gridnumL": GRID_NUM,
        "gridnumW": GRID_NUM,
        "Npts_ID": nz["Npts_ID"],
        "fmin": nz["fmin"],
        "id_source": "gm_traces",
        "id_downsample": "log",
        "vdd": NGSPICE_OP_CFG["vdd"],
        "vs": NGSPICE_OP_CFG["vs"],
        "vds": NGSPICE_OP_CFG["vds"],
        "vbs": NGSPICE_OP_CFG["vbs"],
        "freq_in": NGSPICE_OP_CFG["freq_in"],
        "noise_algorithm": "segmented_direct_vgs_v4_twostage_kfexp",
        "noise_n_gen": NOISE_N_GEN,
        "direct_vgs": True,
        "fmax_divisor": float(NOISE_EXTRACTION_CFG["fmax_divisor"]),
        "fmax_clip_min": float(NOISE_EXTRACTION_CFG["fmax_clip_min"]),
        "fmax_clip_max": float(NOISE_EXTRACTION_CFG["fmax_clip_max"]),
        "num_dec": int(NOISE_EXTRACTION_CFG["num_dec"]),
        "flicker_thermal_tol": float(NOISE_EXTRACTION_CFG["flicker_thermal_tol"]),
        "flicker_window_min_points": int(NOISE_EXTRACTION_CFG["flicker_window_min_points"]),
        "flicker_window_min_decades": float(NOISE_EXTRACTION_CFG["flicker_window_min_decades"]),
        "thermal_noc_enable": bool(NOISE_EXTRACTION_CFG["thermal_noc_enable"]),
        "thermal_noc_default": float(NOISE_EXTRACTION_CFG["thermal_noc_default"]),
        "thermal_noc_min": float(NOISE_EXTRACTION_CFG["thermal_noc_min"]),
        "thermal_noc_max": float(NOISE_EXTRACTION_CFG["thermal_noc_max"]),
        "fitting_Lmin": noise_bounds["Lmin"],
        "fitting_Lmax": noise_bounds["Lmax"],
        "fitting_Wmin": noise_bounds["Wmin"],
        "fitting_Wmax": noise_bounds["Wmax"],
    }
    if solution_param_hash:
        range_payload["solution_param_hash"] = str(solution_param_hash).strip()
    if solution_param_count is not None:
        range_payload["solution_param_count"] = int(solution_param_count)
    if entry.get("tox_info"):
        range_payload["tox_value"] = float(entry["tox_info"]["value"])
        range_payload["tox_status"] = str(entry["tox_info"].get("status", ""))
    return build_stage_signature(
        stage="noise",
        model_name=entry["device"],
        corner=entry["corner"],
        fitting_range=range_payload,
        bsim_path=bsim_path,
        ekv_path=ekvlib_path,
    )


def _signature_matches(file_path, expected_signature, stage_label):
    stage = str(stage_label).strip().lower()
    if stage in ("gm", "noise"):
        existing_signature = read_stage_signatures_from_txt(file_path).get(stage)
    else:
        existing_signature = read_signature_from_txt(file_path)
    match, diffs = compare_signature_meta(existing_signature, expected_signature)
    return bool(match), (diffs or [])


def run_fitting_combo(
    entry,
    bsim_path,
    template_lib,
    solution_param_hash=None,
    solution_param_count=None,
    progress_cb=None,
    fitting_range_override=None,
):
    device = entry["device"]
    corner = entry["corner"]
    polarity = entry["polarity"]
    param_tag = entry["param_tag"]
    dev_fit = _polarity_to_fitting_dev(polarity)
    lib_stmt = _normalize_lib_stmt_for_combo(bsim_path, corner)
    lib_stmt_display = f'.lib "{_to_short_repo_path(bsim_path)}" {corner}'
    ekvlib_ref = template_ekv_lib_signature_id(template_lib)

    print("\n" + "=" * 72)
    print(f"Fitting combo: device={device}, corner={corner}, polarity={polarity}")
    print(f"BSIM LIB stmt: {lib_stmt_display}")
    print(f"Param tag    : {param_tag}")
    print("=" * 72)
    print("Fitting iteration settings:")
    print(f"  - Stage 1 n_gen (gm core + VGS refine): {STAGE1_N_GEN}")
    print(f"  - Stage 2 n_gen (ciss):      {STAGE2_N_GEN}")
    print(f"  - Noise maxiter (flicker):   {NOISE_N_GEN}")
    print(f"  - Grid size (L=W):           {GRID_NUM}")
    print(f"  - Geometry rule:             W > {FITTING_CFG['gm'].get('wl_ratio_min', 1.0):g}*L")

    tox_info = extract_tox_for_combo(
        bsim_path=bsim_path,
        device_root=device,
        corner=corner,
        polarity=polarity,
    )
    if not tox_info.get("ok"):
        raise ValueError(
            f"Cannot derive TOX for device={device}, corner={corner}: "
            f"{tox_info.get('reason', 'unknown reason')}"
        )
    entry["tox_info"] = tox_info
    print(
        "[TOX] Derived oxide thickness: "
        f"{float(tox_info['value']):.6e} m from "
        f"{tox_info.get('source_field')}={tox_info.get('source_expr')}"
    )
    resolved_terms = tox_info.get("resolved_terms", {}) or {}
    initialized_terms = tox_info.get("initialized_terms", {}) or {}
    if resolved_terms:
        print(
            "[TOX] Resolved terms: "
            + ", ".join(f"{k}={float(v):.6e}" for k, v in sorted(resolved_terms.items()))
        )
    if initialized_terms:
        print(
            "[TOX] Initialized unresolved terms to 0: "
            + ", ".join(str(k) for k in sorted(initialized_terms.keys()))
        )

    adaptive_bounds = extract_model_bounds_for_combo(
        bsim_path=bsim_path,
        device_root=device,
        corner=corner,
        polarity=polarity,
    )
    range_info = _resolve_effective_fitting_range(
        device,
        corner,
        adaptive_bounds,
        user_range=fitting_range_override,
        source_label="GUI preview" if fitting_range_override is not None else "EKV_BSIM.ini",
    )
    gm_bounds = dict(range_info["effective"])
    noise_bounds = dict(gm_bounds)
    entry["fitting_range"] = {
        "l_min": gm_bounds["Lmin"],
        "l_max": gm_bounds["Lmax"],
        "w_min": gm_bounds["Wmin"],
        "w_max": gm_bounds["Wmax"],
        "sources": range_info.get("sources", {}),
    }
    entry["fitting_range_source"] = range_info.get("source_label", "")
    if adaptive_bounds.get("ok"):
        bounds = adaptive_bounds["bounds"]
        auto_bounds = {
            "Lmin": bounds["lmin"],
            "Lmax": bounds["lmax"],
            "Wmin": bounds["wmin"],
            "Wmax": bounds["wmax"],
        }
        print(
            "[ADAPT] Geometry bounds from BSIM .MODEL: "
            f"{_format_range_bounds(auto_bounds)}"
        )
        if not range_info.get("configured"):
            print("[RANGE] Fitting range from adaptive BSIM geometry.")
        else:
            print(
                f"[RANGE] Effective fitting range from {range_info['source_label']} + adaptive completion: "
                f"{_format_range_bounds(gm_bounds)}"
            )
            if range_info.get("outside_auto"):
                print(
                    "[WARN] Fitting range extends beyond adaptive BSIM geometry bounds; "
                    "results may require manual review."
                )
        if adaptive_bounds.get("used_subckt_fallback"):
            subckts = adaptive_bounds.get("fallback_subckts", []) or []
            subckt_text = "/".join(str(x).strip() for x in subckts if str(x).strip())
            if not subckt_text:
                subckt_text = "<unknown>"
            print(f"[WARN] Adaptive bounds fallback to .subckt models: {subckt_text}")
        for warn in adaptive_bounds.get("warnings", []) or []:
            var_name = str(warn.get("variable", "<unknown>")).strip()
            source = str(warn.get("source", "expression")).strip()
            section = str(warn.get("section", "")).strip()
            message = str(
                warn.get(
                    "message",
                    "This identifier may belong to Monte Carlo, mismatch, or geometry effects; "
                    "it is not considered in this flow and is treated as 0.",
                )
            ).strip()
            section_hint = f", section={section}" if section else ""
            print(
                f"[WARN] Unknown identifier '{var_name}' treated as 0 in {source}{section_hint}. {message}"
            )
    else:
        reason = adaptive_bounds.get("reason", "unknown reason")
        print(
            f"[WARN] Adaptive geometry bounds unavailable for device={device}, corner={corner}: {reason}"
        )
        print(
            f"[RANGE] Effective fitting range from {range_info['source_label']}: "
            f"{_format_range_bounds(gm_bounds)}"
        )

    dc_signature = _build_dc_signature(
        entry,
        bsim_path,
        ekvlib_ref,
        gm_bounds=gm_bounds,
        solution_param_hash=solution_param_hash,
        solution_param_count=solution_param_count,
    )
    noise_signature = _build_noise_signature(
        entry,
        bsim_path,
        ekvlib_ref,
        noise_bounds=noise_bounds,
        solution_param_hash=solution_param_hash,
        solution_param_count=solution_param_count,
    )

    combo_label = f"{device}/{corner}/{polarity}"
    dc_file = ekv_param_file(param_tag, bsim_path)
    noise_file = noise_param_file(param_tag, bsim_path)
    for path in {_signature_mismatch_file(dc_file), _signature_mismatch_file(noise_file)}:
        if path.exists():
            path.unlink()

    mismatch_log_path = None
    dc_mismatch = False
    if dc_file.exists():
        dc_match, dc_diffs = _signature_matches(dc_file, dc_signature, "gm")
        reuse_dc = bool(dc_match)
        if not reuse_dc:
            dc_mismatch = True
            mismatch_log_path = _append_signature_mismatch(
                "DC",
                dc_file,
                dc_diffs,
                combo_label=combo_label,
            )
    else:
        reuse_dc = False

    noise_mismatch = False
    if noise_file.exists():
        noise_match, noise_diffs = _signature_matches(noise_file, noise_signature, "noise")
        reuse_noise_file = bool(noise_match)
        if not reuse_noise_file:
            noise_mismatch = True
            mismatch_log_path = _append_signature_mismatch(
                "Noise",
                noise_file,
                noise_diffs,
                combo_label=combo_label,
            )
    else:
        reuse_noise_file = False

    reuse_noise = reuse_noise_file
    if not reuse_dc:
        if reuse_noise:
            print("[REUSE] GM signature changed; force rerun of noise stage.")
        reuse_noise = False
    print(
        f"[REUSE] Stage reuse decision for {combo_label}: "
        f"dc={'YES' if reuse_dc else 'NO'}, noise={'YES' if reuse_noise else 'NO'}"
    )
    if reuse_dc and not reuse_noise:
        print("[REUSE] DC signatures matched; skip gm/ciss, run thermal/flicker only.")

    has_signature_files = dc_file.exists() and noise_file.exists()
    has_mismatch = dc_mismatch or noise_mismatch
    if has_signature_files and not has_mismatch and reuse_dc and reuse_noise:
        print(f"All parameter files found for {combo_label}; skip fitting.")
    elif has_signature_files and has_mismatch:
        print(f"Mismatch found in parameter files for {combo_label}; rerun fitting.")
        if mismatch_log_path is not None:
            print(
                "For details, see Signature_mismatch.txt: "
                f"{_to_short_repo_path(mismatch_log_path)}"
            )

    if callable(progress_cb):
        if reuse_dc:
            progress_cb("gm_vgs", "success", None)
            progress_cb("ciss", "success", None)
        if reuse_noise:
            progress_cb("thermal", "success", None)
            progress_cb("flicker", "success", None)

    traces_dict = None
    if not reuse_dc:
        gm_result = gmfitting(
            DEV=dev_fit,
            LIB=lib_stmt,
            EKVlib=str(template_lib),
            Lmin=gm_bounds["Lmin"],
            Lmax=gm_bounds["Lmax"],
            Wmin=gm_bounds["Wmin"],
            Wmax=gm_bounds["Wmax"],
            gridnumL=GRID_NUM,
            gridnumW=GRID_NUM,
            Npts=FITTING_CFG["gm"]["Npts"],
            stage1_n_gen=STAGE1_N_GEN,
            stage2_n_gen=STAGE2_N_GEN,
            model_name=device,
            corner_name=corner,
            param_tag=param_tag,
            signature_meta=dc_signature,
            progress_cb=progress_cb,
            tox_info=tox_info,
        )
        if isinstance(gm_result, tuple) and len(gm_result) >= 4:
            traces_dict = gm_result[3]

    if not reuse_noise:
        noisefitting(
            DEV=dev_fit,
            LIB=lib_stmt,
            EKVlib=str(template_lib),
            Lmin=noise_bounds["Lmin"],
            Lmax=noise_bounds["Lmax"],
            Wmin=noise_bounds["Wmin"],
            Wmax=noise_bounds["Wmax"],
            gridnumL=GRID_NUM,
            gridnumW=GRID_NUM,
            Npts_ID=FITTING_CFG["noise"]["Npts_ID"],
            fmin=FITTING_CFG["noise"]["fmin"],
            traces_dict=traces_dict,
            noise_n_gen=NOISE_N_GEN,
            model_name=device,
            corner_name=corner,
            param_tag=param_tag,
            signature_meta=noise_signature,
            progress_cb=progress_cb,
        )


def _select_requested_entries(all_entries, devices_csv, corners_csv):
    selected_devices = _parse_csv_list(devices_csv)
    selected_corners = _parse_csv_list(corners_csv)
    if not selected_devices:
        raise ValueError("No devices parsed from --devices <device_csv>.")
    if not selected_corners:
        raise ValueError("No corners parsed from --devices <corner_csv>.")

    lookup = {
        (str(e["device"]).upper(), str(e["corner"]).upper()): e for e in all_entries
    }
    selected = []
    invalid = []

    for dev in selected_devices:
        for cor in selected_corners:
            key = (dev.upper(), cor.upper())
            hit = lookup.get(key)
            if hit is None:
                invalid.append({"device": dev, "corner": cor})
                continue
            selected.append(dict(hit))

    # keep unique by (device, corner)
    seen = set()
    dedup = []
    for e in selected:
        key = (e["device"].upper(), e["corner"].upper())
        if key in seen:
            continue
        seen.add(key)
        dedup.append(e)
    return dedup, invalid


def _print_selected_table(entries, title):
    print(title)
    if not entries:
        print("  (none)")
        return
    rows = []
    for i, e in enumerate(entries, start=1):
        rows.append(
            (
                i,
                e["device"],
                e["corner"],
                e["polarity"],
                e.get("definition_source", "-"),
            )
        )
    for line in _format_table(
        rows,
        headers=["No", "Device", "Corner", "Polarity", "Definition source"],
    ):
        print(line)


def _confirm_or_cancel():
    ans = input("confirm [Y/N]: ").strip().lower()
    return ans in ("y", "yes")


def _confirm_yes_no(prompt):
    ans = input(prompt).strip().lower()
    return ans in ("y", "yes")


def _selected_corners(selected):
    corners = []
    seen = set()
    for item in selected:
        corner = str(item.get("corner", "")).strip()
        if not corner:
            continue
        upper = corner.upper()
        if upper in seen:
            continue
        seen.add(upper)
        corners.append(corner)
    return corners


def _print_auto_parser_report(report):
    wrapper_path = report.get("wrapper_path")
    combo_results = report.get("combo_results", [])
    params = report.get("params", [])
    new_params = report.get("new_params", [])
    removed_params = report.get("removed_params", [])
    corner_changes = report.get("corner_changes", []) or []
    existing_param_count = int(report.get("existing_param_count", 0) or 0)
    final_param_count = int(report.get("final_param_count", len(params)) or 0)
    probe_failures = report.get("probe_failures", []) or []
    skip_entire_preflight = bool(report.get("skip_entire_preflight"))
    skip_reason = str(report.get("skip_reason", "")).strip()
    skipped_items = [item for item in combo_results if item.get("skipped")]
    skipped_by_reason = {}
    for item in skipped_items:
        reason = str(item.get("skip_reason") or item.get("reason") or "probe_failed").strip()
        skipped_by_reason.setdefault(reason, []).append(str(item.get("combo", "")).strip())

    print("\n" + "=" * 72)
    print("Auto BSIM Parser Report")
    print("=" * 72)
    if wrapper_path is not None:
        print(f"Params file        : {_to_short_repo_path(wrapper_path)}")
    if skip_entire_preflight:
        print("Preflight mode     : skipped (wrapper reuse)")
        if skip_reason:
            print(f"Skip reason        : {skip_reason}")
    print(f"Original params    : {existing_param_count}")
    print(f"New params this run: {len(new_params)}")
    print(f"Removed params     : {len(removed_params)}")
    print(f"Final params total : {final_param_count}")
    if new_params:
        preview = ", ".join(new_params[:12])
        suffix = " ..." if len(new_params) > 12 else ""
        print(f"New param preview  : {preview}{suffix}")
    elif params:
        preview = ", ".join(params[:12])
        suffix = " ..." if len(params) > 12 else ""
        print(f"Param preview      : {preview}{suffix}")
    if removed_params:
        preview = ", ".join(removed_params[:12])
        suffix = " ..." if len(removed_params) > 12 else ""
        print(f"Removed preview    : {preview}{suffix}")
    if corner_changes:
        print(f"Corner subset edits: {len(corner_changes)}")
        if len(corner_changes) > 8:
            print("  - ...")

    ok_count = sum(1 for item in combo_results if item.get("ok"))
    skip_count = len(skipped_items)
    fail_count = len(combo_results) - ok_count - skip_count
    print(f"Combo resolved     : {ok_count}")
    print(f"Combo skipped      : {skip_count}")
    print(f"Combo failed       : {fail_count}")
    if skipped_by_reason:
        print("Skipped by reason  :")
        for reason in sorted(skipped_by_reason.keys()):
            combos = [x for x in skipped_by_reason[reason] if x]
            preview = ", ".join(combos[:8])
            suffix = " ..." if len(combos) > 8 else ""
            print(f"  - {reason}: {len(combos)} ({preview}{suffix})")
    detail_items = []
    for idx, item in enumerate(combo_results, start=1):
        show_detail = (not item.get("ok")) or bool(item.get("new_params", []))
        if not show_detail:
            continue
        detail_items.append(item)
        status = "OK" if item.get("ok") else ("SKIP" if item.get("skipped") else "FAIL")
        reason = item.get("reason", "")
        unresolved = item.get("undefined_params", [])
        unresolved_text = ",".join(unresolved[:8]) if unresolved else "-"
        if unresolved and len(unresolved) > 8:
            unresolved_text += ",..."
        print(
            f"[{idx}] {status} combo={item.get('combo')} rounds={item.get('rounds', 0)} "
            f"unresolved={unresolved_text}"
        )
        if reason:
            print(f"      reason: {reason}")
    hidden_ok = ok_count - sum(1 for item in detail_items if item.get("ok"))
    if hidden_ok > 0:
        print(f"Successful combo details omitted: {hidden_ok}")
    if probe_failures:
        print(f"Probe failures     : {len(probe_failures)}")


def _collect_fitting_logs():
    FITTING_LOG_DIR.mkdir(parents=True, exist_ok=True)
    files = []
    fitting_workspace = FITTING_WORK_DIR.resolve()
    protected_root_files = {
        FITTING_LOG_DIR.joinpath(".gitkeep").resolve(),
        FITTING_LOG_DIR.joinpath("plan3_last_conditions.json").resolve(),
    }
    for path in FITTING_LOG_DIR.rglob("*"):
        if not path.is_file():
            continue
        if path.name == ".gitkeep":
            continue
        resolved = path.resolve()
        try:
            resolved.relative_to(fitting_workspace)
            continue
        except ValueError:
            pass
        if resolved in protected_root_files:
            continue
        if path.suffix.lower() == ".npz":
            continue
        files.append(path)
    return sorted(files, key=lambda p: str(p).lower())


def _remove_empty_fitting_log_dirs():
    FITTING_LOG_DIR.mkdir(parents=True, exist_ok=True)
    fitting_workspace = FITTING_WORK_DIR.resolve()
    deleted = 0
    failed = []
    for path in sorted((p for p in FITTING_LOG_DIR.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            path.resolve().relative_to(fitting_workspace)
            continue
        except ValueError:
            pass
        try:
            path.rmdir()
            deleted += 1
        except OSError:
            continue
        except Exception as exc:
            failed.append((path, str(exc)))
    return deleted, failed


def _collect_fitting_npz_logs():
    FITTING_LOG_DIR.mkdir(parents=True, exist_ok=True)
    fitting_workspace = FITTING_WORK_DIR.resolve()
    files = []
    for path in FITTING_LOG_DIR.rglob("*.npz"):
        if not path.is_file():
            continue
        try:
            path.resolve().relative_to(fitting_workspace)
            continue
        except ValueError:
            pass
        files.append(path)
    return sorted(files, key=lambda p: str(p).lower())


def _collect_fitting_workspace_files():
    FITTING_WORK_DIR.mkdir(parents=True, exist_ok=True)
    protected_root_file = FITTING_WORK_DIR.joinpath(".gitkeep").resolve()
    protected_template_dir = FITTING_WORK_DIR.joinpath("Template").resolve()
    files = []
    for path in FITTING_WORK_DIR.rglob("*"):
        if not path.is_file():
            continue
        resolved = path.resolve()
        if resolved == protected_root_file:
            continue
        try:
            resolved.relative_to(protected_template_dir)
            continue
        except ValueError:
            pass
        files.append(path)
    return sorted(files, key=lambda p: str(p).lower())


def _clear_fitting_workspace():
    files = _collect_fitting_workspace_files()
    deleted = 0
    failed = []
    for file_path in files:
        try:
            file_path.unlink()
            deleted += 1
        except Exception as exc:
            failed.append((file_path, str(exc)))
    return deleted, failed


def _collect_root_slicap_output_files():
    protected_names = {".gitkeep"}
    roots = [RUNTIME.joinpath("csv"), RUNTIME.joinpath("txt")]
    files = []
    for root in roots:
        root.mkdir(parents=True, exist_ok=True)
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if path.name in protected_names:
                continue
            files.append(path)
    return sorted(files, key=lambda p: str(p).lower())


def _clear_root_slicap_output_files():
    files = _collect_root_slicap_output_files()
    deleted = 0
    failed = []
    for file_path in files:
        try:
            file_path.unlink()
            deleted += 1
        except Exception as exc:
            failed.append((file_path, str(exc)))
    return deleted, failed


def _collect_bsim_wrapper_files():
    WRAPPER_LIB_DIR.mkdir(parents=True, exist_ok=True)
    files = [
        p
        for p in WRAPPER_LIB_DIR.glob("*_wrapper.l")
        if p.is_file()
    ]
    return sorted(files, key=lambda p: str(p).lower())


def _collect_bsim_parser_cache_files():
    WRAPPER_LIB_DIR.mkdir(parents=True, exist_ok=True)
    files = [
        p
        for p in WRAPPER_LIB_DIR.rglob("*")
        if p.is_file() and ".parser_cache" in {part.lower() for part in p.parts}
    ]
    return sorted(files, key=lambda p: str(p).lower())


def _remove_empty_bsim_parser_cache_dirs():
    if not WRAPPER_LIB_DIR.exists():
        return
    cache_dirs = [
        p
        for p in WRAPPER_LIB_DIR.rglob(".parser_cache")
        if p.is_dir()
    ]
    for cache_dir in cache_dirs:
        for path in sorted((p for p in cache_dir.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            try:
                path.rmdir()
            except OSError:
                pass
        try:
            cache_dir.rmdir()
        except OSError:
            pass


def _collect_plan3_history_files():
    FITTING_LOG_DIR.mkdir(parents=True, exist_ok=True)
    fitting_workspace = FITTING_WORK_DIR.resolve()
    files = []
    for path in FITTING_LOG_DIR.rglob("plan3_last_conditions.json"):
        if not path.is_file():
            continue
        try:
            path.resolve().relative_to(fitting_workspace)
            continue
        except ValueError:
            pass
        files.append(path)
    return sorted(files, key=lambda p: str(p).lower())


def _run_auto_parser_preflight(
    bsim_path,
    combos,
    stop_on_new_params=True,
):
    solution_wrapper_path = get_solution_wrapper_lib_path(bsim_path)
    wrapper_exists = solution_wrapper_path.exists()
    if wrapper_exists:
        print(f"[INFO] Found params file: {_to_short_repo_path(solution_wrapper_path)}")
    else:
        print(f"[INFO] Params file not found. It will be created: {_to_short_repo_path(solution_wrapper_path)}")

    skip_check = can_skip_wrapper_parse_probe(
        bsim_path=bsim_path,
        combos=combos,
        wrapper_path=solution_wrapper_path,
    )
    if skip_check.get("ok"):
        existing_params = read_solution_param_map(solution_wrapper_path)
        combo_results = []
        for item in combos:
            device = str(item.get("device", "")).strip()
            corner = str(item.get("corner", "")).strip()
            polarity = str(item.get("polarity", "NMOS")).strip().upper()
            combo_results.append(
                {
                    "combo": f"{device}/{corner}/{polarity}",
                    "ok": True,
                    "rounds": 0,
                    "new_params": [],
                    "undefined_params": [],
                    "reason": "Skipped entire preflight: wrapper manifest covers requested combos.",
                }
            )
        report = {
            "ok": True,
            "wrapper_path": solution_wrapper_path,
            "params": sorted(existing_params.keys()),
            "new_params": [],
            "had_new_params": False,
            "removed_params": [],
            "had_removed_params": False,
            "existing_param_count": len(existing_params),
            "final_param_count": len(existing_params),
            "corner_changes": [],
            "combo_results": combo_results,
            "probe_failures": [],
            "skip_entire_preflight": True,
            "skip_reason": skip_check.get("reason", ""),
        }
        _print_auto_parser_report(report)
        print("[OK] Auto parser preflight skipped. Reusing existing wrapper.")
        return {
            "ok": True,
            "wrapper_path": solution_wrapper_path,
            "report": report,
            "exit_after_parser": False,
        }

    report = auto_solve_undefined_parameters_for_combos(
        bsim_path=bsim_path,
        combos=combos,
        wrapper_path=solution_wrapper_path,
        overwrite_wrapper=False,
        rebuild_required_set=True,
        default_value="1e-9",
    )
    _print_auto_parser_report(report)
    wrapper_path = Path(report.get("wrapper_path") or solution_wrapper_path).resolve()
    combo_failures = [
        item
        for item in report.get("combo_results", [])
        if (not item.get("ok")) and (not item.get("skipped"))
    ]
    if combo_failures:
        print("[ERR] Auto parser preflight failed for one or more combinations.")
        for idx, item in enumerate(combo_failures, start=1):
            print(f"  [{idx}] combo={item.get('combo')} reason={item.get('reason', '')}")
        return {
            "ok": False,
            "wrapper_path": wrapper_path,
            "report": report,
            "exit_after_parser": True,
        }

    new_params = report.get("new_params", []) or []
    had_new = bool(report.get("had_new_params"))
    if had_new and stop_on_new_params:
        print(
            f"[INFO] Auto parser updated params file: {_to_short_repo_path(wrapper_path)} "
            f"(new={len(new_params)})"
        )
        if new_params:
            preview = ", ".join(new_params[:12])
            suffix = " ..." if len(new_params) > 12 else ""
            print(f"[INFO] New undefined parameters: {preview}{suffix}")
        print("[INFO] Please review params file and rerun fitting.")
        return {
            "ok": True,
            "wrapper_path": wrapper_path,
            "report": report,
            "exit_after_parser": True,
        }

    print(f"[OK] Auto parser preflight done. No new undefined parameters.")
    return {
        "ok": True,
        "wrapper_path": wrapper_path,
        "report": report,
        "exit_after_parser": False,
    }


def _combo_result_key_from_label(combo_label):
    parts = str(combo_label or "").split("/")
    if len(parts) != 3:
        return None
    device, corner, polarity = [part.strip() for part in parts]
    if not device or not corner or not polarity:
        return None
    return device.lower(), corner.upper(), polarity.upper()


def _supported_combo_keys_from_report(report):
    keys = set()
    for item in dict(report or {}).get("combo_results", []) or []:
        if not item.get("ok"):
            continue
        key = _combo_result_key_from_label(item.get("combo", ""))
        if key is not None:
            keys.add(key)
    return keys


def _filter_selected_by_parser_report(selected, report):
    combo_results = dict(report or {}).get("combo_results", []) or []
    if not combo_results:
        return list(selected or [])
    supported_keys = _supported_combo_keys_from_report(report)
    return [
        combo
        for combo in selected or []
        if (
            str(combo.get("device", "")).strip().lower(),
            str(combo.get("corner", "")).strip().upper(),
            str(combo.get("polarity", "")).strip().upper(),
        )
        in supported_keys
    ]


def _print_unfit_parser_summary(report):
    combo_results = dict(report or {}).get("combo_results", []) or []
    blocked_by_reason = {}
    for item in combo_results:
        if item.get("ok"):
            continue
        reason = str(item.get("skip_reason") or item.get("reason") or "parser_failed").strip()
        combo = str(item.get("combo", "")).strip()
        blocked_by_reason.setdefault(reason or "parser_failed", []).append(combo)
    if not blocked_by_reason:
        return
    print("[ERR] No selected combinations passed parser preflight and can be fitted.")
    print("Parser-blocked combinations:")
    for reason in sorted(blocked_by_reason):
        combos = [x for x in blocked_by_reason[reason] if x]
        preview = ", ".join(combos[:8])
        suffix = "" if len(combos) <= 8 else f", ... (+{len(combos) - 8})"
        print(f"  - {reason}: {len(combos)} ({preview}{suffix})")


def _handle_bsimlib_parser_command(input_spec):
    _gui_progress("Parsing", 5, "Preparing parser input")
    prepared = prepare_bsim_parser_input(input_spec)
    raw_bsim_path = Path(prepared["raw_path"]).resolve()
    bsim_path = Path(prepared["parser_path"]).resolve()
    print("BSIM Parser")
    print(f"Input BSIM lib: {_to_short_repo_path(prepared['raw_path'])}")
    if prepared.get("changed"):
        print(f"Parser input: {_to_short_repo_path(bsim_path)}")
        aliases = prepared.get("alias_map", {}) or {}
        if aliases:
            preview = ", ".join(f"{old}->{new}" for old, new in list(sorted(aliases.items()))[:6])
            suffix = " ..." if len(aliases) > 6 else ""
            print(f"Model aliases: {preview}{suffix}")
    print("Discovery scope: all")
    if not print_bsim_mos_info(str(bsim_path), show_title=False, show_context=False):
        return 1

    available = get_available_mos_entries(str(bsim_path))["entries"]
    _gui_progress("Parsing", 35, "Discovery complete")
    available = sorted(available, key=_entry_sort_key)
    if not available:
        print("[ERR] No valid (device, corner) combinations found in BSIM library.")
        return 1
    _update_interface_discovery(raw_bsim_path, bsim_path, available, prepared=prepared)

    for item in available:
        item["param_tag"] = _combo_param_tag(item["device"], item["corner"])

    _print_selected_table(available, "\nAll valid combinations (auto-selected):")
    print(f"\nSelected combos for parser: {len(available)}")
    _gui_progress("Parsing", 55, "Running parser preflight")
    preflight = _run_auto_parser_preflight(
        bsim_path,
        available,
        stop_on_new_params=True,
    )
    if preflight.get("report"):
        _update_interface_parser(
            raw_bsim_path,
            bsim_path,
            available,
            preflight.get("report", {}),
        )
    _gui_progress("Parsing", 100, "Parser complete")
    return 0 if preflight.get("ok") else 1


def _handle_fittinglog_command():
    logs = _collect_fitting_logs()
    npz_logs = _collect_fitting_npz_logs()
    plan3_histories = _collect_plan3_history_files()
    root_outputs = _collect_root_slicap_output_files()
    print("=" * 72)
    print("Fitting Log Manager")
    print("=" * 72)
    print(f"Fitting log directory: {_to_short_repo_path(FITTING_LOG_DIR)}")
    print(f"Fitting workspace directory: {_to_short_repo_path(FITTING_WORK_DIR)}")
    print(f"Main csv directory: {_to_short_repo_path(RUNTIME.joinpath('csv'))}")
    print(f"Main txt directory: {_to_short_repo_path(RUNTIME.joinpath('txt'))}")
    print(f"Log files found: {len(logs)}")
    print(f"NPZ cache files found: {len(npz_logs)}")
    print(f"Plan3 history files found: {len(plan3_histories)}")
    if logs:
        print("-" * 72)
        for idx, log_file in enumerate(logs, start=1):
            print(f"[{idx}] {_to_short_repo_path(log_file)}")
    else:
        print("No fitting log files found.")
    if npz_logs:
        print("\nDetected NPZ cache files:")
        for idx, npz_file in enumerate(npz_logs, start=1):
            print(f"[{idx}] {_to_short_repo_path(npz_file)}")
    if plan3_histories:
        print("\nDetected Plan3 history files:")
        for idx, history_file in enumerate(plan3_histories, start=1):
            print(f"[{idx}] {_to_short_repo_path(history_file)}")
    print(f"Main csv/txt files found: {len(root_outputs)}")

    answer = input(
        "Clear fitting logs, workspace, csv/txt, NPZ cache, and Plan3 history files? [Y/N]: "
    ).strip().lower()
    if answer not in ("y", "yes"):
        print("Cancelled by user. No fitting log, NPZ cache, or Plan3 history files were deleted.")
        return 0

    deleted = 0
    failed = []
    for log_file in logs:
        try:
            log_file.unlink()
            deleted += 1
        except Exception as exc:
            failed.append((log_file, str(exc)))

    print(f"Deleted fitting log files: {deleted}")
    if failed:
        print(f"Failed deletions: {len(failed)}")
        for idx, (path, reason) in enumerate(failed, start=1):
            print(f"  [{idx}] {_to_short_repo_path(path)} -> {reason}")
        return 1

    ws_deleted, ws_failed = _clear_fitting_workspace()
    print(f"Deleted fitting workspace files: {ws_deleted}")
    if ws_failed:
        print(f"Failed workspace deletions: {len(ws_failed)}")
        for idx, (path, reason) in enumerate(ws_failed, start=1):
            print(f"  [{idx}] {_to_short_repo_path(path)} -> {reason}")
        return 1

    root_deleted, root_failed = _clear_root_slicap_output_files()
    print(f"Deleted main csv/txt files: {root_deleted}")
    if root_failed:
        print(f"Failed main csv/txt deletions: {len(root_failed)}")
        for idx, (path, reason) in enumerate(root_failed, start=1):
            print(f"  [{idx}] {_to_short_repo_path(path)} -> {reason}")
        return 1

    npz_deleted = 0
    npz_failed = []
    for npz_file in npz_logs:
        try:
            npz_file.unlink()
            npz_deleted += 1
        except Exception as exc:
            npz_failed.append((npz_file, str(exc)))
    print(f"Deleted NPZ cache files: {npz_deleted}")
    if npz_failed:
        print(f"Failed NPZ deletions: {len(npz_failed)}")
        for idx, (path, reason) in enumerate(npz_failed, start=1):
            print(f"  [{idx}] {_to_short_repo_path(path)} -> {reason}")
        return 1

    plan3_history_deleted = 0
    plan3_history_failed = []
    for history_file in plan3_histories:
        try:
            history_file.unlink()
            plan3_history_deleted += 1
        except Exception as exc:
            plan3_history_failed.append((history_file, str(exc)))
    print(f"Deleted Plan3 history files: {plan3_history_deleted}")
    if plan3_history_failed:
        print(f"Failed Plan3 history deletions: {len(plan3_history_failed)}")
        for idx, (path, reason) in enumerate(plan3_history_failed, start=1):
            print(f"  [{idx}] {_to_short_repo_path(path)} -> {reason}")
        return 1

    empty_dir_deleted, empty_dir_failed = _remove_empty_fitting_log_dirs()
    print(f"Deleted empty fitting result folders: {empty_dir_deleted}")
    if empty_dir_failed:
        print(f"Failed empty folder deletions: {len(empty_dir_failed)}")
        for idx, (path, reason) in enumerate(empty_dir_failed, start=1):
            print(f"  [{idx}] {_to_short_repo_path(path)} -> {reason}")
        return 1

    if (
        deleted == 0
        and ws_deleted == 0
        and root_deleted == 0
        and npz_deleted == 0
        and plan3_history_deleted == 0
        and empty_dir_deleted == 0
    ):
        print("Nothing to clear.")
    else:
        print(
            "Cleared fitting logs, fitting workspace files, main csv/txt files, NPZ cache, "
            "Plan3 history files, and empty fitting result folders "
            "(kept Template/** and .gitkeep files)."
        )

    wrappers = _collect_bsim_wrapper_files()
    parser_cache_files = _collect_bsim_parser_cache_files()
    optional_targets = []
    optional_paths = set()
    if wrappers:
        print("\nDetected BSIM wrapper params files (supplement files for BSIM libraries):")
        for idx, wrapper in enumerate(wrappers, start=1):
            print(f"[{idx}] {_to_short_repo_path(wrapper)}")
            optional_targets.append(("wrapper", wrapper))
            optional_paths.add(Path(wrapper).resolve())
    if parser_cache_files:
        print("\nDetected BSIM parser cache files:")
        shown = 0
        for cache_file in parser_cache_files:
            cache_path = Path(cache_file).resolve()
            if cache_path in optional_paths:
                continue
            shown += 1
            print(f"[{shown}] {_to_short_repo_path(cache_file)}")
            optional_targets.append(("parser_cache", cache_file))
            optional_paths.add(cache_path)

    if not optional_targets:
        print("No wrapper params files found.")
        return 0

    clear_optional = _confirm_yes_no("Clear BSIM wrapper params/cache files? [Y/N]: ")
    if not clear_optional:
        print("Kept existing wrapper params/cache files.")
        return 0

    wrapper_deleted = 0
    cache_deleted = 0
    optional_failed = []
    for kind, path in optional_targets:
        try:
            path.unlink()
            if kind == "wrapper":
                wrapper_deleted += 1
            elif kind == "parser_cache":
                cache_deleted += 1
        except Exception as exc:
            optional_failed.append((kind, path, str(exc)))
    _remove_empty_bsim_parser_cache_dirs()

    print(f"Deleted wrapper params files: {wrapper_deleted}")
    print(f"Deleted parser cache files: {cache_deleted}")
    if optional_failed:
        print(f"Failed optional deletions: {len(optional_failed)}")
        for idx, (kind, path, reason) in enumerate(optional_failed, start=1):
            print(f"  [{idx}] {kind}: {_to_short_repo_path(path)} -> {reason}")
        return 1
    return 0


def _fallback_cdbpw_info(polarity, reason="BSIM path unavailable for adaptive extraction."):
    defaults = POLARITY_DEFAULTS[str(polarity).strip().upper()]
    return {
        "ok": True,
        "adaptive": False,
        "value": float(defaults["CJB0"]) * float(defaults["LDS"]),
        "source": f"fallback:CJB0*LDS ({defaults['CJB0']:.3e}*{defaults['LDS']:.3e})",
        "details": [],
        "warnings": [],
        "reason": reason,
    }


def generate_library(
    combos,
    trace_meta,
    bsim_path=None,
    template_lib=DEFAULT_TEMPLATE_EKV_LIB,
    output_file=None,
):
    EKV_LIB_DIR.mkdir(parents=True, exist_ok=True)
    SPICE_LIB_DIR.mkdir(parents=True, exist_ok=True)
    resolved_bsim_path = None
    if bsim_path is not None:
        try:
            resolved_bsim_path = resolve_bsim_input_path(str(bsim_path))
        except Exception:
            resolved_bsim_path = None
    elif trace_meta.get("bsim_input"):
        try:
            resolved_bsim_path = resolve_bsim_input_path(str(trace_meta["bsim_input"]))
        except Exception:
            resolved_bsim_path = None

    sorted_combos = sorted(combos, key=_entry_sort_key)
    written = []
    failed = []
    blocks = []
    block_records = []
    for combo in sorted_combos:
        try:
            source_lib = resolved_bsim_path if resolved_bsim_path is not None else bsim_path
            ekv_params = load_ekv_parameters(combo["param_tag"], source_lib=source_lib)
            noise_params = load_noise_parameters(combo["param_tag"], source_lib=source_lib)
            render_combo = dict(combo)
            if resolved_bsim_path is not None:
                try:
                    cdbpw_info = extract_cdbpw_for_combo(
                        bsim_path=resolved_bsim_path,
                        device_root=combo["device"],
                        corner=combo["corner"],
                        polarity=combo["polarity"],
                    )
                except Exception as exc:
                    cdbpw_info = _fallback_cdbpw_info(
                        combo["polarity"],
                        reason=f"adaptive CDBPW extraction failed: {exc}",
                    )
            else:
                cdbpw_info = _fallback_cdbpw_info(combo["polarity"])
            render_combo["cdbpw_info"] = cdbpw_info
            if resolved_bsim_path is not None:
                tox_info = extract_tox_for_combo(
                    bsim_path=resolved_bsim_path,
                    device_root=combo["device"],
                    corner=combo["corner"],
                    polarity=combo["polarity"],
                )
            else:
                tox_info = {"ok": True, "value": ekv_params.get("TOX"), "status": "from_fitted_parameters"}
            if not tox_info.get("ok"):
                raise ValueError(f"TOX extraction failed during library rendering: {tox_info.get('reason')}")
            render_combo["tox_info"] = tox_info
            block = _render_combo_library_block(
                render_combo,
                ekv_params,
                noise_params,
                template_lib=template_lib,
            )
            blocks.append(block)
            block_records.append((render_combo, block))
            written.append(render_combo)
        except Exception as exc:
            failed.append(
                {
                    "device": combo["device"],
                    "corner": combo["corner"],
                    "polarity": combo["polarity"],
                    "reason": f"library-build failed: {exc}",
                }
            )

    meta = dict(trace_meta)
    meta["success_combos"] = written
    meta["failed_combos"] = trace_meta["failed_combos"] + failed
    combo_lib_paths = {}
    for render_combo, block in block_records:
        combo_path = ekv_lib_path_for_combo(
            resolved_bsim_path or bsim_path or trace_meta.get("bsim_input", ""),
            render_combo["device"],
            render_combo["corner"],
        )
        combo_path.parent.mkdir(parents=True, exist_ok=True)
        combo_meta = dict(meta)
        combo_meta["success_combos"] = [render_combo]
        combo_meta["failed_combos"] = []
        combo_meta["output_lib"] = _to_short_repo_path(combo_path)
        combo_header = _build_header_lines(combo_meta)
        combo_path.write_text(
            "\n".join(combo_header).rstrip() + "\n\n" + block.rstrip() + "\n",
            encoding="utf-8",
        )
        param_tag = _combo_param_tag(render_combo["device"], render_combo["corner"])
        log_dir = _combo_log_dir(param_tag, bsim_path)
        log_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(combo_path, log_dir.joinpath(combo_path.name))
        combo_lib_paths[
            (
                str(render_combo["device"]).strip().lower(),
                str(render_combo["corner"]).strip().upper(),
            )
        ] = combo_path

    return written, failed, combo_lib_paths


def main():
    os.chdir(SCRIPT_DIR)
    EKV_LIB_DIR.mkdir(parents=True, exist_ok=True)
    SPICE_LIB_DIR.mkdir(parents=True, exist_ok=True)
    WRAPPER_LIB_DIR.mkdir(parents=True, exist_ok=True)
    FITTING_LOG_DIR.mkdir(parents=True, exist_ok=True)
    ROOT_LIB_DIR.mkdir(parents=True, exist_ok=True)

    persisted = load_cli_defaults()
    default_bsim_lib = persisted["bsim_input"]
    template_lib = DEFAULT_TEMPLATE_EKV_LIB

    parser = argparse.ArgumentParser(
        description="Generate EKV library by fitting selectable BSIM model/corner combinations.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
  python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib --bsimlib lib/BSIM/CMOS18TT.lib --devices nch TT
  python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib
  python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib --bsimreading lib/BSIM/CMOS18TT.lib
  # BSIM discovery scope is always all sources.
  python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib --bsimlib_parser lib/BSIM/CMOS18TT.lib
  python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib --fittinglog
""",
    )

    parser.add_argument(
        "--devices",
        nargs=2,
        metavar=("DEVICE_CSV", "CORNER_CSV"),
        help=(
            "Fit selected combinations. Usage: --devices <device_csv> <corner_csv>. "
            "Outputs are written as one EKV_<bsim>_<device>_<corner>.lib per successful combination."
        ),
    )
    parser.add_argument(
        "--bsimlib",
        nargs="?",
        const="__SHOW_BSIMLIB__",
        default=None,
        metavar="INPUT_LIB",
        help="Persist default BSIM input library path; no value prints current default setting",
    )
    parser.add_argument(
        "--info",
        action="store_true",
        help="Show current BSIM input lib and runtime baseline",
    )
    parser.add_argument(
        "--bsimreading",
        nargs="?",
        const="__READ_DEFAULT_BSIM__",
        default=None,
        metavar="INPUT_LIB",
        help=(
            "Read BSIM metadata + selectable MOS table; no value reads current default BSIM input. "
            "Uses all-source BSIM discovery."
        ),
    )
    parser.add_argument(
        "--fittinglog",
        action="store_true",
        help=(
            "Show and optionally clear files under SLiCAP\\fitting\\Results, fitting workspace, main csv/txt, "
            "NPZ cache, and Plan3 history files; after cleanup, optionally clear BSIM wrapper params files."
        ),
    )
    parser.add_argument(
        "--bsimlib_parser",
        nargs="?",
        const="__PARSE_DEFAULT_BSIM__",
        default=None,
        metavar="INPUT_LIB",
        help=(
            "Run auto BSIM parser only (no fitting). "
            "If omitted, current default BSIM input is used."
        ),
    )
    parser.add_argument("--fitting-lmin", dest="fitting_lmin", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--fitting-lmax", dest="fitting_lmax", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--fitting-wmin", dest="fitting_wmin", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--fitting-wmax", dest="fitting_wmax", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.fittinglog and args.devices is not None:
        parser.error("--fittinglog cannot be used with --devices.")
    if args.fittinglog and args.bsimreading is not None:
        parser.error("--fittinglog cannot be used with --bsimreading.")
    if args.bsimlib_parser is not None and args.devices is not None:
        parser.error("--bsimlib_parser cannot be used with --devices.")
    if args.bsimlib_parser is not None and args.bsimreading is not None:
        parser.error("--bsimlib_parser cannot be used with --bsimreading.")
    if args.bsimlib_parser is not None and args.fittinglog:
        parser.error("--bsimlib_parser cannot be used with --fittinglog.")
    cli_fitting_range = None
    cli_range_raw = {
        "Lmin": args.fitting_lmin,
        "Lmax": args.fitting_lmax,
        "Wmin": args.fitting_wmin,
        "Wmax": args.fitting_wmax,
    }
    if any(str(value or "").strip() for value in cli_range_raw.values()):
        try:
            cli_fitting_range = {
                key: _parse_metric_length_value(value, key) if str(value or "").strip() else None
                for key, value in cli_range_raw.items()
            }
        except Exception as exc:
            parser.error(str(exc))

    if args.bsimlib == "__SHOW_BSIMLIB__":
        print(f"Current BSIM input library: {_to_short_repo_path(resolve_bsim_input_path(default_bsim_lib))}")
        return 0

    updated_default = False
    if args.bsimlib is not None:
        normalized_bsim_default = _normalize_input_spec_for_bsim(args.bsimlib)
        try:
            save_cli_defaults(bsim_input=normalized_bsim_default)
        except Exception as exc:
            print(f"[ERR] Failed to persist BSIM input default to EKV_BSIM.ini: {exc}")
            return 1
        default_bsim_lib = normalized_bsim_default
        updated_default = True
        print(
            f"Persisted default BSIM input library: "
            f"{_to_short_repo_path(resolve_bsim_input_path(default_bsim_lib))}"
        )

    if (
        updated_default
        and args.devices is None
        and not args.info
        and args.bsimreading is None
        and not args.fittinglog
        and args.bsimlib_parser is None
    ):
        return 0

    if args.bsimreading is not None:
        target = default_bsim_lib if args.bsimreading == "__READ_DEFAULT_BSIM__" else args.bsimreading
        _gui_progress("Reading", 5, "Preparing parser input")
        try:
            prepared = prepare_bsim_parser_input(target)
            bsimreading_path = Path(prepared["parser_path"]).resolve()
            raw_bsim_for_interface = Path(prepared["raw_path"]).resolve()
            input_bsim_display = _to_short_repo_path(prepared["raw_path"])
        except Exception:
            prepared = None
            bsimreading_path = target
            raw_bsim_for_interface = Path(resolve_bsim_input_path(target)).resolve()
            input_bsim_display = str(target)
        print("BSIM MOS Reader")
        print(f"Input BSIM lib: {input_bsim_display}")
        if prepared and prepared.get("changed"):
            print(f"Parser input: {_to_short_repo_path(bsimreading_path)}")
            aliases = prepared.get("alias_map", {}) or {}
            if aliases:
                preview = ", ".join(f"{old}->{new}" for old, new in list(sorted(aliases.items()))[:6])
                suffix = " ..." if len(aliases) > 6 else ""
                print(f"Model aliases: {preview}{suffix}")
        print(f"Output package: {_to_short_repo_path(EKV_LIB_DIR)}")
        print("Discovery scope: all")
        _gui_progress("Reading", 35, "Discovering MOS entries")
        read_ok = print_bsim_mos_info(str(bsimreading_path), show_title=False, show_context=False)
        if not read_ok:
            return 1
        entries = get_available_mos_entries(str(bsimreading_path))["entries"]
        _gui_progress("Reading", 85, "Writing interface summary")
        _update_interface_discovery(
            raw_bsim_for_interface,
            Path(bsimreading_path).resolve(),
            entries,
            prepared=prepared,
        )
        _gui_progress("Reading", 100, "Reading complete")
        return 0
    if args.fittinglog:
        return _handle_fittinglog_command()
    if args.bsimlib_parser is not None:
        target = (
            default_bsim_lib
            if args.bsimlib_parser == "__PARSE_DEFAULT_BSIM__"
            else args.bsimlib_parser
        )
        return _handle_bsimlib_parser_command(target)

    prepared_bsim = prepare_bsim_parser_input(default_bsim_lib)
    raw_bsim_path = Path(prepared_bsim["raw_path"]).resolve()
    bsim_path = Path(prepared_bsim["parser_path"]).resolve()
    output_package = EKV_LIB_DIR.resolve()

    if args.info:
        runtime_baseline = build_runtime_baseline(bsim_input=default_bsim_lib)
        print("=" * 60)
        print("Current converter baseline")
        print("=" * 60)
        print(f"Current BSIM input library: {runtime_baseline['bsim_input_display']}")
        print(f"BSIM input exists: {runtime_baseline['bsim_input_exists']}")
        print(f"Current EKV output package: {_to_short_repo_path(output_package)}")
        print(f"EKV output package exists: {output_package.exists()}")
        print("Current BSIM discovery scope: all")
        print(f"EKV_BSIM.ini exists: {runtime_baseline['ekv_bsim_ini_exists']}")
        print(f"Resolved ngspice executable: {runtime_baseline['ngspice_resolved']}")
        print("=" * 60)
        return 0

    # 1) Auto discovery display (same style as --bsimreading)
    print("BSIM MOS Reader")
    print(f"Input BSIM lib: {_to_short_repo_path(raw_bsim_path)}")
    if prepared_bsim.get("changed"):
        print(f"Parser input: {_to_short_repo_path(bsim_path)}")
        aliases = prepared_bsim.get("alias_map", {}) or {}
        if aliases:
            preview = ", ".join(f"{old}->{new}" for old, new in list(sorted(aliases.items()))[:6])
            suffix = " ..." if len(aliases) > 6 else ""
            print(f"Model aliases: {preview}{suffix}")
    print(f"Output package: {_to_short_repo_path(output_package)}")
    print("Discovery scope: all")
    if not print_bsim_mos_info(str(bsim_path), show_title=False, show_context=False):
        return 1

    available = get_available_mos_entries(str(bsim_path))["entries"]
    available = sorted(available, key=_entry_sort_key)
    if not available:
        print("[ERR] No valid (device, corner) combinations found in BSIM library.")
        return 1
    _update_interface_discovery(raw_bsim_path, bsim_path, available, prepared=prepared_bsim)

    # Attach stable param tag for file I/O.
    for item in available:
        item["param_tag"] = _combo_param_tag(item["device"], item["corner"])

    selected = []
    invalid = []
    if args.devices is not None:
        devices_csv, corners_csv = args.devices[0], args.devices[1]
        try:
            selected, invalid = _select_requested_entries(available, devices_csv, corners_csv)
        except ValueError as exc:
            print(f"[ERR] {exc}")
            return 1
        for item in selected:
            item["param_tag"] = _combo_param_tag(item["device"], item["corner"])
        _print_selected_table(selected, "\nRequested valid combinations:")
        if invalid:
            print("\nRequested but not found in BSIM (filtered out):")
            rows = [(i, x["device"], x["corner"]) for i, x in enumerate(invalid, start=1)]
            for line in _format_table(rows, headers=["No", "Device", "Corner"]):
                print(line)
    else:
        selected = list(available)
        _print_selected_table(selected, "\nAll valid combinations (auto-selected):")

    if not selected:
        print("[ERR] No valid combinations selected after filtering.")
        return 1

    print("\nSelected combinations summary:")
    print(f"  Candidate count: {len(available)}")
    print(f"  Selected count : {len(selected)}")
    print(f"  Output package : {_to_short_repo_path(output_package)}")

    if not _confirm_or_cancel():
        print("Cancelled by user.")
        return 0

    active_bsim_path = bsim_path
    solution_param_hash = None
    solution_param_count = None

    preflight = _run_auto_parser_preflight(
        bsim_path,
        selected,
        stop_on_new_params=True,
    )
    report = preflight.get("report", {})
    if report:
        _update_interface_parser(raw_bsim_path, bsim_path, selected, report)
    if not preflight.get("ok"):
        return 1
    solution_wrapper_path = Path(preflight["wrapper_path"]).resolve()
    active_bsim_path = solution_wrapper_path
    solution_param_hash = hash_solution_param_file(solution_wrapper_path) or None
    solution_param_count = int(report.get("final_param_count", 0) or 0)

    if preflight.get("exit_after_parser"):
        return 0

    selected = _filter_selected_by_parser_report(selected, report)
    if not selected:
        _print_unfit_parser_summary(report)
        print("[ERR] No selected combinations are instantiable by the current M1 + .MODEL parser.")
        return 1
    _remove_empty_fitting_log_dirs()

    terminal_output_log_path = _new_terminal_output_log_path()
    combo_labels = [_combo_label(item) for item in selected]
    check_mark, cross_mark = _progress_symbols()
    progress_status = {
        combo_label: {step_key: "-" for step_key, _ in FITTING_PROGRESS_STEPS}
        for combo_label in combo_labels
    }
    progress_renderer = _FittingProgressRenderer(combo_count=len(combo_labels))

    def _on_progress(combo_label, step_key, event, detail=None):
        if combo_label not in progress_status:
            return
        if step_key not in progress_status[combo_label]:
            return
        if event == "success":
            progress_status[combo_label][step_key] = check_mark
        elif event == "fail":
            progress_status[combo_label][step_key] = cross_mark
        else:
            return
        progress_renderer.render(combo_labels, progress_status)
        completed = sum(
            1
            for state in progress_status.values()
            for value in state.values()
            if value != "-"
        )
        total = max(1, len(combo_labels) * len(FITTING_PROGRESS_STEPS))
        percent = 10 + 85 * completed / total
        _gui_progress("Fitting", percent, f"{combo_label} {step_key} {event}")

    def _mark_combo_failed_if_needed(combo_label):
        state = progress_status.get(combo_label)
        if not state:
            return
        if cross_mark in state.values():
            return
        for step_key, _ in FITTING_PROGRESS_STEPS:
            if state.get(step_key, "-") == "-":
                state[step_key] = cross_mark
                break
        progress_renderer.render(combo_labels, progress_status)

    progress_renderer.render(combo_labels, progress_status)
    _gui_progress("Fitting", 5, "Starting selected combos")

    fit_success = []
    fit_failed = []
    setup_failed = False
    with _redirect_fitting_output(terminal_output_log_path):
        print(
            "[INFO] Fitting mode: reuse solution params "
            f"(base={_to_short_repo_path(bsim_path)}, wrapper={_to_short_repo_path(active_bsim_path)})"
        )

        print("Fitting workspace cleanup before run: skipped (user-controlled via --fittinglog)")
        for combo in selected:
            combo_label = _combo_label(combo)
            _write_combo_status(
                combo,
                active_bsim_path,
                state="running",
                terminal_output=terminal_output_log_path,
                progress=progress_status.get(combo_label, {}),
            )

            def _combo_progress_cb(step_key, event, detail=None, _combo_label=combo_label):
                _on_progress(_combo_label, step_key, event, detail)

            try:
                run_fitting_combo(
                    combo,
                    bsim_path=active_bsim_path,
                    template_lib=template_lib,
                    solution_param_hash=solution_param_hash,
                    solution_param_count=solution_param_count,
                    progress_cb=_combo_progress_cb,
                    fitting_range_override=cli_fitting_range,
                )
                _write_combo_status(
                    combo,
                    active_bsim_path,
                    state="success",
                    terminal_output=terminal_output_log_path,
                    progress=progress_status.get(combo_label, {}),
                )
                fit_success.append(combo)
            except Exception as exc:
                _mark_combo_failed_if_needed(combo_label)
                _write_combo_status(
                    combo,
                    active_bsim_path,
                    state="failure",
                    terminal_output=terminal_output_log_path,
                    reason=str(exc),
                    progress=progress_status.get(combo_label, {}),
                )
                fit_failed.append(
                    {
                        "device": combo["device"],
                        "corner": combo["corner"],
                        "polarity": combo["polarity"],
                        "reason": str(exc),
                    }
                )
                print(
                    f"[WARN] Fitting failed for device={combo['device']}, corner={combo['corner']}: {exc}"
                )

    progress_renderer.finalize(combo_labels, progress_status)
    _gui_progress("Fitting", 96, "Rendering generated libraries")

    if setup_failed:
        _terminal_print("[ERR] Fitting workspace cleanup failed. Aborting run.")
        _terminal_print(
            f"Detailed fitting terminal output saved to: {_to_short_repo_path(terminal_output_log_path)}"
        )
        return 1

    trace_meta = {
        "generated_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "bsim_input": _to_short_repo_path(active_bsim_path),
        "cli_args": " ".join(shlex.quote(a) for a in sys.argv[1:]),
        "candidate_count": len(available),
        "selected_count": len(selected),
        "success_combos": fit_success,
        "failed_combos": fit_failed,
    }

    if not fit_success:
        _terminal_print("[ERR] All selected combinations failed. No combo libraries generated.")
        _terminal_print(
            f"Detailed fitting terminal output saved to: {_to_short_repo_path(terminal_output_log_path)}"
        )
        return 1

    written, load_failures, combo_lib_paths = generate_library(
        combos=fit_success,
        trace_meta=trace_meta,
        bsim_path=active_bsim_path,
        template_lib=template_lib,
    )
    _update_interface_devices(raw_bsim_path, active_bsim_path, written, combo_lib_paths)
    metadata_dir = ROOT / "lib" / "metadata"
    for report_path in FITTING_LOG_DIR.rglob("Fitted_parameters_*.md"):
        destination = metadata_dir / report_path.relative_to(FITTING_LOG_DIR)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(report_path, destination)
    _gui_progress("Fitting", 100, "Fitting complete")

    print("\n" + "=" * 72)
    print("Generation Summary")
    print("=" * 72)
    print(f"Original BSIM input: {_to_short_repo_path(bsim_path)}")
    if Path(active_bsim_path).resolve() != Path(bsim_path).resolve():
        print(f"Modified BSIM input by auto parser: {_to_short_repo_path(active_bsim_path)}")
    print(f"Output package: {_to_short_repo_path(output_package)}")
    print(f"Candidate combos : {len(available)}")
    print(f"Selected combos  : {len(selected)}")
    print(f"Fit success      : {len(fit_success)}")
    print(f"Fit failed       : {len(fit_failed)}")
    print(f"Lib written      : {len(written)}")
    print(f"Lib build failed : {len(load_failures)}")
    print(
        f"Detailed fitting terminal output saved to: "
        f"{_to_short_repo_path(terminal_output_log_path)}"
    )

    if load_failures:
        print("\nLibrary build failures:")
        rows = [
            (i, f["device"], f["corner"], f["polarity"], f["reason"])
            for i, f in enumerate(load_failures, start=1)
        ]
        for line in _format_table(rows, headers=["No", "Device", "Corner", "Polarity", "Reason"]):
            print(line)

    if not written:
        print("[ERR] No valid combo block written to combo libraries.")
        return 1

    print("[OK] Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
